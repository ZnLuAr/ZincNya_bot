"""
utils/llm/task.py

任务入口：把一个请求交给操作循环跑完。首次生成与审核分叉重试共用。

    - runRequest：运行一个任务（可带 ForkStart 从既有上下文分叉），发言和记忆
      操作怎么送出由调用方给的能力决定
    - collectOutput：发言和记忆操作只收集、不送出的封装，供评估脚本使用
"""

import asyncio
import time
import uuid
from dataclasses import dataclass, replace

from config import LLM_COMPACT_DEFAULT_CAPACITY_CHARS, LLM_RESULT_HEAD_RATIO

from utils.core.logger import logSystemEvent, LogLevel
from utils.llm.capability import (
    makeCollectingMemoryCapability,
    makeCollectingMessageCapability,
    makeReadCapability,
)
from utils.llm.client import ModelInput, appendToUserContent, prepareModelInput, requestModelOutput
from utils.llm.config import getContextInputCapacityChars
from utils.llm.context.chatSync import extractSentRowIDs, makeChatSyncFetcher
from utils.llm.context.compaction import makeCompactor
from utils.llm.context.history import buildHistoryBlock
from utils.llm.context.journal import ContextJournal
from utils.llm.context.lifecycle import getContextStore
from utils.llm.execution import executionSlot, registerTask, unregisterTask
from utils.llm.models import CollectedOutput, TaskRequest
from utils.llm.operation import (
    Capability,
    OperationRecord,
    TaskInfo,
    TaskOutcome,
    TaskStatus,
    listCapabilities,
    runTask,
)
from utils.llm.review.approval import discardTaskTickets
from utils.llm.review.basis import registerTaskBasis




@dataclass(frozen=True, kw_only=True)
class ForkStart:
    """分叉重试的启动参数：以目标操作为分叉点创建新任务。"""

    parentContextID: str
    modelInput: ModelInput    # 产生目标操作那次实际使用的输入，重试直接复用，不重新准备
    inheritedRecords: tuple[OperationRecord, ...] = ()    # 目标操作之前已完成的记录（不含目标本身），
                                                          # 重试任务把它们当作已有进度持续渲染给模型
    retryNote: str = ""    # 重试意图说明，追加在复用输入的 user 内容尾部
    sourceTaskID: str = ""    # 来源任务（审核卡来源行与日志用）
    sourceOperationIndex: int = 0   # 来源操作的索引




# 请求记录（tasks.metadata）里保存的请求正文截断长度
_REQUEST_SNIPPET_LEN = 2000




def _buildTaskMetadata(request: TaskRequest, task: TaskInfo, fork: ForkStart | None) -> dict:
    """
    构造请求记录：触发任务的原始请求摘要，随任务创建落进 tasks.metadata 加密列。

    当前没有读取方，为事后诊断与未来检索保留——任务是异步执行的，出错时
    只有从这里才能还原「当时用户要的是什么」。
    """
    metadata = {
        "chatID": task.chatID,
        "userID": request.userID,
        "triggerMessageID": request.triggerMessageID,
        "request": (request.userMessage or "")[:_REQUEST_SNIPPET_LEN],
        "includeContext": request.includeContext,
        "at": time.time(),
    }
    if fork is not None:
        metadata["fork"] = {
            "sourceTaskID": fork.sourceTaskID,
            "sourceOperationIndex": fork.sourceOperationIndex,
            "retryNote": fork.retryNote[:_REQUEST_SNIPPET_LEN],
        }
    return metadata


def _inputCapacityChars() -> int:
    """输入容量（字符），未配置时取保守默认；开头上限与压缩阈值同源取它。"""
    return getContextInputCapacityChars() or LLM_COMPACT_DEFAULT_CAPACITY_CHARS


def _resultHeadMaxChars() -> int:
    """单条结果的开头上限：输入容量 × 比例；容量放宽时与压缩阈值一起放宽。"""
    return int(_inputCapacityChars() * LLM_RESULT_HEAD_RATIO)




