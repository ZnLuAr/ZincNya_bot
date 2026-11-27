"""
utils/llm/operation/loop.py

操作循环：调用模型 → 整批解析校验 → 按序处理 → 记录实际结果 → 续跑或结束。

循环不知道任何具体能力，也不知道模型怎么调用：能力以 Capability 列表传入，
模型调用以 callModel 回调传入。它只负责顺序、预算和记录。
"""

import asyncio
from dataclasses import replace
from typing import Awaitable, Callable

from config import (
    LLM_COMPACT_DEFAULT_CAPACITY_CHARS,
    LLM_RESULT_HEAD_RATIO,
    LLM_TASK_MAX_MODEL_CALLS,
)

from utils.core.logger import logSystemEvent, LogLevel

from .parser import BatchFormatError, parseBatch
from .prompt import buildOperationInstructions, renderAppendix
from .types import (
    COMPACT_OPERATION_NAME,
    Capability,
    Operation,
    OperationJournal,
    OperationRecord,
    OperationResult,
    OperationStatus,
    TaskCompactor,
    TaskInfo,
    TaskOutcome,
    TaskStatus,
)




# 这两种结果算「这个操作成功了」，同批后续操作可以继续
_SUCCESS_STATUSES = (OperationStatus.DONE, OperationStatus.SUBMITTED)

_LOG_DETAIL_LEN = 200

# 调用方未传 resultHeadMaxChars 时的默认值：按默认输入容量折算（与压缩器的默认容量同源）
_DEFAULT_RESULT_HEAD_MAX_CHARS = int(LLM_COMPACT_DEFAULT_CAPACITY_CHARS * LLM_RESULT_HEAD_RATIO)




