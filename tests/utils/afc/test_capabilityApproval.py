"""
tests/utils/afc/test_capabilityApproval.py

工具审批的链路集成：真操作循环（runTask）+ 真 tool 能力的 presubmit / handle +
真 approval 票据（投卡走 mock Bot，裁决走回调侧同一入口 resolveToolApproval）。

    - 未裁决时任务阻塞在等待位；批准后放行、取消记 SKIPPED
    - 提前批准（presubmit 投卡后、handle 等待前裁决）：到序立即执行
    - 前序失败：已获批的后续工具记 SKIPPED 不执行，残留票据由任务收尾标注
    - 同批两张审批卡独立裁决（一批准一取消，互不影响）
    - 免审工具不投卡不等待，行为与审批机制引入前一致

工具审批与送出的 autoMode 正交（autoMode 只作用于发言能力，工具总是投卡等
裁决），链路用例不按 autoMode 分支重复。
"""

import asyncio
import json
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

import utils.llm.review.approval as approvalModule
from utils.afc.capability import _handle, _presubmit, _validate
from utils.llm.operation.loop import runTask
from utils.llm.operation.types import (
    Capability,
    OperationResult,
    OperationStatus,
    TaskInfo,
    TaskStatus,
)
from utils.llm.review.approval import (
    DECISION_APPROVED,
    DECISION_CANCELLED,
    discardTaskTickets,
    resolveToolApproval,
)




_OPS_ID = 111




@pytest.fixture(autouse=True)
def approvalEnv(monkeypatch):
    """隔离 ops 列表与日志；票据模块级状态每个用例起点干净。"""
    monkeypatch.setattr(approvalModule, "getOperatorsWithPermission", lambda permission: [_OPS_ID])
    monkeypatch.setattr(approvalModule, "logSystemEvent", AsyncMock())
    monkeypatch.setattr("utils.llm.operation.loop.logSystemEvent", AsyncMock())

    for table in (
        approvalModule._tickets, approvalModule._taskTickets,
        approvalModule._reviews, approvalModule._cardIndex,
    ):
        table.clear()
    yield
    for table in (
        approvalModule._tickets, approvalModule._taskTickets,
        approvalModule._reviews, approvalModule._cardIndex,
    ):
        table.clear()


class _MsgID:
    value = 500


def _bot():
    """投卡 Bot 替身：send_message 发到 ops 私聊（msgID 递增），edit 可查。"""
    bot = SimpleNamespace()
    bot.send_message = AsyncMock(
        side_effect=lambda **kwargs: SimpleNamespace(chat_id=_OPS_ID, message_id=_nextMsgID()),
    )
    bot.edit_message_text = AsyncMock()
    return bot


def _nextMsgID() -> int:
    _MsgID.value += 1
    return _MsgID.value


def _batch(*operations, end=True) -> str:
    payload = json.dumps({"operations": list(operations), "end": end}, ensure_ascii=False)
    return f"<OPERATIONS>{payload}</OPERATIONS>"


class _Model:
    """按顺序返回预设输出的模型回调。"""

    def __init__(self, *outputs):
        self.outputs = list(outputs)

    async def __call__(self, *, instructions, appendix):
        return self.outputs.pop(0)


def _toolOperation(expression="1 + 1") -> dict:
    return {"op": "tool", "name": "calc.calculate", "parameters": {"expression": expression}}


def _capability() -> Capability:
    """真 tool 能力（describe 换常量，不加载工具 schema）。"""
    return Capability(
        name="tool",
        describe=lambda task: "【tool】工具能力",
        validate=_validate,
        handle=_handle,
        presubmit=_presubmit,
    )


def _task(bot) -> TaskInfo:
    return TaskInfo(taskID="t1", chatID="100", userID=42, bot=bot)


@contextmanager
def _env(required: bool, toolResults=None):
    """审批链路的公共 patch：判定固定、校验放行、runTool 按序返回。"""
    runResults = list(toolResults or [])
    runMock = AsyncMock(side_effect=lambda *args, **kwargs: (
        runResults.pop(0) if runResults
        else OperationResult(status=OperationStatus.DONE, modelText="ok")
    ))
    with (
        patch("utils.afc.capability.isApprovalRequired", return_value=required),
        patch("utils.afc.capability.takeTaskBasis", return_value=None),
        patch("utils.afc.capability.validateCall", return_value=None),
        patch("utils.afc.capability.runTool", new=runMock),
    ):
        yield runMock


async def _waitForTickets(count: int) -> dict[int, object]:
    """
    轮询等 presubmit 投完卡，返回 operationIndex → 票据。

    从 _tickets（不删的本体表）收集：handle 随时可能把票据取 out per-task 暂存，
    从暂存收集会和「先取走再裁决」的正确时序赛跑（resolve 不到已取走的票据，
    等待方就永远等）。
    """
    for _ in range(500):
        if len(approvalModule._tickets) >= count:
            return {ticket.operationIndex: ticket for ticket in approvalModule._tickets.values()}
        await asyncio.sleep(0.001)
    raise AssertionError(f"等不到 {count} 张票据（现有 {len(approvalModule._tickets)}）")




# ===========================================================================
# 阻塞等待与裁决放行
# ===========================================================================

