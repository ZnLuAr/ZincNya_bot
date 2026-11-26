"""
tests/utils/llm/review/test_approval.py

测试工具审批的票据与投卡（utils/llm/review/approval.py）：
    - submitToolApproval：投递成功 / bot 缺省 / 无 ops / 全部失败 / 部分失败
    - resolveToolApproval：先到先得、已决/未知票据返回 False
    - takeTaskTicket：per-task 暂存的取走语义
    - awaitToolApproval：approved / cancelled / stopped / expired / deliveryFailed
      全路径与双等待竞态
    - cleanupExpiredToolApprovals：在等票据 resolve、已裁决票据不覆盖
    - discardTaskTickets：任务收尾清残留票据
"""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from config import LLM_REVIEW_TTL_SECONDS

import utils.llm.review.approval as approvalModule
from utils.llm.operation.types import Operation, TaskInfo
from utils.llm.review.approval import (
    DECISION_APPROVED,
    DECISION_CANCELLED,
    DECISION_EXPIRED,
    DELIVERY_FAILED,
    awaitToolApproval,
    cleanupExpiredToolApprovals,
    discardTaskTickets,
    finalizeToolReview,
    findTicketByCard,
    resolveToolApproval,
    submitToolApproval,
    takeTaskTicket,
)


_TTL_MARGIN_SECONDS = 60




@pytest.fixture(autouse=True)
def approvalEnv(monkeypatch):
    """隔离 ops 列表、日志与票据表；每个用例的票据起点干净。"""
    monkeypatch.setattr(approvalModule, "getOperatorsWithPermission", lambda permission: ["111", "222"])
    monkeypatch.setattr(approvalModule, "logSystemEvent", AsyncMock())

    approvalModule._tickets.clear()
    approvalModule._taskTickets.clear()
    approvalModule._reviews.clear()
    approvalModule._cardIndex.clear()
    yield
    approvalModule._tickets.clear()
    approvalModule._taskTickets.clear()
    approvalModule._reviews.clear()
    approvalModule._cardIndex.clear()


def _bot():
    """投卡用的 Bot 替身：两位 ops 各收到一张卡。"""
    bot = SimpleNamespace()
    bot.send_message = AsyncMock(side_effect=[
        SimpleNamespace(chat_id=111, message_id=501),
        SimpleNamespace(chat_id=222, message_id=502),
    ])
    return bot


def _task(bot=None, **overrides) -> TaskInfo:
    fields = {"taskID": "t1", "chatID": "100", "bot": bot}
    fields.update(overrides)
    return TaskInfo(**fields)


def _operation(index=1, toolName="web", modelCall=1) -> Operation:
    return Operation(
        index=index, name="tool",
        args={"name": toolName, "parameters": {"url": "https://example.com"}},
        modelCall=modelCall,
    )




# ===========================================================================
# submitToolApproval：投卡
# ===========================================================================

async def test_submitDeliversCardToAllOpsAndStoresEntry():
    bot = _bot()

    ticket = await submitToolApproval(_task(bot), operation=_operation(), toolName="web", anchorIndex=0)

    assert bot.send_message.await_count == 2
    assert not ticket.future.done()  # 已投递、等待裁决
    entry = approvalModule._reviews[ticket.ticketID]
    assert entry["cards"] == [("111", 501), ("222", 502)]
    assert approvalModule._cardIndex["111_501"] == ticket.ticketID
    assert approvalModule._cardIndex["222_502"] == ticket.ticketID
    assert takeTaskTicket("t1", 1) is ticket  # 票据已挂到 per-task 暂存


async def test_submitWithoutBotRecordsDeliveryFailed():
    ticket = await submitToolApproval(_task(bot=None), operation=_operation(), toolName="web", anchorIndex=0)

    assert ticket.future.done() and ticket.future.result() == DELIVERY_FAILED
    assert ticket.ticketID not in approvalModule._reviews
    assert ticket.ticketID not in approvalModule._tickets  # 票据本体不残留


async def test_submitWithoutOpsRecordsDeliveryFailed(monkeypatch):
    monkeypatch.setattr(approvalModule, "getOperatorsWithPermission", lambda permission: [])
    bot = _bot()

    ticket = await submitToolApproval(_task(bot), operation=_operation(), toolName="web", anchorIndex=0)

    assert ticket.future.result() == DELIVERY_FAILED
    bot.send_message.assert_not_awaited()
    assert ticket.ticketID not in approvalModule._tickets


async def test_submitAllFailuresRecordsDeliveryFailed():
    bot = SimpleNamespace()
    bot.send_message = AsyncMock(side_effect=RuntimeError("发送失败"))

    ticket = await submitToolApproval(_task(bot), operation=_operation(), toolName="web", anchorIndex=0)

    assert ticket.future.result() == DELIVERY_FAILED
    assert ticket.ticketID not in approvalModule._reviews
    assert ticket.ticketID not in approvalModule._tickets
    assert takeTaskTicket("t1", 1) is ticket  # 票据仍在暂存，等待方拿到降级结果