async def runRequest(
    request: TaskRequest,
    *,
    capabilities: list[Capability],
    feedback: str = "",
    taskID: str = "",
    fork: ForkStart | None = None,
    progressCallback=None,
    bot=None,
) -> TaskOutcome:
    """
    为一个请求运行操作循环。

    参数:
        capabilities: 调用方构造的能力（发言、记忆操作）；init 时登记的外部能力
                      （如 AFC 工具）由这里追加
        feedback: 本次生成的补充信息，交给输入准备层拼入模型输入和记忆查询，
                  原请求保持不变（fork 模式忽略——分叉复用输入快照不重新准备，
                  补充说明由调用方拼进 ForkStart.retryNote）
        taskID: 本次执行使用的任务 ID，留空则生成。它是执行的属性而不是请求的
                属性——状态卡要在任务开始前投递，入口预生成后传入；审核重试
                复用原 request 时不传，自动拿到新 ID，不会撞持久化主键
        fork: 分叉重试参数。上下文由 forkContext 从父上下文复制（不切换聊天的
                当前上下文），模型输入复用 ForkStart.modelInput，目标操作之前
                的记录交给操作循环当作已有进度持续渲染
        progressCallback: 透传给操作循环的进度回调（每次模型调用后触发），
                状态卡层用它改写运行中的卡片
        bot: 入口注入的 Bot 实例（stopEvent 同例的运行期资源），审批投卡等
                能力主动发消息用；控制台评估等入口不传，相关能力自行降级

    每个请求建立工作上下文并保存执行前后的操作与结束状态；includeContext=True
    时共享聊天的当前上下文，同上下文的任务串行执行，前序任务的操作记录注入
    模型输入。模型输入准备一次，循环内每次请求复用；每次调用模型前从上下文的
    聊天接入位置补入此后的原聊天消息（独立上下文不补）。输入、模型或存储失败
    记入 TaskOutcome（status=FAILED，error 为原异常）。
    取消会等候数据库收尾再传播，返回结果携带 taskID 与 contextID。
    """
    # 身份来自入口校验过的请求，能力只认这里的 chatID / userID
    task = TaskInfo(
        taskID=taskID or str(uuid.uuid4()),
        chatID=str(request.chatID),
        userID=request.userID,
        triggerMessageID=request.triggerMessageID,
        includeContext=request.includeContext,
        # 若任务不是 Fork，则视为没有源上下文，并且源上下文索引置为 0
        sourceTaskID=fork.sourceTaskID if fork is not None else "",
        sourceOperationIndex=fork.sourceOperationIndex if fork is not None else 0,
        bot=bot,
    )

    # 创建上下文，及其之前的验证工作。
    contextID = ""
    try:
        store = getContextStore()
        await store.initialize()
        await store.checkWritable()

        if fork is None:
            contextID = await store.createContext(task.chatID, shared=request.includeContext)
        else:
            # 分叉点在复制事务内按操作身份（来源任务 + 序号）解析
            # 这样，解析与复制之间没有窗口，压缩重排不会复制出错误前缀
            contextID = await store.forkContext(
                fork.parentContextID, fork.sourceTaskID, fork.sourceOperationIndex,
            )
    except Exception as e:
        await logSystemEvent(
            "LLM 工作上下文创建失败", f"task={task.taskID}, error={type(e).__name__}", LogLevel.ERROR,
        )
        return TaskOutcome(
            status=TaskStatus.FAILED, detail="工作上下文创建失败", error=e,
            taskID=task.taskID, contextID=contextID,
        )

    # 上下文创建成功后回填 TaskInfo，能力层组装审核项定位时读取
    task = replace(task, contextID=contextID)

    # 执行权：同一共享上下文一次只跑一个任务；排队期间被停止的请求在此作废。
    # 独立上下文一次性使用，不建门（否则每个请求都会留下永久门条目）；
    # 分叉得到的子上下文同样一次性，不参与共享串行
    async with executionSlot(contextID, gated=request.includeContext and fork is None) as valid:
        if not valid:
            await logSystemEvent(
                "LLM 任务排队被作废",
                f"task={task.taskID}, context={contextID}，排队期间同上下文的任务被停止，未开始",
                LogLevel.WARNING,
            )
            return TaskOutcome(
                status=TaskStatus.STOPPED, detail="排队期间同上下文的任务被停止",
                taskID=task.taskID, contextID=contextID,
            )

        # 补新排除集的初始部分：上下文里已通过发言操作呈现过的话（前序任务 /
        # 分叉继承的父任务记录），不再以聊天消息形态重复出现。读取失败按无
        # 历史降级（历史块与排除集共用这一次读取；多补一次只是冗余，不是错误）
        try:
            initialRows = await store.readRecords(contextID)
        except Exception as e:
            initialRows = []
            await logSystemEvent(
                "LLM 工作上下文历史读取失败", f"task={task.taskID}, context={contextID}",
                LogLevel.WARNING, exception=e,
            )
        initialSentRowIDs = extractSentRowIDs(initialRows)

        try:
            await _createTaskRecord(store, contextID, task.taskID, _buildTaskMetadata(request, task, fork))
        except Exception as e:
            await logSystemEvent(
                "LLM 任务记录创建失败", f"task={task.taskID}, error={type(e).__name__}", LogLevel.ERROR,
            )
            return TaskOutcome(
                status=TaskStatus.FAILED, detail="任务记录创建失败", error=e,
                taskID=task.taskID, contextID=contextID,
            )

        registerTask(task, chatID=task.chatID, contextID=contextID, preview=request.displayOriginalMsg)
        forkDetail = (
            f", from={task.sourceTaskID} #{task.sourceOperationIndex}" if task.sourceTaskID else ""
        )
        await logSystemEvent(
            "LLM 任务开始",
            f"task={task.taskID}, chat={task.chatID}, context={contextID}, "
            f"{'共享' if request.includeContext else '独立'}上下文{forkDetail}",
            LogLevel.INFO,
        )
        # 登记运行之后的执行都收在这层 try 里，finally 保证 unregisterTask；
        # 任务行创建失败发生在登记之前，走上方就地 return，不进这层
        try:
            modelCalls = 0
            # 这个列表与任务循环共用：循环每完成一个操作就追加一条，审核分叉
            # 重试在任务运行中取它，取到的就是当时已发生的全部操作
            liveRecords: list[OperationRecord] = []
            try:
                if fork is None:
                    historyBlock = await buildHistoryBlock(store, contextID, records=initialRows)
                    extraBlocks = list(request.extraBlocks)
                    if historyBlock is not None:
                        extraBlocks.append(historyBlock)
                    modelInput = await prepareModelInput(
                        request.userMessage,
                        request.chatID,
                        includeContext=request.includeContext,
                        userID=request.userID,
                        images=request.images or None,
                        memoryQuery=request.memoryQuery,
                        extraBlocks=extraBlocks,
                        feedback=feedback,
                    )
                else:
                    # 分叉直接复用产生目标操作那次的输入：检索记忆、图片描述等
                    # 材料不重新生成；重试意图追加在 user 内容尾部，每次调用可见
                    modelInput = replace(
                        fork.modelInput,
                        userContent=appendToUserContent(fork.modelInput.userContent, fork.retryNote),
                    )
                registerTaskBasis(task.taskID, contextID, modelInput, liveRecords, request=request)
            except asyncio.CancelledError:
                await _finishInterrupted(store, task.taskID, modelCalls)
                raise
            except Exception as e:
                outcome = TaskOutcome(
                    status=TaskStatus.FAILED,
                    detail=f"准备模型输入失败：{type(e).__name__}",
                    error=e,
                )
            else:
                compactor = makeCompactor(
                    store, contextID, task.taskID, modelInput,
                    capacity=_inputCapacityChars(), requestModel=requestModelOutput,
                )
                fetchChatSyncBlock = makeChatSyncFetcher(
                    store, contextID, task, request, initialSentRowIDs, liveRecords,
                )

                async def _callModel(*, instructions: list[str], appendix: str) -> str:
                    nonlocal modelCalls
                    modelCalls += 1
                    syncBlock = await fetchChatSyncBlock()
                    if syncBlock:
                        appendix = f"{appendix}\n\n{syncBlock}" if appendix else syncBlock
                    return await requestModelOutput(modelInput, instructions=instructions, appendix=appendix)

                try:
                    headMaxChars = _resultHeadMaxChars()
                    outcome = await runTask(
                        task=task,
                        capabilities=[
                            *capabilities,
                            makeReadCapability(
                                store=store, liveRecords=liveRecords, headMaxChars=headMaxChars,
                            ),
                            *listCapabilities(),
                        ],
                        callModel=_callModel,
                        journal=ContextJournal(store, contextID, task.taskID),
                        inheritedRecords=fork.inheritedRecords if fork is not None else (),
                        recordsOut=liveRecords,
                        compactor=compactor,
                        progressCallback=progressCallback,
                        resultHeadMaxChars=headMaxChars,
                    )
                except asyncio.CancelledError:
                    await _finishInterrupted(store, task.taskID, modelCalls)
                    raise
                except Exception as e:
                    outcome = TaskOutcome(
                        status=TaskStatus.FAILED, modelCalls=modelCalls,
                        detail=f"操作循环异常：{type(e).__name__}", error=e,
                    )
        finally:
            unregisterTask(task.taskID)
            # 清掉未被 handle 消费的审批票据（前序失败被 SKIPPED 的工具操作），
            # 卡片标注是尽力而为；任务被取消时不再等待（await 会立刻再抛），
            # 此路清不掉的残留条目仅存于内存，重启即失，卡片点击按失效处理
            try:
                await discardTaskTickets(task.taskID)
            except asyncio.CancelledError:
                raise

        outcome = replace(outcome, taskID=task.taskID, contextID=contextID)
        finalWrite = asyncio.create_task(store.finishTask(task.taskID, outcome.status.value, outcome.modelCalls))
        try:
            await asyncio.shield(finalWrite)
        except asyncio.CancelledError:
            try:
                await _completeCleanup(finalWrite)
            except Exception as e:
                await logSystemEvent(
                    "LLM 任务状态保存失败", f"task={task.taskID}, error={type(e).__name__}", LogLevel.ERROR,
                )
            raise
        except Exception as e:
            await logSystemEvent(
                "LLM 任务状态保存失败", f"task={task.taskID}, error={type(e).__name__}", LogLevel.ERROR,
            )
            return replace(outcome, status=TaskStatus.FAILED, detail="任务结束状态保存失败", error=e)
        if outcome.error is not None:
            await logSystemEvent(
                "LLM 任务失败", f"task={task.taskID}, {outcome.detail}", LogLevel.ERROR,
            )
        return outcome




