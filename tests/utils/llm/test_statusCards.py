"""
tests/utils/llm/test_statusCards.py

测试任务状态卡三段流转：启动投递、运行中任务余额行改写、终态收尾，
以及进度回调工厂（没有卡片时返回 None——console 模式无运行中展示）。
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from config import LLM_TASK_MAX_MODEL_CALLS

from utils.llm.models import MessageInput, MessageOrigin, TaskRequest
from utils.llm.operation.types import (
    Operation,
    OperationRecord,
    OperationResult,
    OperationStatus,
    TaskOutcome,
    TaskStatus,
)
from utils.llm.review.cards import truncateCardText
from utils.llm.statusCards import (
    STATUS_PREVIEW_LEN,
    finalizeTaskStatusCards,
    makeProgressReporter,
    sendTaskStatusCards,
    updateTaskStatusCards,
)




def _makeContext():
    context = SimpleNamespace()
    context.bot = MagicMock()
    context.bot.edit_message_text = AsyncMock()
    return context


def _request(text="帮我看下天气") -> TaskRequest:
    return TaskRequest(messages=(
        MessageInput(origin=MessageOrigin(chatID="100", messageID=9, userID=42), text=text),
    ),)


def _sentMessage(messageID: int):
    message = MagicMock()
    message.message_id = messageID
    return message


def _outcome(**fields) -> TaskOutcome:
    base = {
        "status": TaskStatus.COMPLETED,
        "records": (OperationRecord(
            operation=Operation(index=1, name="echo", args={}),
            result=OperationResult(status=OperationStatus.DONE, modelText="x"),
        ),),
        "modelCalls": 2,
        "taskID": "abcdefgh-1234",
    }
    base.update(fields)
    return TaskOutcome(**base)


def _stopButton(markup):
    return markup.inline_keyboard[0][0]




async def test_sendTaskStatusCardsDeliversToEachOps():
    context = _makeContext()
    context.bot.send_message = AsyncMock(side_effect=[_sentMessage(11), _sentMessage(12)])

    cards = await sendTaskStatusCards(context, _request(), "abcdefgh-1234", ["111", "222"])

    assert cards == [(111, 11), (222, 12)]
    first = context.bot.send_message.await_args_list[0].kwargs
    assert first["chat_id"] == 111
    assert "🟢 LLM 任务启动" in first["text"]
    assert "<code>abcdefgh</code>" in first["text"]
    assert "Chat <code>100</code>" in first["text"]
    assert first["parse_mode"] == "HTML"
    assert _stopButton(first["reply_markup"]).callback_data == "llm:stop:abcdefgh-1234"


async def test_sendTaskStatusCardsLogsPartialFailure(monkeypatch):
    logged = AsyncMock()
    monkeypatch.setattr("utils.llm.statusCards.logAction", logged)
    context = _makeContext()
    context.bot.send_message = AsyncMock(side_effect=[OSError("gone"), _sentMessage(12)])

    cards = await sendTaskStatusCards(context, _request(), "abcdefgh-1234", ["111", "222"])

    assert cards == [(222, 12)]
    assert logged.await_count == 1


async def test_updateTaskStatusCardsWritesBalanceLine():
    context = _makeContext()

    await updateTaskStatusCards(
        context, [(111, 11), (222, 12)],
        taskID="abcdefgh-1234", chatID="100", preview="帮我看下天气",
        modelCalls=2, operationCount=3,
    )

    assert context.bot.edit_message_text.await_count == 2
    first = context.bot.edit_message_text.await_args_list[0].kwargs
    assert (first["chat_id"], first["message_id"]) == (111, 11)
    balance = f"⏳ 模型调用 2/{LLM_TASK_MAX_MODEL_CALLS} · 操作 3 个"
    assert balance in first["text"]
    assert "<blockquote>帮我看下天气</blockquote>" in first["text"]
    assert _stopButton(first["reply_markup"]).callback_data == "llm:stop:abcdefgh-1234"


async def test_updateTaskStatusCardsSkipsEmptyAndToleratesFailure():
    context = _makeContext()

    await updateTaskStatusCards(
        context, [], taskID="t", chatID="100", preview="p", modelCalls=1, operationCount=0,
    )
    assert context.bot.edit_message_text.await_count == 0

    context.bot.edit_message_text.side_effect = [OSError("gone"), None]
    await updateTaskStatusCards(
        context, [(111, 11), (222, 12)],
        taskID="t", chatID="100", preview="p", modelCalls=1, operationCount=0,
    )
    # 单张编辑失败不中断其余卡片的改写
    assert context.bot.edit_message_text.await_count == 2


async def test_finalizeTaskStatusCardsWritesEndState():
    context = _makeContext()

    await finalizeTaskStatusCards(context, [(111, 11)], _outcome(), preview="帮我看下天气")

    first = context.bot.edit_message_text.await_args_list[0].kwargs
    assert "✅ LLM 任务已完成" in first["text"]
    assert "模型调用 2 次 · 操作 1 个" in first["text"]
    assert first["reply_markup"] is None
    # 卡可能已被删除：改写失败静默，终态汇总在任务日志里也有记录
    context.bot.edit_message_text.reset_mock()
    context.bot.edit_message_text.side_effect = OSError("gone")
    await finalizeTaskStatusCards(context, [(111, 11)], _outcome(), preview="p")
    await finalizeTaskStatusCards(context, [], _outcome(), preview="p")
    assert context.bot.edit_message_text.await_count == 1




def test_makeProgressReporterReturnsNoneWithoutCards():
    assert makeProgressReporter(_makeContext(), [], _request(), "t") is None


async def test_makeProgressReporterUpdatesCards():
    context = _makeContext()
    request = _request()

    reporter = makeProgressReporter(context, [(111, 11)], request, "abcdefgh-1234")
    await reporter(3, 5)

    first = context.bot.edit_message_text.await_args_list[0].kwargs
    balance = f"⏳ 模型调用 3/{LLM_TASK_MAX_MODEL_CALLS} · 操作 5 个"
    assert balance in first["text"]
    # 工厂内部用 displayOriginalMsg（含发送者前缀）截断出预览
    preview = truncateCardText(request.displayOriginalMsg, STATUS_PREVIEW_LEN)
    assert f"<blockquote>{preview}</blockquote>" in first["text"]
    assert "Chat <code>100</code>" in first["text"]
    assert _stopButton(first["reply_markup"]).callback_data == "llm:stop:abcdefgh-1234"
