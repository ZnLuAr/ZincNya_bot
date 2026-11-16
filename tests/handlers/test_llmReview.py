"""
tests/handlers/test_llmReview.py

handleReviewCallback / handleFeedbackRetry 的分叉重试测试：

    - retry 按钮把审核项整条交给 reviewRetry 分叉：autoMode 读当前配置、
      opsList 是点击的审核人本人、startCards / finishCards 包装状态卡投递
    - 分叉回执标注新任务短码与状态；原卡按钮保留，仍可批准或取消
    - ValueError（依据失效、反馈超长等可纠正错误）→ 原卡带 ⚠️ 恢复、不记
      ERROR；其余异常 → 带 ❌ 恢复并记 ERROR；:fb 失败时消息保留，修正后
      可直接再发
    - off 模式送审（deliverMessage 发卡）存下的审核项带原始请求，之后的
      分叉重试用的就是它

背景：重试不再在原任务上重跑，而是以被点击的待审操作为分叉点创建新任务；
新发言走自己的新审核卡，原卡只标注去向。

构造要点（与 handlers/llmReview.py 的门禁对应）：
    - hasPermission patch 到 handlers.llmReview.hasPermission 返回 True
    - bot_data 预置 llm_editidx_{msgID} → llm_review_{chatID}_{msgID} 反向索引
    - 审核条目 opsID 与发送者 id 一致（conftest mockUser.id = 123456789）
"""

from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch, MagicMock, AsyncMock

from handlers.llmReview import (
    handleFeedbackRetry,
    handleMemoryReviewCallback,
    handleReviewCallback,
)
from utils.llm.capability.message import deliverMessage
from utils.llm.memory.action import MemoryActionContext
from utils.llm.memory.types import MemoryQuery, MemoryTurn
from utils.llm.models import MessageInput, MessageOrigin, TaskRequest
from utils.llm.operation.types import OperationStatus, TaskOutcome, TaskStatus




_OPS_ID = "123456789"
_CHAT_ID = 987654321
_REVIEW_MSG_ID = 500
_TRIGGER_USER_ID = 42




# ===========================================================================
# 审核条目与 Telegram 消息的构造
# ===========================================================================

def _seedReviewEntry(
    bot_data: dict,
    *,
    reply: str = "旧回复",
    originalMsg: str = "原文",
    memoryQuery=None,
    request=None,
    forkOf=None,
    autoMode: str = "off",
):
    """预置一条回复审核条目 + 反向索引（与 makeReplyReviewItem 同构）"""
    key = f"llm_review_{_CHAT_ID}_{_REVIEW_MSG_ID}"
    bot_data[key] = {
        "reply": reply,
        "originalMsg": originalMsg,
        "chatID": _CHAT_ID,
        "opsID": _OPS_ID,
        "triggerMsgID": 100,
        "userID": 123456789,
        "includeContext": True,
        "autoMode": autoMode,
        "displayBlocks": None,
        "memoryQuery": memoryQuery,
        "request": request,
        "forkOf": forkOf,
        "createdAt": 9999999999.0,   # 远期时间戳，防 TTL 清理误删
    }
    bot_data[f"llm_editidx_{_REVIEW_MSG_ID}"] = key
    return key


def _makeRequest(*, includeContext: bool = True) -> TaskRequest:
    """审核项里保存的原始生成请求。"""
    return TaskRequest(
        messages=(MessageInput(
            origin=MessageOrigin(
                chatID=str(_CHAT_ID), userID=_TRIGGER_USER_ID, messageID=100, sender="alice",
            ),
            text="问题",
            includeContext=includeContext,
            memoryTurn=MemoryTurn(currentText="问题"),
        ),),
        includeContext=includeContext,
    )