async def test_submitRenderingFailureResolvesDeliveryFailed(monkeypatch):
    """卡片渲染抛异常：票据落定 deliveryFailed 且异常上抛——否则等待方会挂到停止。"""
    monkeypatch.setattr(
        approvalModule, "renderToolApprovalCard",
        Mock(side_effect=RuntimeError("渲染失败")),
    )

    with pytest.raises(RuntimeError):
        await submitToolApproval(_task(_bot()), operation=_operation(), toolName="web", anchorIndex=0)

    # 异常路径拿不到返回值，从暂存取票据本体断言降级落定、条目已清
    [ticket] = approvalModule._taskTickets["t1"].values()
    assert ticket.future.done() and ticket.future.result() == DELIVERY_FAILED
    assert ticket.ticketID not in approvalModule._tickets


async def test_submitPartialDeliveryStillDelivered():
    """一位 ops 收到即算已投递；失败的那位不进反查索引。"""
    bot = SimpleNamespace()
    bot.send_message = AsyncMock(side_effect=[
        RuntimeError("第一位发送失败"),
        SimpleNamespace(chat_id=222, message_id=502),
    ])

    ticket = await submitToolApproval(_task(bot), operation=_operation(), toolName="web", anchorIndex=0)

    assert not ticket.future.done()
    assert approvalModule._reviews[ticket.ticketID]["cards"] == [("222", 502)]
    assert "222_502" in approvalModule._cardIndex
    assert "111_501" not in approvalModule._cardIndex




# ===========================================================================
# resolveToolApproval 与票据查找
# ===========================================================================

async def test_resolveApprovesPendingTicket():
    ticket = await submitToolApproval(_task(_bot()), operation=_operation(), toolName="web", anchorIndex=0)

    assert resolveToolApproval(ticket.ticketID, DECISION_APPROVED) is True
    assert ticket.future.result() == DECISION_APPROVED
    # 二次裁决（另一位 ops 点了取消）落空
    assert resolveToolApproval(ticket.ticketID, DECISION_CANCELLED) is False
    assert ticket.future.result() == DECISION_APPROVED


async def test_resolveUnknownTicketReturnsFalse():
    assert resolveToolApproval("nosuch", DECISION_APPROVED) is False


async def test_findTicketByCardResolvesDeliveredCard():
    ticket = await submitToolApproval(_task(_bot()), operation=_operation(), toolName="web", anchorIndex=0)

    assert findTicketByCard("111", 501) is ticket
    assert findTicketByCard("111", 999) is None


async def test_takeTaskTicketConsumesOnce():
    ticket = await submitToolApproval(_task(_bot()), operation=_operation(), toolName="web", anchorIndex=0)

    assert takeTaskTicket("t1", 1) is ticket
    assert takeTaskTicket("t1", 1) is None  # 取走即出暂存
    assert takeTaskTicket("t1", 2) is None  # 免审操作无票据




# ===========================================================================
# awaitToolApproval：全路径
# ===========================================================================

def _deliveredTicket(bot=None):
    """同步预置一张已投递的票据（不经真实投卡）。"""
    loop = asyncio.get_running_loop()
    ticket = approvalModule.ToolApprovalTicket(
        ticketID="tick1", taskID="t1", chatID="100",
        operationIndex=1, toolName="web", parameters={"url": "u"},
        anchorIndex=3, bot=bot, future=loop.create_future(),
    )
    approvalModule._tickets[ticket.ticketID] = ticket
    approvalModule._taskTickets.setdefault("t1", {})[1] = ticket
    approvalModule._reviews[ticket.ticketID] = {
        "taskID": "t1", "chatID": "100",
        "cards": [("111", 501)], "createdAt": 0.0,
    }
    approvalModule._cardIndex["111_501"] = ticket.ticketID
    return ticket


async def test_awaitReturnsPreResolvedApproval():
    """提前获批（presubmit 投卡后立刻批准、handle 才开始等）：立即返回。"""
    ticket = _deliveredTicket()
    resolveToolApproval(ticket.ticketID, DECISION_APPROVED)

    stopEvent = asyncio.Event()
    assert await awaitToolApproval(ticket, stopEvent) == DECISION_APPROVED
    # 裁决路径不删条目：approve 后的卡片更新由回调侧做
    assert ticket.ticketID in approvalModule._reviews


async def test_awaitWakesOnLateApproval():
    ticket = _deliveredTicket()
    stopEvent = asyncio.Event()

    async def approveLater():
        await asyncio.sleep(0.01)
        resolveToolApproval(ticket.ticketID, DECISION_APPROVED)

    approveTask = asyncio.create_task(approveLater())
    assert await awaitToolApproval(ticket, stopEvent) == DECISION_APPROVED
    await approveTask