async def _createTaskRecord(store, contextID: str, taskID: str, metadata: dict) -> None:
    """保存任务的运行初始状态与请求记录；取消时等创建结束，再将已创建的任务标为中断。"""
    async def create():
        await store.createTask(contextID, taskID, metadata=metadata)

    worker = asyncio.create_task(create())
    try:
        await asyncio.shield(worker)
    except asyncio.CancelledError:
        try:
            await _completeCleanup(worker)
        except Exception:
            # 创建失败已由存储层报告；成功创建的任务才需要结束状态。
            pass
        else:
            await _finishInterrupted(store, taskID, 0)
        raise


async def _completeCleanup(worker):
    """等候收尾协程完成，连续取消也保持数据库状态收尾的执行顺序。"""
    while not worker.done():
        try:
            await asyncio.shield(worker)
        except asyncio.CancelledError:
            continue
    return worker.result()


async def _finishInterrupted(store, taskID: str, modelCalls: int):
    """取消任务时保存中断状态和调用次数；写入故障留待启动恢复。"""
    try:
        await _completeCleanup(asyncio.create_task(store.finishTask(taskID, "interrupted", modelCalls)))
    except Exception as e:
        await logSystemEvent(
            "LLM 中断状态保存失败", f"task={taskID}, error={type(e).__name__}", LogLevel.ERROR,
        )


async def collectOutput(
    request: TaskRequest,
    *,
    feedback: str = "",
    logLabel: str = "collect",
) -> CollectedOutput:
    """
    运行一个任务，但发言和记忆操作只收集、不送出；评估脚本用它拿到回复。

    多条发言用空行合并成一条回复。工具调用等外部能力照常执行。
    准备输入或请求模型失败时抛出原异常；任务以其他方式非正常结束时（达到调用
    上限等）交回已收集到的内容，并记一条 WARNING。
    """
    texts: list[str] = []
    actions: list = []

    outcome = await runRequest(
        request,
        capabilities=[
            makeCollectingMessageCapability(texts),
            makeCollectingMemoryCapability(actions),
        ],
        feedback=feedback,
    )

    if outcome.status == TaskStatus.FAILED and outcome.error is not None:
        raise outcome.error
    if outcome.status != TaskStatus.COMPLETED:
        await logSystemEvent(
            f"LLM {logLabel} 任务未正常完成",
            f"chatID={request.chatID}, status={outcome.status.value}, {outcome.detail}",
            LogLevel.WARNING,
        )

    return CollectedOutput(reply="\n\n".join(texts), memoryActions=actions)