def _forkOutcome() -> TaskOutcome:
    """分叉重试替身的返回值（任务已完成）；回执短码由 taskID 前 8 位派生。"""
    return TaskOutcome(status=TaskStatus.COMPLETED, taskID="3e9c46f2-8a17-45d2-b6e9-0c1f2a3b4c5d")


def _makeFbMessage(text: str = ":fb 收敛一点"):
    """构造 ops 的 :fb 消息（reply_to_message 指向审核卡）"""
    message = MagicMock()
    message.text = text
    message.from_user.id = _OPS_ID
    reviewMsg = MagicMock()
    reviewMsg.message_id = _REVIEW_MSG_ID
    message.reply_to_message = reviewMsg
    message.delete = AsyncMock()
    return message


def _makeRetryQuery(action: str):
    """构造 retry 按钮的 callback query（message.edit_text 供 safeEditMessage await）"""
    query = MagicMock()
    query.data = f"llm:review:{action}:{_CHAT_ID}"
    query.from_user.id = _OPS_ID
    query.message.message_id = _REVIEW_MSG_ID
    query.message.edit_text = AsyncMock()
    query.answer = AsyncMock()
    return query


def _seedMemoryReviewEntry(bot_data: dict, *, targetState="old-state"):
    key = f"llm_memreview_{_CHAT_ID}_{_REVIEW_MSG_ID}"
    bot_data[key] = {
        "action": {
            "action": "update",
            "scopeType": "user",
            "scopeID": _OPS_ID,
            "memoryID": 7,
            "content": "拟议事实",
            "targetState": targetState,
        },
        "originalMsg": "触发消息",
        "chatID": _CHAT_ID,
        "opsID": _OPS_ID,
        "userID": _OPS_ID,
        "displayBlocks": None,
        "createdAt": 9999999999.0,
    }
    bot_data[f"llm_editidx_{_REVIEW_MSG_ID}"] = key
    return key


def _makeMemoryReviewQuery(action: str):
    query = MagicMock()
    query.data = f"llm:memreview:{action}:{_CHAT_ID}"
    query.from_user.id = _OPS_ID
    query.message.message_id = _REVIEW_MSG_ID
    query.message.edit_text = AsyncMock()
    query.answer = AsyncMock()
    return query




# ===========================================================================
# 外围依赖的 patch 环境
# ===========================================================================

@contextmanager
def _mockRetry(outcome: TaskOutcome | None = None, error: Exception | None = None, autoMode: str = "off"):
    """分叉重试替身：reviewRetry 按 outcome / error 返回或抛错，权限与日志静音。"""
    retry = AsyncMock(return_value=outcome)
    if error is not None:
        retry.side_effect = error
    with (
        patch("handlers.llmReview.hasPermission", return_value=True),
        patch("handlers.llmReview.getAutoMode", return_value=autoMode),
        patch("handlers.llmReview.reviewRetry", new=retry),
        patch("handlers.llmReview.logAction", new_callable=AsyncMock) as actionLog,
        patch("handlers.llmReview.logSystemEvent", new_callable=AsyncMock) as sysLog,
    ):
        yield SimpleNamespace(retry=retry, actionLog=actionLog, sysLog=sysLog)


@contextmanager
def _quietDelivery():
    """deliverMessage 走真实的发卡与存审核项，只隔离它的日志。"""
    with (
        patch("utils.llm.capability.message.logAction", new_callable=AsyncMock),
        patch("utils.llm.capability.message.logSystemEvent", new_callable=AsyncMock),
    ):
        yield




# ===========================================================================
# retry 按钮 / :fb 的分叉重试
# ===========================================================================