async def runTask(
    *,
    task: TaskInfo,
    capabilities: list[Capability],
    callModel: Callable[..., Awaitable[str]],
    maxModelCalls: int = LLM_TASK_MAX_MODEL_CALLS,
    journal: OperationJournal | None = None,
    inheritedRecords: tuple[OperationRecord, ...] = (),
    recordsOut: list[OperationRecord] | None = None,
    compactor: TaskCompactor | None = None,
    progressCallback: Callable[[int, int], Awaitable[None]] | None = None,
    resultHeadMaxChars: int = _DEFAULT_RESULT_HEAD_MAX_CHARS,
) -> TaskOutcome:
    """
    运行一个任务直到结束。

    参数:
        capabilities: 本任务可用的能力；说明为空的能力不提供给模型，
                      同名的能力以排在前面的为准
        callModel: async (*, instructions: list[str], appendix: str) -> str
                   instructions 是操作说明（进 system 消息），appendix 是操作记录与
                   未执行原因（附在 user 内容末尾，首次调用为空串）
        journal: 执行前后保存操作与结果；保存失败结束任务并保留已发生的实际结果
        inheritedRecords: 分叉继承的操作记录（分叉点之前的全部记录）。它们在每次
                   模型输入里持续可见，但不属于本任务——TaskOutcome 与统计只含
                   新操作，新操作序号从继承记录的最大序号之后接续
        recordsOut: 调用方传入的列表。开头补入继承记录，此后每个完成的操作
                   （含压缩记录）都追加进去——任务运行中的取用方（审核分叉
                   重试）读它，得到的就是任务到那时为止的全部记录
        compactor: 工作上下文压缩器。每次调用模型前检查输入是否超容量，超了先
                   压缩：模型输入里的操作记录换成「摘要 + 保留尾部」，压缩本身
                   作为一条真实操作记录（name=COMPACT_OPERATION_NAME）计入本任务
                   记录与 recordsOut
        progressCallback: async (modelCalls, operationCount) -> None，每次模型
                   调用成功返回后触发（含压缩调用），供运行中状态卡展示任务
                   余额；回调必须自行兜底，抛出的异常按任务异常终止处理
        resultHeadMaxChars: 单条结果的开头上限。超出的结果只把开头留在
                   modelText，全文作为材料随记录交给 journal 保存；保存成功后
                   内存记录里的全文即剥离（只留长度标记），读取一律走存储。
                   没有 journal 时不拆分——没有存储就没有材料

    模型请求抛出的异常不向外抛，记入 TaskOutcome.error；CancelledError 照常传播。
    """
    # 能力说明在任务开始时取一次，中途不刷新
    active: dict[str, Capability] = {}
    descriptions = []
    for capability in capabilities:
        description = await _describeOne(capability, task)
        if not description:
            continue
        if capability.name in active:
            await logSystemEvent(
                "LLM 能力重名", f"task={task.taskID}, {capability.name} 已有同名能力，后一个不提供",
                LogLevel.WARNING,
            )
            continue
        active[capability.name] = capability
        descriptions.append(description)
    instructions = buildOperationInstructions(descriptions)

    # records 收本任务的新操作（交回 TaskOutcome 与统计）；renderRecords 是渲染
    # 进模型输入的操作记录，从继承记录起步、随新操作增长；recordsOut 是与
    # 调用方共用的列表（开头含分叉继承的记录），任务运行中审核分叉重试取它即是全部进度
    records: list[OperationRecord] = []
    renderRecords: list[OperationRecord] = [*inheritedRecords]
    nextIndex = max((record.operation.index for record in inheritedRecords), default=0) + 1
    if recordsOut is not None:
        recordsOut.extend(inheritedRecords)
    rejectReason = ""
    modelCalls = 0

    def _outcome(status: TaskStatus, detail: str = "", error: Exception | None = None) -> TaskOutcome:
        return TaskOutcome(
            status=status, records=tuple(records), modelCalls=modelCalls,
            detail=detail, error=error,
        )

    while modelCalls < maxModelCalls:
        if task.stopEvent.is_set():
            await _logStopped(task, modelCalls, maxModelCalls, "下一次调用模型前")
            return _outcome(TaskStatus.STOPPED, "在调用模型前收到停止信号")

        if journal is not None:
            try:
                journal.checkReady()
            except Exception as e:
                await _logAborted(task, modelCalls, maxModelCalls, "LLM 工作上下文存储不可用", "调用前", e)
                return _outcome(TaskStatus.FAILED, "工作上下文存储不可用", e)

        # ── 调用模型（操作记录渲染超出容量时先压缩） ──
        appendixText = renderAppendix(renderRecords, rejectReason)
        # 没有记录可压（首轮且无继承记录）时不进入压缩：压无可压，只会白占
        # 一次模型调用额度并耗尽本任务唯一的压缩机会
        if (
            compactor is not None
            and renderRecords
            and modelCalls + 2 <= maxModelCalls
            and compactor.shouldCompact("\n".join(instructions), appendixText)
        ):
            # 压缩是一条真实操作记录：循环先把下一个序号分配给它、再发起压缩，
            # 此后它是本任务的最大序号，新操作从它之后接续。摘要没产出时这个
            # 序号也不复用——压缩器内部可能已把它写进数据库，再用会因序号
            # 重复被数据库唯一约束拒绝
            operation = Operation(
                index=nextIndex, name=COMPACT_OPERATION_NAME, args={},
                modelCall=modelCalls + 1,
            )
            nextIndex += 1
            try:
                compacted = await compactor.compact(operation, tuple(renderRecords))
            except asyncio.CancelledError:
                raise
            except Exception as e:
                await _logAborted(
                    task, modelCalls, maxModelCalls, "LLM 操作记录压缩失败",
                    "压缩操作记录时", e,
                )
                return _outcome(TaskStatus.FAILED, "操作记录压缩失败", e)
            # 摘要调用计入调用上限；摘要没产出（无前段可压 / 摘要失败）也占用一次
            modelCalls += 1
            if compacted.summary is not None:
                # 摘要产出即成为一条已完成的操作：本任务记录与 recordsOut 从此都含它
                records.append(compacted.summary)
                if recordsOut is not None:
                    recordsOut.append(compacted.summary)
                renderRecords = [compacted.summary, *compacted.kept]
                appendixText = renderAppendix(renderRecords, rejectReason)

        modelCalls += 1
        try:
            output = await callModel(
                instructions=instructions,
                appendix=appendixText,
            )
        except asyncio.CancelledError:
            raise
        except Exception as e:
            await _logAborted(
                task, modelCalls, maxModelCalls, "LLM 模型请求失败",
                f"调用失败：{type(e).__name__}", e,
            )
            return _outcome(TaskStatus.FAILED, f"模型请求失败：{type(e).__name__}", e)
        rejectReason = ""
        if task.stopEvent.is_set():
            await _logStopped(task, modelCalls, maxModelCalls, "模型返回后")
            return _outcome(TaskStatus.STOPPED, "模型请求返回后收到停止信号")

        # 这是，操作数应该是已落账的记录数（本批的尚未执行），与终态汇总同口径
        if progressCallback is not None:
            await progressCallback(modelCalls, len(records))

        # ── 整批解析与校验：任何一处不合法，整批零执行 ──
        try:
            batch = parseBatch(output)
        except BatchFormatError as e:
            rejectReason = str(e)
            await _logRejected(task, modelCalls, maxModelCalls, rejectReason)
            continue

        problems = []
        for position, (name, args) in enumerate(batch.operations, start=1):
            reason = await _validateOne(active, name, args, task)
            if reason:
                problems.append(f"第 {position} 个操作（{name}）：{reason}")
        if problems:
            rejectReason = "\n".join(problems)
            await _logRejected(task, modelCalls, maxModelCalls, rejectReason)
            continue

        # ── 整批校验通过：预构造本批操作（index 在此确定），能力先行准备 ──
        operations = tuple(
            Operation(index=nextIndex + i, name=name, args=args, modelCall=modelCalls)
            for i, (name, args) in enumerate(batch.operations)
        )
        nextIndex += len(operations)

        if task.stopEvent.is_set():
            # 校验的 await 间隙里，任务的运行可能收到停止信号，
            # 在此先于 presubmit 挡住审批投递，避免投出永远不会被等待的审批卡
            await _logStopped(task, modelCalls, maxModelCalls, "整批校验通过后")
            return _outcome(TaskStatus.STOPPED, "整批校验通过后收到停止信号")

        # pre-submit：本批的每个能力调用请求，在校验通过后，成批送去审批
        # 能力内部自行兜底，异常只记 WARNING、不阻断本批处理。
        batchByCapability: dict[str, list[Operation]] = {}
        for operation in operations:
            batchByCapability.setdefault(operation.name, []).append(operation)
        for name, capabilityOperations in batchByCapability.items():
            presubmit = active[name].presubmit
            if presubmit is None:
                continue
            try:
                await presubmit(tuple(capabilityOperations), task)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                await logSystemEvent(
                    "LLM 能力准备异常", f"task={task.taskID}, capability={name}",
                    LogLevel.WARNING, exception=e,
                )

        # ── 按序处理：前一个没成功，后面的不再开始 ──
        batchSucceeded = True
        for operation in operations:
            stoppedBeforeExecution = False

            if not batchSucceeded:
                result = OperationResult(status=OperationStatus.SKIPPED)
            else:
                if task.stopEvent.is_set():
                    await _logStopped(task, modelCalls, maxModelCalls, f"操作 #{operation.index} 开始前")
                    return _outcome(TaskStatus.STOPPED, f"在操作 #{operation.index} 开始前收到停止信号")
                if journal is not None:
                    try:
                        await journal.beforeOperation(operation)
                    except Exception as e:
                        await _logAborted(
                            task, modelCalls, maxModelCalls, "LLM 操作执行前保存失败",
                            f"调用，操作 #{operation.index}", e,
                        )
                        return _outcome(TaskStatus.FAILED, f"操作 #{operation.index} 执行前保存失败", e)
                if task.stopEvent.is_set():
                    stoppedBeforeExecution = True
                    result = OperationResult(status=OperationStatus.SKIPPED)
                else:
                    result = await _handleOne(active[operation.name], operation, task)
                    # 没有存储就没有材料：不拆分，全文照常交给模型
                    # （只有不经 runRequest 的直调才会没有 journal）
                    if journal is not None:
                        result = _splitLongResult(result, resultHeadMaxChars)

            record = OperationRecord(operation=operation, result=result, taskID=task.taskID)
            records.append(record)
            renderRecords.append(record)
            if recordsOut is not None:
                recordsOut.append(record)
            if journal is not None:
                try:
                    await journal.afterOperation(record)
                except Exception as e:
                    # 实际执行结果先进入内存记录；保存失败作为任务故障另行报告。
                    await _logAborted(
                        task, modelCalls, maxModelCalls, "LLM 操作结果保存失败",
                        f"调用，操作 #{operation.index}", e,
                    )
                    return _outcome(TaskStatus.FAILED, f"操作 #{operation.index} 的结果保存失败", e)
                if record.result.material:
                    # 全文已由存储保管：内存里只留开头与长度标记，记录随任务被
                    # 长期持有（审核分叉重试），不能把每条长结果的全文都带着
                    record = replace(record, result=replace(record.result, material=""))
                    records[-1] = record
                    renderRecords[-1] = record
                    if recordsOut is not None:
                        recordsOut[-1] = record
            if stoppedBeforeExecution:
                await _logStopped(task, modelCalls, maxModelCalls, f"操作 #{operation.index} 执行前保存期间")
                return _outcome(TaskStatus.STOPPED, f"操作 #{operation.index} 执行前保存期间收到停止信号")
            if result.status not in _SUCCESS_STATUSES:
                batchSucceeded = False

        # 带结束信号的批次只有全部处理成功才算正常完成；否则把结果交还模型
        if batch.end and batchSucceeded:
            return _outcome(TaskStatus.COMPLETED)

    rejectSuffix = (
        f"；最后一次输出整批没有执行：{rejectReason[:_LOG_DETAIL_LEN]}" if rejectReason else ""
    )
    limitDetail = (
        f"task={task.taskID}, 达到模型调用上限（{maxModelCalls} 次），任务结束{rejectSuffix}"
    )
    await logSystemEvent("LLM 任务达到调用上限", limitDetail, LogLevel.WARNING)
    return _outcome(TaskStatus.LIMIT_REACHED, f"已调用模型 {modelCalls} 次{rejectSuffix}")