async def test_awaitStopInvalidatesCardsAndRemovesEntry():
    bot = SimpleNamespace()
    bot.edit_message_text = AsyncMock()
    ticket = _deliveredTicket(bot=bot)
    stopEvent = asyncio.Event()

    async def stopLater():
        await asyncio.sleep(0.01)
        stopEvent.set()

    stopTask = asyncio.create_task(stopLater())
    assert await awaitToolApproval(ticket, stopEvent) == "stopped"
    await stopTask

    bot.edit_message_text.assert_awaited_once()
    kwargs = bot.edit_message_text.await_args.kwargs
    assert kwargs["chat_id"] == "111" and kwargs["message_id"] == 501
    assert "未执行" in kwargs["text"]
    assert ticket.ticketID not in approvalModule._reviews
    assert "111_501" not in approvalModule._cardIndex
    assert ticket.ticketID not in approvalModule._tickets


async def test_awaitExpiredEditsCardsWithExpiryNote():
    """cleanup 触发的 expired：等待方醒来编辑卡片、收尾条目。"""
    bot = SimpleNamespace()
    bot.edit_message_text = AsyncMock()
    ticket = _deliveredTicket(bot=bot)
    stopEvent = asyncio.Event()

    async def expireLater():
        await asyncio.sleep(0.01)
        ticket.future.set_result(DECISION_EXPIRED)

    expireTask = asyncio.create_task(expireLater())
    assert await awaitToolApproval(ticket, stopEvent) == DECISION_EXPIRED
    await expireTask

    assert "已过期" in bot.edit_message_text.await_args.kwargs["text"]
    assert ticket.ticketID not in approvalModule._tickets


async def test_awaitDeliveryFailedPassesThrough():
    loop = asyncio.get_running_loop()
    ticket = approvalModule.ToolApprovalTicket(
        ticketID="tick1", taskID="t1", chatID="100",
        operationIndex=1, toolName="web", parameters={}, anchorIndex=0,
        future=loop.create_future(),
    )
    ticket.future.set_result(DELIVERY_FAILED)

    assert await awaitToolApproval(ticket, asyncio.Event()) == DELIVERY_FAILED


async def test_stopWinsOverSimultaneousApproval():
    """停止与批准同时落定：取保守的 stopped——停止后才点下的批准不执行。"""
    ticket = _deliveredTicket()
    stopEvent = asyncio.Event()
    resolveToolApproval(ticket.ticketID, DECISION_APPROVED)
    stopEvent.set()  # 两个都已完成

    assert await awaitToolApproval(ticket, stopEvent) == "stopped"
    assert ticket.ticketID not in approvalModule._tickets




# ===========================================================================
# cleanupExpiredToolApprovals 与 discardTaskTickets
# ===========================================================================

async def test_cleanupResolvesWaitingTicketWithoutRemovingEntry():
    """在等的过期票据只 resolve（卡片编辑由等待方做），条目保留。"""
    ticket = _deliveredTicket()
    approvalModule._reviews[ticket.ticketID]["createdAt"] = time_old()

    cleanupExpiredToolApprovals()

    assert ticket.future.result() == DECISION_EXPIRED
    assert ticket.ticketID in approvalModule._reviews  # 等待方醒来处理


async def test_cleanupDoesNotOverrideResolvedTicket():
    """已裁决（等回调收尾）的过期票据不被 cleanup 覆盖成 expired。"""
    ticket = _deliveredTicket()
    resolveToolApproval(ticket.ticketID, DECISION_CANCELLED)
    approvalModule._reviews[ticket.ticketID]["createdAt"] = time_old()

    cleanupExpiredToolApprovals()

    assert ticket.future.result() == DECISION_CANCELLED


async def test_cleanupKeepsFreshEntry():
    ticket = _deliveredTicket()
    approvalModule._reviews[ticket.ticketID]["createdAt"] = time.time()

    cleanupExpiredToolApprovals()

    assert not ticket.future.done()
    assert ticket.ticketID in approvalModule._reviews


async def test_discardTaskTicketsMarksLeftoverCards():
    """任务收尾：未被 handle 消费的票据（前序失败被 SKIPPED）卡片标注未执行。"""
    bot = SimpleNamespace()
    bot.edit_message_text = AsyncMock()
    ticket = _deliveredTicket(bot=bot)

    await discardTaskTickets("t1")

    assert "本次未执行" in bot.edit_message_text.await_args.kwargs["text"]
    assert ticket.ticketID not in approvalModule._tickets
    assert "t1" not in approvalModule._taskTickets


async def test_finalizeKeepsTaskStagingForHandle():
    """
    裁决生效后 finalize 删审批项，但保留 per-task 暂存——取消裁决可能发生在
    handle 取用之前，暂存被删会让取消变成免审直接执行。
    """
    ticket = _deliveredTicket()
    resolveToolApproval(ticket.ticketID, DECISION_CANCELLED)

    finalizeToolReview(ticket.ticketID)

    assert ticket.ticketID not in approvalModule._reviews
    assert "111_501" not in approvalModule._cardIndex
    assert takeTaskTicket("t1", 1) is ticket  # handle 仍能取到、按取消处理
    assert takeTaskTicket("t1", 1) is None


def time_old() -> float:
    return time.time() - LLM_REVIEW_TTL_SECONDS - _TTL_MARGIN_SECONDS
