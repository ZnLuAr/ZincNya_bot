"""
utils/llm/capability/material.py

范围读取能力（read）：按字符范围读取某条操作结果保存的完整材料。

结果过长的操作（由公共循环按输入容量判定）只把开头交给模型，全文随记录交上下文
存储保管；模型需要后面的内容时用 read 分段读取，不必重新执行已经成功的操作。
材料一律从存储读取——内存里的记录在保存后只留开头与长度标记，所以存储侧的
释放状态（上下文的材料总量上限）对运行中的任务同样成立。

定位按任务与操作序号而不是行位置：上下文压缩会重排行位置，(taskID, operationIndex)
不会变。本任务操作记录里的操作只给序号；之前任务保存的材料按历史块里读取提示
给出的任务 ID 定位。
"""

import asyncio

from utils.core.logger import logSystemEvent, LogLevel
from utils.llm.operation.types import (
    READ_OPERATION_NAME,
    Capability,
    Operation,
    OperationRecord,
    OperationResult,
    OperationStatus,
    TaskInfo,
)


READ_CAPABILITY_NAME = READ_OPERATION_NAME

_ALLOWED_KEYS = {"operation", "task", "offset", "length"}

# 一页的结果 = 范围说明抬头 + 正文 + 结尾提示。页长比开头上限少这么多，
# 是为了保证 read 自己的结果不会被循环再拆成材料
_PAGE_OVERHEAD_CHARS = 200

# 页长的合理性下限。开头上限不足 300 字时页长会被它抬回 100，一页可能再被循环拆分——
# 这种容量连协议说明都放不下，不为它设计
_MIN_PAGE_CHARS = 100




# ============================================================================
# 能力构造
# ============================================================================

def makeReadCapability(*, store, liveRecords: list[OperationRecord], headMaxChars: int) -> Capability:
    """
    构造范围读取能力。

    参数:
        store: 工作上下文存储，材料的唯一事实源
        liveRecords: 本任务到当前为止的全部记录（含分叉继承），按序号查出操作归属的任务
        headMaxChars: 循环的单条结果开头上限；页长由它推出
    """
    maxPageChars = max(_MIN_PAGE_CHARS, headMaxChars - _PAGE_OVERHEAD_CHARS)

    def _describe(task: TaskInfo) -> str:
        return (
            "【read】按字符范围读取某条操作结果保存的完整内容。\n"
            '  {"op": "read", "operation": 3, "offset": 15000}\n'
            "  - 结果过长的操作只把开头交给你，完整内容已保存，记录里会注明并给出读取提示；"
            "需要后面的内容时用它分段读取，不要重新执行那个操作。\n"
            "  - operation：操作序号，即 <OPERATION_LOG> 里该记录 # 后面的数字。\n"
            "  - task：产出该操作的任务 ID。读本任务操作记录里的操作（含分叉继承来的）不用填。\n"
            "  - 读 <WORK_CONTEXT_HISTORY> 里之前任务的记录时，operation 和 task 都照抄那条记录的"
            "读取提示给出的值——历史块里 # 后面的数字是行位置，不是操作序号。\n"
            "  - offset：起始位置，从 0 计，默认 0。\n"
            f" - length：读取长度，默认及最大 {maxPageChars}。"
        )

    async def _validate(args: dict, task: TaskInfo) -> str | None:
        unknownKeys = set(args) - _ALLOWED_KEYS
        if unknownKeys:
            return f"read 操作只接受 operation、task、offset、length 字段，多出了：{'、'.join(sorted(unknownKeys))}"
        if not _isInt(args.get("operation"), minimum=1):
            return "operation 必须是正整数（操作记录里 # 后面的数字）"
        owner = args.get("task")
        if owner is not None and (not isinstance(owner, str) or not owner):
            return "task 必须是非空字符串（任务 ID）"
        if args.get("offset") is not None and not _isInt(args["offset"], minimum=0):
            return "offset 必须是不小于 0 的整数"
        length = args.get("length")
        if length is not None and not _isInt(length, minimum=1, maximum=maxPageChars):
            return f"length 必须是 1 到 {maxPageChars} 之间的整数"
        return None

    async def _handle(operation: Operation, task: TaskInfo) -> OperationResult:
        args = operation.args
        index = args["operation"]
        owner = args.get("task")
        if owner is None:
            record = next((item for item in liveRecords if item.operation.index == index), None)
            if record is None:
                return _failed(f"#{index} 还不存在：操作按顺序处理，只能读取已经执行过的操作")
            owner = record.taskID or task.taskID
        if not task.contextID:
            return _failed("当前任务没有工作上下文，读不到保存的完整内容")

        try:
            lookup = await store.readMaterial(task.contextID, owner, index)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            # 读取没有副作用：存储出错记失败即可，不能按「结果不确定」让模型不敢重试
            await logSystemEvent(
                "LLM 读取材料失败", f"task={task.taskID}, #{index}", LogLevel.ERROR, exception=e,
            )
            return _failed("读取保存的完整内容失败（存储出错）")
        if lookup is None:
            return _failed(f"找不到 #{index} 的记录：可能已被压缩清理，或不在这个对话的上下文里")
        released = lookup.get("materialReleased")
        if released:
            return _failed(
                f"#{index} 的完整内容（{released} 字）已释放：对话里保存的材料总量超过上限时，最早的先释放"
            )
        text = lookup.get("material") or ""
        if not text:
            return _failed(f"#{index} 的结果没有保存完整内容（只有结果过长的操作才有）")

        offset = args.get("offset") or 0
        if offset >= len(text):
            return _failed(f"offset 超出范围：材料共 {len(text)} 字，位置从 0 到 {len(text) - 1}")
        end = min(offset + (args.get("length") or maxPageChars), len(text))
        header = f"[#{index} 的第 {offset}–{end - 1} 字（从 0 计；材料共 {len(text)} 字）]"
        footer = f"[未完：下一段从 offset={end} 开始]" if end < len(text) else "[已到材料末尾]"
        return OperationResult(status=OperationStatus.DONE, modelText=f"{header}\n{text[offset:end]}\n{footer}")

    return Capability(
        name=READ_CAPABILITY_NAME,
        describe=_describe,
        validate=_validate,
        handle=_handle,
    )




# ============================================================================
# 内部工具
# ============================================================================

def _isInt(value, *, minimum: int, maximum: int | None = None) -> bool:
    """整数且落在范围内；bool 是 int 的子类，不算整数。"""
    return type(value) is int and value >= minimum and (maximum is None or value <= maximum)


def _failed(reason: str) -> OperationResult:
    return OperationResult(status=OperationStatus.FAILED, modelText=reason)