async def _describeOne(capability: Capability, task: TaskInfo) -> str:
    try:
        return capability.describe(task)
    except Exception as e:
        # 一个能力的说明出错不影响其他能力，本任务不提供它
        await logSystemEvent(
            "LLM 能力说明异常", f"task={task.taskID}, capability={capability.name}",
            LogLevel.ERROR, exception=e,
        )
        return ""


async def _validateOne(active: dict[str, Capability], name: str, args: dict, task: TaskInfo) -> str | None:
    capability = active.get(name)
    if capability is None:
        available = "、".join(active) or "无"
        return f"没有这个能力；可用的能力：{available}"

    try:
        return await capability.validate(args, task)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        # 校验没有副作用，出错时按不合法处理即可
        await logSystemEvent(
            "LLM 操作校验异常", f"task={task.taskID}, op={name}",
            LogLevel.ERROR, exception=e,
        )
        return f"校验时出错（{type(e).__name__}）"


async def _handleOne(capability: Capability, operation: Operation, task: TaskInfo) -> OperationResult:
    try:
        result = await capability.handle(operation, task)
        if not isinstance(result, OperationResult):
            raise TypeError(f"handle 应返回 OperationResult，实际是 {type(result).__name__}")
        return result
    except asyncio.CancelledError:
        raise
    except Exception as e:
        # 处理阶段可能已经产生副作用，异常时无法确认做到了哪一步
        await logSystemEvent(
            "LLM 操作处理异常", f"task={task.taskID}, #{operation.index} {operation.name}",
            LogLevel.ERROR, exception=e,
        )
        return OperationResult(
            status=OperationStatus.UNCERTAIN,
            modelText=f"处理时出错（{type(e).__name__}），无法确认是否已经生效",
        )


