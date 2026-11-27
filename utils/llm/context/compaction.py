"""
utils/llm/context/compaction.py

输入逼近容量时把前段操作记录压成摘要。

阈值以字符估算（无 token 用量）：system 消息 + 操作说明 + user 文本 + 操作
记录渲染合计达到容量的触发比例即压缩（图片载荷不占文本容量，不计）。压缩后
模型输入里的操作记录换成「摘要 + 保留尾部」，持久层同步删前段、插摘要行；一个
任务只尝试压缩一次——摘要没产出（无前段可压 / 调用失败 / 空返回）之后不再
尝试，输入仍超交由供应商报错。容量与发起摘要调用的函数由任务入口注入。
"""

import asyncio
import math
from collections.abc import Awaitable, Callable
from types import SimpleNamespace

from config import LLM_COMPACT_KEEP_TAIL_RATIO, LLM_COMPACT_TRIGGER_RATIO

from utils.core.logger import logSystemEvent, LogLevel
from utils.llm.client import ModelInput
from utils.llm.operation.types import (
    CompactionResult,
    Operation,
    OperationRecord,
    OperationResult,
    OperationStatus,
)

from .history import renderHistoryRecord
from .store import ContextStore




# 压缩摘要的 system 指令：产出不进操作解析，只作为后续调用的前情材料
_COMPACT_SYSTEM_MESSAGES = [
    "你是一个工作上下文压缩器。下面是同一个任务里已经执行过的操作记录前段，"
    "把它压缩成一份摘要，供该任务后续的模型调用当作前情参考。",
    "摘要必须保留：用户请求与约束、已执行的操作与关键结果、未完成的工作、"
    "需要记住的注意事项；区分每个操作的执行状态（已完成 / 已送审 / 失败 / 结果不确定）。",
    "直接输出摘要正文，不要开头客套，不要输出操作格式。",
]


def _userContentTextLength(userContent: str | list) -> int:
    """估算 user 内容的文本长度；图片的 base64 载荷不计——压缩操作记录省不出图片的量。"""
    if isinstance(userContent, str):
        return len(userContent)
    return sum(
        len(item["text"]) for item in userContent
        if isinstance(item, dict) and item.get("type") == "text"
    )


def makeCompactor(
    store: ContextStore, contextID: str, taskID: str, modelInput: ModelInput,
    *, capacity: int, requestModel: Callable[..., Awaitable[str]],
):
    """
    构造任务的工作上下文压缩器。

    capacity 是本任务的输入容量（字符），开头上限与压缩阈值同源取它；
    requestModel(summaryInput, instructions=...) 发起摘要调用。
    """
    threshold = capacity * LLM_COMPACT_TRIGGER_RATIO
    baseLen = (
        sum(len(message) for message in modelInput.systemMessages)
        + _userContentTextLength(modelInput.userContent)
    )
    exhausted = False

    def shouldCompact(instructionsText: str, appendixText: str) -> bool:
        if exhausted:
            return False
        return baseLen + len(instructionsText) + len(appendixText) >= threshold

    async def compact(
        operation: Operation, records: tuple[OperationRecord, ...],
    ) -> "CompactionResult":
        nonlocal exhausted
        exhausted = True

        def keepCount(total: int) -> int:
            return max(1, math.ceil(total * LLM_COMPACT_KEEP_TAIL_RATIO))

        keepRender = keepCount(len(records))
        if keepRender >= len(records):
            return CompactionResult(summary=None, kept=records)

        # 持久层按同一比例圈定保留尾部；前段渲染成摘要材料（历史渲染器，含跨任务行）
        rows = await store.readRecords(contextID)
        splitRows = len(rows) - keepCount(len(rows))
        if splitRows <= 0:
            return CompactionResult(summary=None, kept=records)
        material = "\n".join(renderHistoryRecord(row) for row in rows[:splitRows])

        summaryInput = ModelInput(
            systemMessages=_COMPACT_SYSTEM_MESSAGES,
            userContent=material,
            model=modelInput.model,
            maxTokens=modelInput.maxTokens,
            temperature=modelInput.temperature,
        )
        try:
            summaryText = (await requestModel(summaryInput, instructions=[])).strip()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            await logSystemEvent(
                "LLM 工作上下文压缩摘要失败",
                f"task={taskID}, context={contextID}, {type(e).__name__}", LogLevel.WARNING, exception=e,
            )
            return CompactionResult(summary=None, kept=records)
        if not summaryText:
            await logSystemEvent(
                "LLM 工作上下文压缩摘要为空", f"task={taskID}, context={contextID}", LogLevel.WARNING,
            )
            return CompactionResult(summary=None, kept=records)

        # 持久化失败（存储故障）向循环传播，按任务失败处理；成功即落一条
        # 真实操作行（operation 携带循环占好的序号），返回记录与普通操作同构
        await store.compactContext(
            contextID, taskID, operation.index, rows[splitRows]["position"], summaryText,
        )
        return CompactionResult(
            summary=OperationRecord(
                operation=operation,
                result=OperationResult(status=OperationStatus.DONE, modelText=summaryText),
                taskID=taskID,
            ),
            kept=tuple(records[len(records) - keepRender:]),
        )

    return SimpleNamespace(shouldCompact=shouldCompact, compact=compact)