class TestReviewRetryFork:

    async def test_retry_button_calls_fork_with_current_settings(self, mockContext, mockUpdate):
        """审核项整条交给 reviewRetry：模式读当前配置，审核人是点击的 ops 本人。"""
        request = _makeRequest()
        key = _seedReviewEntry(mockContext.bot_data, request=request, forkOf={
            "taskID": "parent-task", "contextID": "ctx-1", "operationIndex": 2, "modelCall": 1,
        })
        mockUpdate.callback_query = _makeRetryQuery("retry")

        with _mockRetry(outcome=_forkOutcome()) as env:
            await handleReviewCallback(mockUpdate, mockContext)

        call = env.retry.await_args
        assert call.args[0] is mockContext.bot_data[key]   # 审核项本体（含 request / forkOf）
        kwargs = call.kwargs
        assert kwargs["bot"] is mockContext.bot
        assert kwargs["botData"] is mockContext.bot_data
        assert kwargs["autoMode"] == "off"                 # 读入口的 getAutoMode()，非卡片存档
        assert kwargs["opsList"] == [_OPS_ID]              # 发起重试的审核人本人
        assert kwargs["logLabel"] == "retry"
        assert callable(kwargs["startCards"])              # 状态卡投递 / 收尾回调
        assert callable(kwargs["finishCards"])

    async def test_retry_button_marks_card_with_fork_outcome_and_keeps_buttons(self, mockContext, mockUpdate):
        """分叉回执带短码与状态；原卡按钮保留（仍可批准 / 取消），审核项不删。"""
        key = _seedReviewEntry(mockContext.bot_data, request=_makeRequest())
        query = _makeRetryQuery("retry")
        mockUpdate.callback_query = query

        with _mockRetry(outcome=_forkOutcome()):
            await handleReviewCallback(mockUpdate, mockContext)

        edits = query.message.edit_text.await_args_list
        assert len(edits) == 2                             # 中间态 + 分叉回执
        assert "正在分叉重试" in edits[0].args[0]
        shortID = _forkOutcome().taskID[:8]                # 回执短码按同一规则派生
        assert f"已分叉重试：新任务 {shortID}（已完成）" in edits[1].args[0]
        assert edits[1].kwargs.get("reply_markup") is not None
        assert key in mockContext.bot_data                 # 原审核项保留，未批准未取消


class TestFeedbackRetryFork:

    async def test_feedback_retry_passes_feedback_and_cleans_tag_message(self, mockContext):
        """:fb 的补充反馈透传给 reviewRetry；成功后 :fb 消息删除、原卡标注分叉去向。"""
        _seedReviewEntry(mockContext.bot_data, request=_makeRequest())
        message = _makeFbMessage(":fb 收敛一点")

        with _mockRetry(outcome=_forkOutcome()) as env:
            handled = await handleFeedbackRetry(message, mockContext)

        assert handled is True
        kwargs = env.retry.await_args.kwargs
        assert kwargs["feedback"] == "收敛一点"
        assert kwargs["logLabel"] == "feedback retry"
        edits = mockContext.bot.edit_message_text.await_args_list
        shortID = _forkOutcome().taskID[:8]
        assert f"已分叉重试：新任务 {shortID}（已完成）" in edits[-1].kwargs["text"]
        message.delete.assert_awaited_once()




# ===========================================================================
# 重试失败的卡片恢复
# ===========================================================================

