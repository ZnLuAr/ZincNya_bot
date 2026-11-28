"""
utils/llm/operation/types.py

操作循环的数据类型与公共契约。

一次任务从触发消息开始，到模型给出结束信号、达到调用上限、被停止或失败为止。
模型每次输出一批操作；每个操作由对应的能力（Capability）校验并处理，处理的
实际结果记入任务记录并在下一次调用时交还模型。
"""

import asyncio
from enum import Enum
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Protocol




class OperationStatus(str, Enum):
    """单个操作的实际结果。"""

    DONE = "done"               # 已完成：副作用已发生
    SUBMITTED = "submitted"     # 已送审：等待人工批准，副作用尚未发生
    FAILED = "failed"           # 失败：确认没有完成
    UNCERTAIN = "uncertain"     # 结果不确定：无法确认副作用是否发生
    SKIPPED = "skipped"         # 尚未执行：前序操作未成功或执行前收到停止信号


class TaskStatus(str, Enum):
    """任务的结束方式。"""

    COMPLETED = "completed"             # 模型给出结束信号，且该批操作全部处理成功
    LIMIT_REACHED = "limitReached"      # 达到模型调用次数上限
    STOPPED = "stopped"                 # 被停止信号中断
    FAILED = "failed"                   # 模型输入、模型请求或工作上下文存储失败




@dataclass(frozen=True, kw_only=True)
class TaskInfo:
    """
    循环交给能力的可信任务信息。

    chatID / userID / triggerMessageID 由入口在权限校验后填入；模型输出里出现的
    任何 ID 都不能替代它们。stopEvent 由控制入口置位，循环在每次模型调用和每个
    操作开始前检查，模型无法清除。
    contextID 在工作上下文创建后由任务入口回填；sourceTaskID / sourceOperationIndex
    标记分叉来源（空 / 0 表示非分叉任务），供审核卡展示来源。
    bot 是入口注入的 Bot 实例（运行期资源，stopEvent 先例）：审批投卡等能力
    主动发消息用；控制台评估等入口不传，相关能力自行降级。
    """

    taskID: str
    chatID: str
    userID: int | str | None = None
    triggerMessageID: int | None = None
    includeContext: bool = False
    contextID: str = ""
    sourceTaskID: str = ""
    sourceOperationIndex: int = 0
    stopEvent: asyncio.Event = field(default_factory=asyncio.Event)
    bot: object | None = None


@dataclass(frozen=True, kw_only=True)
class Operation:
    """模型输出的一个操作；index 是它在本任务内的序号（从 1 起）。"""

    index: int
    name: str
    args: dict
    modelCall: int = 0


# ForkRef 与 bot_data / 票据之间往返用的键
_FORK_REF_KEYS = ("taskID", "contextID", "operationIndex", "modelCall")


@dataclass(frozen=True)
class ForkRef:
    """
    指向「产生这条待审内容的那个操作」：审核项、工具审批票据都靠它找回操作记录
    （分叉重试、写回执、恢复 reaction），卡片上的任务行也从它还原。

    审核项要跨重启存进 bot_data，所以进出都用 dict（toDict / fromDict）；
    四个键缺一不可，缺了就是损坏的条目，fromDict 直接拒绝。
    """

    taskID: str
    contextID: str
    operationIndex: int
    modelCall: int

    @classmethod
    def of(cls, task: "TaskInfo", operation: "Operation") -> "ForkRef":
        return cls(
            taskID=task.taskID,
            contextID=task.contextID,
            operationIndex=operation.index,
            modelCall=operation.modelCall,
        )

    def toDict(self) -> dict:
        return {
            "taskID": self.taskID,
            "contextID": self.contextID,
            "operationIndex": self.operationIndex,
            "modelCall": self.modelCall,
        }

    @classmethod
    def fromDict(cls, data) -> "ForkRef | None":
        """从 bot_data 读回；不是完整定位（旧条目、损坏条目）时返回 None。"""
        if not isinstance(data, dict) or any(key not in data for key in _FORK_REF_KEYS):
            return None
        return cls(
            taskID=data["taskID"],
            contextID=data["contextID"],
            operationIndex=data["operationIndex"],
            modelCall=data["modelCall"],
        )