async def test_awaitedApprovalBlocksThenRuns():
    """未裁决时任务挂在等待位；批准后放行执行，任务正常完成。"""
    bot = _bot()

    with _env(True) as runMock:
        task = asyncio.create_task(runTask(
            task=_task(bot), capabilities=[_capability()],
            callModel=_Model(_batch(_toolOperation()), _batch()),
        ))
        await _waitForTickets(1)
        await asyncio.sleep(0.01)
        assert not task.done()  # 阻塞在审批等待，未裁决不放行
        assert runMock.await_count == 0

        ticket = next(iter(approvalModule._tickets.values()))
        assert resolveToolApproval(ticket.ticketID, DECISION_APPROVED) is True

        outcome = await task

    assert outcome.status == TaskStatus.COMPLETED
    assert runMock.await_count == 1
    assert outcome.records[0].result.status == OperationStatus.DONE


async def test_cancelledApprovalSkipsTool():
    """取消裁决：工具不执行，记 SKIPPED 回传模型，任务照常走完。"""
    bot = _bot()

    with _env(True) as runMock:
        task = asyncio.create_task(runTask(
            task=_task(bot), capabilities=[_capability()],
            callModel=_Model(_batch(_toolOperation()), _batch()),
        ))
        await _waitForTickets(1)
        ticket = next(iter(approvalModule._tickets.values()))
        resolveToolApproval(ticket.ticketID, DECISION_CANCELLED)
        outcome = await task

    assert runMock.await_count == 0
    assert outcome.records[0].result.status == OperationStatus.SKIPPED
    assert "取消" in outcome.records[0].result.modelText


async def test_freeToolSkipsApprovalEntirely():
    """免审工具：不投卡、不建票据、不等待，直接执行（与引入审批前一致）。"""
    bot = _bot()

    with _env(False) as runMock:
        outcome = await runTask(
            task=_task(bot), capabilities=[_capability()],
            callModel=_Model(_batch(_toolOperation()), _batch()),
        )

    assert outcome.status == TaskStatus.COMPLETED
    assert bot.send_message.await_count == 0
    assert approvalModule._tickets == {}
    assert runMock.await_count == 1




# ===========================================================================
# 提前批准与同批独立裁决
# ===========================================================================

async def test_preApprovedOperationsRunInOrder():
    """一批两个需审操作都提前批准：都执行，不阻塞在等待位。"""
    bot = _bot()

    with _env(True) as runMock:
        task = asyncio.create_task(runTask(
            task=_task(bot), capabilities=[_capability()],
            callModel=_Model(
                _batch(_toolOperation("1 + 1"), _toolOperation("2 + 2")),
                _batch(),
            ),
        ))
        tickets = await _waitForTickets(2)
        for ticket in tickets.values():
            resolveToolApproval(ticket.ticketID, DECISION_APPROVED)
        outcome = await task

    assert outcome.status == TaskStatus.COMPLETED
    assert [r.result.status for r in outcome.records] == [OperationStatus.DONE, OperationStatus.DONE]
    assert runMock.await_count == 2


async def test_siblingCardsDecideIndependently():
    """同批两张审批卡独立裁决：第一个批准执行、第二个取消跳过。"""
    bot = _bot()

    with _env(True) as runMock:
        task = asyncio.create_task(runTask(
            task=_task(bot), capabilities=[_capability()],
            callModel=_Model(
                _batch(_toolOperation("1 + 1"), _toolOperation("2 + 2")),
                _batch(),
            ),
        ))
        tickets = await _waitForTickets(2)
        resolveToolApproval(tickets[1].ticketID, DECISION_APPROVED)
        resolveToolApproval(tickets[2].ticketID, DECISION_CANCELLED)
        outcome = await task

    assert [r.result.status for r in outcome.records] == [OperationStatus.DONE, OperationStatus.SKIPPED]
    assert runMock.await_count == 1
    assert bot.send_message.await_count == 2  # 两个操作各投一张卡




# ===========================================================================
# 前序失败与残留票据收尾
# ===========================================================================

async def test_approvedSiblingSkippedAfterEarlierFailure():
    """前序失败：已提前获批的后续工具记 SKIPPED 不执行；残留票据由任务收尾标注。"""
    bot = _bot()

    with _env(True, toolResults=[
        OperationResult(status=OperationStatus.FAILED, modelText="工具报错"),
    ]) as runMock:
        task = asyncio.create_task(runTask(
            task=_task(bot), capabilities=[_capability()],
            callModel=_Model(
                _batch(_toolOperation("1 + 1"), _toolOperation("2 + 2")),
                _batch(),
            ),
        ))
        tickets = await _waitForTickets(2)
        for ticket in tickets.values():
            resolveToolApproval(ticket.ticketID, DECISION_APPROVED)
        outcome = await task
        # runTask 不做任务收尾（那是 runRequest 的职责），这里补上同一调用
        await discardTaskTickets("t1")

    assert [r.result.status for r in outcome.records] == [OperationStatus.FAILED, OperationStatus.SKIPPED]
    assert runMock.await_count == 1  # 只有第一个工具真的跑了
    assert "本次未执行" in bot.edit_message_text.await_args.kwargs["text"]  # 残留卡被标注