class TestRetryRecovery:

    async def test_retry_value_error_restores_card_without_error_log(self, mockContext, mockUpdate):
        """依据失效等可纠正错误（ValueError）：原卡带 ⚠️ 恢复，不记 ERROR 日志。"""
        _seedReviewEntry(mockContext.bot_data, reply="旧回复", request=_makeRequest())
        query = _makeRetryQuery("retry")
        mockUpdate.callback_query = query

        with _mockRetry(error=ValueError("重试依据已失效（可能已过期或重启过），无法分叉")) as env:
            await handleReviewCallback(mockUpdate, mockContext)

        editCall = query.message.edit_text.await_args
        assert "旧回复" in editCall.args[0]
        assert "⚠️ 重试依据已失效" in editCall.args[0]
        assert editCall.kwargs.get("reply_markup") is not None
        env.sysLog.assert_not_awaited()

    async def test_retry_unexpected_error_restores_card_and_logs(self, mockContext, mockUpdate):
        """模型 / 存储层异常：原卡带 ❌ 恢复并记 ERROR 日志，按钮保留。"""
        key = _seedReviewEntry(mockContext.bot_data, reply="旧回复", request=_makeRequest())
        query = _makeRetryQuery("retry")
        mockUpdate.callback_query = query

        with _mockRetry(error=RuntimeError("模型请求失败")) as env:
            await handleReviewCallback(mockUpdate, mockContext)

        editCall = query.message.edit_text.await_args
        assert "旧回复" in editCall.args[0]
        assert "❌ 重试失败喵：模型请求失败" in editCall.args[0]
        assert editCall.kwargs.get("reply_markup") is not None
        assert env.sysLog.await_count == 1
        assert "审核重试失败" in env.sysLog.await_args.args[0]
        assert key in mockContext.bot_data

    async def test_feedback_value_error_keeps_tag_message(self, mockContext):
        """:fb 反馈超长等 ValueError：卡片带 ⚠️ 恢复、:fb 消息保留（改短后可直接再发）。"""
        _seedReviewEntry(mockContext.bot_data, reply="旧回复", request=_makeRequest())
        message = _makeFbMessage(":fb " + "长" * 100)

        with _mockRetry(error=ValueError("补充反馈过长，请精简后重试")):
            handled = await handleFeedbackRetry(message, mockContext)

        assert handled is True
        editKwargs = mockContext.bot.edit_message_text.await_args.kwargs
        assert "旧回复" in editKwargs["text"]
        assert "⚠️ 补充反馈过长" in editKwargs["text"]
        assert editKwargs["reply_markup"] is not None
        message.delete.assert_not_awaited()

    async def test_feedback_unexpected_error_restores_and_logs(self, mockContext):
        """:fb 遇非 ValueError 异常：卡片带 ❌ 恢复、记 ERROR，:fb 消息保留。"""
        _seedReviewEntry(mockContext.bot_data, reply="旧回复", request=_makeRequest())
        message = _makeFbMessage(":fb 收敛一点")

        with _mockRetry(error=RuntimeError("模型请求失败")) as env:
            handled = await handleFeedbackRetry(message, mockContext)

        assert handled is True
        editKwargs = mockContext.bot.edit_message_text.await_args.kwargs
        assert "❌ 生成失败喵：模型请求失败" in editKwargs["text"]
        assert editKwargs["reply_markup"] is not None
        assert env.sysLog.await_count == 1
        message.delete.assert_not_awaited()




# ===========================================================================
# off 模式送审存下的审核项（分叉重试的数据源）
# ===========================================================================

class TestInitialReviewMemoryQuery:

    async def test_send_review_message_saves_memory_query(self):
        memoryQuery = MemoryQuery(
            turns=(MemoryTurn(currentText="当前", replyText="引用"),),
        )
        bot = AsyncMock()
        bot.send_message.return_value = SimpleNamespace(message_id=321)
        botData = {}
        request = TaskRequest(messages=(MessageInput(
            origin=MessageOrigin(chatID="456", userID=42, messageID=9),
            text="当前", memoryTurn=memoryQuery.turns[0],
        ),), includeContext=True)

        with _quietDelivery():
            result = await deliverMessage(
                "回复", request=request, bot=bot, botData=botData, autoMode="off", opsList=[123],
            )

        key = "llm_review_456_321"
        assert result.status == OperationStatus.SUBMITTED
        assert bot.send_message.await_args.kwargs["chat_id"] == 123
        # 快照不再冗余拷贝 memoryQuery / autoMode：memoryQuery 经 request 原对象
        # 可取（request.memoryQuery 每次读取都是新对象，按值比较）
        assert botData[key]["request"] is request
        assert request.memoryQuery == memoryQuery
        assert botData[key]["forkOf"] is None                # 非分叉任务首发生成的审核项
        assert botData[key]["reply"] == "回复"
        assert botData["llm_editidx_321"] == key

    async def test_retry_button_reuses_entry_saved_by_review_card(self, mockContext, mockUpdate):
        """发卡时存下的审核项整条交给分叉重试：原始请求与 forkOf 都在其中。"""
        request = _makeRequest()
        mockContext.bot.send_message.return_value = SimpleNamespace(message_id=_REVIEW_MSG_ID)

        with _quietDelivery():
            await deliverMessage(
                "旧回复", request=request, bot=mockContext.bot, botData=mockContext.bot_data,
                autoMode="off", opsList=[_OPS_ID],
            )

        key = f"llm_review_{_CHAT_ID}_{_REVIEW_MSG_ID}"
        entry = mockContext.bot_data[key]
        assert entry["request"] is request
        mockUpdate.callback_query = _makeRetryQuery("retry")

        with _mockRetry(outcome=_forkOutcome()) as env:
            await handleReviewCallback(mockUpdate, mockContext)

        assert env.retry.await_args.args[0] is entry