@dataclass(frozen=True, kw_only=True)
class OperationResult:
    """
    能力交回的实际结果。

    modelText 在下一次调用时交给模型；display 给 ops 看，留空时展示 modelText。
    chatRowID 是发言落进聊天库的记录 ID（仅发言类操作有值）——补新流程按它
    跳过已呈现的发言，避免同一条话在操作记录和聊天补入里出现两次。

    material 是结果过长时被循环拆出的全文：modelText 只留开头，全文交给上下文
    存储保管后从内存记录里剥离，读取一律走存储；materialChars 是全文长度，
    剥离后仍保留，0 表示这条结果没有保存材料。
    """

    status: OperationStatus
    modelText: str = ""
    display: str = ""
    chatRowID: int | None = None
    material: str = ""
    materialChars: int = 0


@dataclass(frozen=True, kw_only=True)
class OperationRecord:
    """任务记录中的一条：操作及其实际结果。"""

    operation: Operation
    result: OperationResult
    # 产出该记录的任务。分叉任务从父任务继承的记录仍归属父任务——上下文存储
    # 按行归属查档，重试分叉要按这个归属定位，不能想当然用当前任务 ID
    taskID: str = ""




@dataclass(frozen=True, kw_only=True)
class Capability:
    """
    一种操作能力交给循环的四样东西。

    describe(task) -> str
        给模型看的说明，任务开始时取一次；返回空串表示本任务不提供该能力。
    validate(args, task) -> str | None
        无副作用地判断一次操作是否合法；合法返回 None，否则返回给模型看的原因。
    handle(operation, task) -> OperationResult
        执行或送审，交回实际结果。只会在同批操作全部通过 validate 之后被调用。
    presubmit(operations, task) -> None（可选）
        整批操作全部通过校验后、按序处理前，每个在本批出现的能力被调用一次，
        拿到本批属于它的全部操作（index 已预分配）。用于处理开始前的准备
        （如工具审批先整批投卡、不逐个等待）；抛出的异常由循环记 WARNING 后
        照常处理。缺省 None 表示无需准备。
    """

    name: str
    describe: Callable[[TaskInfo], str]
    validate: Callable[[dict, TaskInfo], Awaitable[str | None]]
    handle: Callable[[Operation, TaskInfo], Awaitable[OperationResult]]
    presubmit: Callable[[tuple[Operation, ...], TaskInfo], Awaitable[None]] | None = None




@dataclass(frozen=True, kw_only=True)
class TaskOutcome:
    """任务结束后的汇总；error 仅在任务状态为失败时有值。"""

    status: TaskStatus
    records: tuple[OperationRecord, ...] = ()
    modelCalls: int = 0
    detail: str = ""
    error: Exception | None = None
    taskID: str = ""
    contextID: str = ""




class OperationJournal(Protocol):
    """
    操作记录的保存接口，由循环在执行前后调用。

    checkReady 检查存储是否可用；beforeOperation 保存即将执行的操作，
    afterOperation 保存实际结果，包括因前序失败而跳过的操作。
    保存异常由循环交回任务入口，已发生的实际结果保留在 TaskOutcome 中。
    """

    def checkReady(self) -> None: ...

    async def beforeOperation(self, operation: Operation) -> None: ...

    async def afterOperation(self, record: OperationRecord) -> None: ...




# 压缩操作在记录里的 name；循环构造压缩操作、渲染层按它识别压缩行、
# 持久层写入摘要行时用它当操作名——三处共用同一个名字
COMPACT_OPERATION_NAME = "compact"

# 范围读取能力的操作名；渲染层写读取提示时引用它。放在这里而不是能力包里，
# 是因为渲染层 import 能力包会成环（能力包 → 循环 → 渲染层）
READ_OPERATION_NAME = "read"


@dataclass(frozen=True, kw_only=True)
class CompactionResult:
    """一次工作上下文压缩的结果；summary 为 None 表示没有产生摘要。"""

    summary: OperationRecord | None      # 压缩操作记录（name=COMPACT_OPERATION_NAME）
    kept: tuple[OperationRecord, ...]    # 保留的尾部记录（原 operation.index 不变）


class TaskCompactor(Protocol):
    """
    工作上下文压缩的接口，由任务入口构造、循环在每次调用模型前询问。

    shouldCompact 同步判断输入是否超过容量阈值（instructionsText 是操作说明的
    合并文本，appendixText 是操作记录渲染）；compact 把较早一段记录摘要成一条
    真实操作记录（operation 由循环传入，携带真实序号与摘要调用的编号），并把
    压缩结果写进持久层。摘要调用失败时 compact 返回 summary=None（循环照常
    继续本次模型调用）；持久化失败抛出的异常由循环按任务失败处理。
    """

    def shouldCompact(self, instructionsText: str, appendixText: str) -> bool: ...

    async def compact(
        self, operation: Operation, records: tuple[OperationRecord, ...],
    ) -> CompactionResult: ...