def _splitLongResult(result: OperationResult, maxChars: int) -> OperationResult:
    """
    结果文字超过开头上限时拆成「开头 + 全文材料」。

    对一切能力一视同仁——循环不认识「工具」或「网页」，只知道结果有多长。
    能力自带 material 交回时以它为全文，不拿开头文字覆盖。
    """
    if len(result.modelText) <= maxChars:
        return result
    full = result.material or result.modelText
    return replace(result, modelText=result.modelText[:maxChars], material=full, materialChars=len(full))


async def _logRejected(task: TaskInfo, modelCalls: int, maxModelCalls: int, reason: str) -> None:
    """为被拒绝的批次记下日志——通常是因为模型的输出格式错误而被拒绝。"""
    await logSystemEvent(
        "LLM 操作批次未执行",
        f"task={task.taskID}, 第 {modelCalls}/{maxModelCalls} 次调用被拒："
        f"{reason[:_LOG_DETAIL_LEN]}，整批未执行，继续下一次调用",
        LogLevel.WARNING,
    )


async def _logAborted(
    task: TaskInfo, modelCalls: int, maxModelCalls: int, title: str, where: str, e: Exception,
) -> None:
    """为异常终止的任务记下日志；where 说明第几次调用的哪个环节出了问题。"""
    await logSystemEvent(
        title,
        f"task={task.taskID}, 第 {modelCalls}/{maxModelCalls} 次{where}，任务终止",
        LogLevel.ERROR, exception=e,
    )


async def _logStopped(task: TaskInfo, modelCalls: int, maxModelCalls: int, stage: str) -> None:
    """为收到停止信号而结束的任务记下日志；stage 说明停在了哪个位置。"""
    await logSystemEvent(
        "LLM 任务被停止",
        f"task={task.taskID}, 已调用 {modelCalls}/{maxModelCalls} 次，{stage}收到停止信号，任务停止",
        LogLevel.WARNING,
    )