# ===========================================================================
# 记忆审核（与本文件的重试路径无关，回归保护）
# ===========================================================================

class TestMemoryReviewConflict:

    async def test_failed_approval_refreshes_and_keeps_review(self, mockContext, mockUpdate):
        key = _seedMemoryReviewEntry(mockContext.bot_data)
        query = _makeMemoryReviewQuery("approve")
        mockUpdate.callback_query = query
        refreshedAction = {
            **mockContext.bot_data[key]["action"],
            "originalContent": "当前事实",
            "targetState": "new-state",
        }

        with (
            patch("handlers.llmReview.hasPermission", return_value=True),
            patch(
                "handlers.llmReview.executeAction",
                new_callable=AsyncMock,
                return_value=False,
            ) as mockExecute,
            patch(
                "handlers.llmReview.refreshMemoryReviewItem",
                new_callable=AsyncMock,
                return_value=True,
            ) as mockRefresh,
            patch("handlers.llmReview.logAction", new_callable=AsyncMock),
        ):
            async def _refresh(reviewData):
                reviewData["action"] = refreshedAction
                return True

            mockRefresh.side_effect = _refresh
            await handleMemoryReviewCallback(mockUpdate, mockContext)

        assert mockExecute.await_args.kwargs["actionContext"] == MemoryActionContext(
            chatID=_CHAT_ID,
            userID=_OPS_ID,
        )

        assert key in mockContext.bot_data
        assert mockContext.bot_data[key]["action"]["targetState"] == "new-state"
        assert f"llm_editidx_{_REVIEW_MSG_ID}" in mockContext.bot_data
        editCall = query.message.edit_text.await_args
        assert "再次批准" in editCall.args[0]
        assert editCall.kwargs.get("reply_markup") is not None

    async def test_successful_approval_removes_review(self, mockContext, mockUpdate):
        key = _seedMemoryReviewEntry(mockContext.bot_data, targetState="current-state")
        query = _makeMemoryReviewQuery("approve")
        mockUpdate.callback_query = query

        with (
            patch("handlers.llmReview.hasPermission", return_value=True),
            patch(
                "handlers.llmReview.executeAction",
                new_callable=AsyncMock,
                return_value=True,
            ) as mockExecute,
            patch("handlers.llmReview.logAction", new_callable=AsyncMock),
        ):
            await handleMemoryReviewCallback(mockUpdate, mockContext)

        assert mockExecute.await_args.kwargs["actionContext"] == MemoryActionContext(
            chatID=_CHAT_ID,
            userID=_OPS_ID,
        )

        assert key not in mockContext.bot_data
        assert f"llm_editidx_{_REVIEW_MSG_ID}" not in mockContext.bot_data
        assert "已批准 · 成功" in query.message.edit_text.await_args.args[0]
