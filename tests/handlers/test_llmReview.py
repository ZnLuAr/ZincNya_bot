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

import pytest
from telegram.error import BadRequest

import utils.llm.review.approval as approvalModule
from handlers.llmReview import (
    handleEditReply,
    handleFeedbackRetry,
    handleMemoryReviewCallback,
    handleReviewCallback,
    handleToolReviewCallback,
)
from utils.llm.capability.message import deliverMessage
from utils.llm.memory.action import MemoryActionContext, MemoryActionResult
from utils.llm.memory.types import MemoryQuery, MemoryTurn
from utils.llm.models import MessageInput, MessageOrigin, TaskRequest
from utils.llm.operation.types import OperationStatus, TaskOutcome, TaskStatus
from utils.llm.review.approval import (
    DECISION_APPROVED,
    DECISION_CANCELLED,
    finalizeToolReview,
    resolveToolApproval,
    takeTaskTicket,
)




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


def _seedMemoryReviewEntry(
    bot_data: dict, *, targetState="old-state", action="update",
    forkOf=None, sourceTaskID="", sourceOperationIndex=0,
):
    key = f"llm_memreview_{_CHAT_ID}_{_REVIEW_MSG_ID}"
    bot_data[key] = {
        "action": {
            "action": action,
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
        "forkOf": forkOf,
        "sourceTaskID": sourceTaskID,
        "sourceOperationIndex": sourceOperationIndex,
        "createdAt": 9999999999.0,
    }
    bot_data[f"llm_editidx_{_REVIEW_MSG_ID}"] = key
    return key


# 记忆审核项里保存的任务定位（ForkRef.toDict 的形状）
_MEMORY_FORK = {
    "taskID": "3e9c46f2-8a17-45d2-b6e9-0c1f2a3b4c5d",
    "contextID": "c1",
    "operationIndex": 2,
    "modelCall": 3,
}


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

def _effectiveFields(actionName: str = "update", content: str = "拟议事实") -> dict:
    """applyApprovedAction 替身带出的生效记录（MemoryActionResult.fields）。"""
    return {
        "action": actionName, "scopeType": "user", "scopeID": _OPS_ID, "memoryID": 7,
        "content": content, "tags": ["标签"], "priority": 1, "mode": "contextual", "retrievalHint": "",
    }


# 批准入口的执行替身所在：handler 经 approveMemoryReview 调用它，patch 在 actions 这一层
_APPLY_TARGET = "utils.llm.review.actions.applyApprovedAction"


class TestMemoryReviewConflict:

    async def test_failed_approval_refreshes_and_keeps_review(self, mockContext, mockUpdate):
        """targetChanged：目标刷成当前状态，审核项留着让人核对后再批准。"""
        key = _seedMemoryReviewEntry(mockContext.bot_data, forkOf=_MEMORY_FORK)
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
                _APPLY_TARGET,
                new_callable=AsyncMock,
                return_value=MemoryActionResult(success=False, reason="targetChanged"),
            ) as mockExecute,
            patch(
                "utils.llm.review.actions.buildMemoryActionReviewPayload",
                new_callable=AsyncMock,
                return_value=refreshedAction,
            ),
            patch("handlers.llmReview.logAction", new_callable=AsyncMock) as mockLog,
        ):
            await handleMemoryReviewCallback(mockUpdate, mockContext)

        assert mockExecute.await_args.kwargs == {
            "expectedState": "old-state",
            "actionContext": MemoryActionContext(chatID=_CHAT_ID, userID=_OPS_ID),
        }

        assert key in mockContext.bot_data
        assert mockContext.bot_data[key]["action"]["targetState"] == "new-state"
        assert f"llm_editidx_{_REVIEW_MSG_ID}" in mockContext.bot_data
        editCall = query.message.edit_text.await_args
        assert "再次批准" in editCall.args[0]
        # 冲突刷新后的卡片仍带任务行
        assert f"任务 {_MEMORY_FORK['taskID']}" in editCall.args[0]
        assert editCall.kwargs.get("reply_markup") is not None
        assert any("reason=targetChanged" in str(call.args) for call in mockLog.await_args_list)

    async def test_unrecoverable_failure_discards_review(self, mockContext, mockUpdate):
        """validation：目标不可用也没法重新确认——摘掉审核项、去掉批准按钮，免得再点再失败。"""
        key = _seedMemoryReviewEntry(mockContext.bot_data)
        query = _makeMemoryReviewQuery("approve")
        mockUpdate.callback_query = query

        with (
            patch("handlers.llmReview.hasPermission", return_value=True),
            patch(
                _APPLY_TARGET,
                new_callable=AsyncMock,
                return_value=MemoryActionResult(success=False, reason="validation"),
            ),
            patch("handlers.llmReview.logAction", new_callable=AsyncMock) as mockLog,
        ):
            await handleMemoryReviewCallback(mockUpdate, mockContext)

        assert key not in mockContext.bot_data
        assert f"llm_editidx_{_REVIEW_MSG_ID}" not in mockContext.bot_data
        editCall = query.message.edit_text.await_args
        assert "已作废" in editCall.args[0]
        assert editCall.kwargs.get("reply_markup") is None
        assert any("reason=validation" in str(call.args) for call in mockLog.await_args_list)

    async def test_successful_approval_removes_review(self, mockContext, mockUpdate):
        key = _seedMemoryReviewEntry(mockContext.bot_data, targetState="current-state")
        query = _makeMemoryReviewQuery("approve")
        mockUpdate.callback_query = query

        with (
            patch("handlers.llmReview.hasPermission", return_value=True),
            patch(
                _APPLY_TARGET,
                new_callable=AsyncMock,
                return_value=MemoryActionResult(success=True, fields=_effectiveFields()),
            ) as mockExecute,
            patch("handlers.llmReview.logAction", new_callable=AsyncMock),
        ):
            await handleMemoryReviewCallback(mockUpdate, mockContext)

        assert mockExecute.await_args.kwargs == {
            "expectedState": "current-state",
            "actionContext": MemoryActionContext(chatID=_CHAT_ID, userID=_OPS_ID),
        }

        assert key not in mockContext.bot_data
        assert f"llm_editidx_{_REVIEW_MSG_ID}" not in mockContext.bot_data
        editCall = query.message.edit_text.await_args
        text = editCall.args[0]
        assert text.startswith("[记忆操作已批准 · 已生效]")
        assert "<b>操作</b>：UPDATE" in text
        assert "<b>记忆 ID</b>：#7" in text
        assert "<b>生效内容</b>：拟议事实" in text
        assert "<b>标签</b>：标签" in text
        assert "<b>触发消息</b>" in text
        assert editCall.kwargs.get("reply_markup") is None


class TestMemoryReviewResultCard:
    """批准成功后的结果卡：生效状态与任务 UUID 都来自执行结果与审核项。"""

    async def _approve(self, mockContext, mockUpdate, result: MemoryActionResult):
        query = _makeMemoryReviewQuery("approve")
        mockUpdate.callback_query = query

        with (
            patch("handlers.llmReview.hasPermission", return_value=True),
            patch(_APPLY_TARGET, new_callable=AsyncMock, return_value=result),
            patch("handlers.llmReview.logAction", new_callable=AsyncMock),
        ):
            await handleMemoryReviewCallback(mockUpdate, mockContext)

        return query.message.edit_text.await_args.args[0]

    async def test_result_card_keeps_task_locating(self, mockContext, mockUpdate):
        """属于生成任务的记忆审核项：结果卡带完整任务 UUID、操作序号与分叉来源。"""
        key = _seedMemoryReviewEntry(
            mockContext.bot_data, targetState="s",
            forkOf=_MEMORY_FORK, sourceTaskID="t0", sourceOperationIndex=4,
        )

        text = await self._approve(mockContext, mockUpdate, MemoryActionResult(True, _effectiveFields()))

        assert key not in mockContext.bot_data
        assert f"任务 {_MEMORY_FORK['taskID']}\n模型调用 3/" in text
        assert "操作 #2" in text
        assert "分叉自 任务 t0 · 操作 #4" in text

    async def test_delete_result_card_shows_deleted_record(self, mockContext, mockUpdate):
        """delete 的结果卡展示删除前的内容：记录已经不在了。"""
        _seedMemoryReviewEntry(mockContext.bot_data, targetState="s", action="delete")

        text = await self._approve(
            mockContext, mockUpdate,
            MemoryActionResult(True, _effectiveFields("delete", "删除前的事实")),
        )

        assert text.startswith("[记忆操作已批准 · 已删除]")
        assert "<b>已删除内容</b>：删除前的事实" in text

    async def test_result_card_falls_back_when_record_unreadable(self, mockContext, mockUpdate):
        """写入成功但读不回记录：仍是成功、条目删除，卡片退回提交内容并注明。"""
        key = _seedMemoryReviewEntry(mockContext.bot_data, targetState="s")

        text = await self._approve(mockContext, mockUpdate, MemoryActionResult(success=True))

        assert key not in mockContext.bot_data
        assert text.startswith("[记忆操作已批准 · 已生效]")
        assert "<b>生效内容</b>：拟议事实" in text
        assert "（生效后的状态读取失败，以上为提交内容）" in text

    async def test_legacy_entry_without_locating_still_approves(self, mockContext, mockUpdate):
        """升级前发出的审核项没有定位键：照常批准，结果卡只是没有任务行。"""
        key = _seedMemoryReviewEntry(mockContext.bot_data, targetState="s")
        for locatingKey in ("forkOf", "sourceTaskID", "sourceOperationIndex"):
            mockContext.bot_data[key].pop(locatingKey)

        text = await self._approve(mockContext, mockUpdate, MemoryActionResult(True, _effectiveFields()))

        assert key not in mockContext.bot_data
        assert "<b>生效内容</b>：拟议事实" in text
        assert "任务 " not in text

    async def test_add_success_log_carries_created_id(self, mockContext, mockUpdate):
        """add 的记录 ID 只在执行结果里：批准成功的日志记实际写入的 ID。"""
        key = _seedMemoryReviewEntry(mockContext.bot_data, targetState="s", action="add")
        mockContext.bot_data[key]["action"].pop("memoryID")
        query = _makeMemoryReviewQuery("approve")
        mockUpdate.callback_query = query

        with (
            patch("handlers.llmReview.hasPermission", return_value=True),
            patch(
                _APPLY_TARGET,
                new_callable=AsyncMock,
                return_value=MemoryActionResult(
                    True, dict(_effectiveFields("add", "新事实"), memoryID=123),
                ),
            ),
            patch("utils.llm.review.actions.logAction", new_callable=AsyncMock) as mockLog,
        ):
            await handleMemoryReviewCallback(mockUpdate, mockContext)

        successLog = next(call for call in mockLog.await_args_list if "记忆操作 add 成功" in str(call.args))
        assert "id=#123" in successLog.args[2]

    async def test_result_card_edit_failure_leaves_no_approvable_entry(self, mockContext, mockUpdate):
        """写入生效后改写卡片失败：审核项已经摘掉，再点批准不会重复写入。"""
        key = _seedMemoryReviewEntry(mockContext.bot_data, targetState="s", action="add")
        query = _makeMemoryReviewQuery("approve")
        query.message.edit_text = AsyncMock(side_effect=BadRequest("Bad Request: can't parse entities"))
        mockUpdate.callback_query = query

        with (
            patch("handlers.llmReview.hasPermission", return_value=True),
            patch(
                _APPLY_TARGET,
                new_callable=AsyncMock,
                return_value=MemoryActionResult(True, _effectiveFields("add", "新事实")),
            ),
            patch("utils.llm.review.actions.logAction", new_callable=AsyncMock) as mockLog,
        ):
            await handleMemoryReviewCallback(mockUpdate, mockContext)

        assert key not in mockContext.bot_data
        assert f"llm_editidx_{_REVIEW_MSG_ID}" not in mockContext.bot_data
        assert any("记忆操作 add 成功" in str(call.args) for call in mockLog.await_args_list)


class TestMemoryReviewEdit:
    """:edit 改写记忆内容后重渲染待审卡，任务行不丢。"""

    async def test_edit_rerender_keeps_task_line(self, mockContext):
        key = _seedMemoryReviewEntry(mockContext.bot_data, forkOf=_MEMORY_FORK)
        message = MagicMock()
        message.text = ":edit 改写后的事实"
        message.from_user.id = _OPS_ID
        reviewMsg = MagicMock()
        reviewMsg.message_id = _REVIEW_MSG_ID
        message.reply_to_message = reviewMsg
        message.delete = AsyncMock()

        with patch("handlers.llmReview.hasPermission", return_value=True):
            assert await handleEditReply(message, mockContext) is True

        editCall = mockContext.bot.edit_message_text.await_args
        assert mockContext.bot_data[key]["action"]["content"] == "改写后的事实"
        assert "[记忆操作待审核" in editCall.kwargs["text"]
        assert f"任务 {_MEMORY_FORK['taskID']}" in editCall.kwargs["text"]




# ===========================================================================
# 工具审批按钮回调（票据在 approval.py 模块级状态里，不经 bot_data）
# ===========================================================================

def _seedTicket(*, anchorIndex: int = 3, taskID: str = "task-1"):
    """预置一张已投递的审批票据 + 审批项（卡片在 ops 私聊 _REVIEW_MSG_ID）。"""
    import asyncio

    loop = asyncio.get_running_loop()
    ticket = approvalModule.ToolApprovalTicket(
        ticketID="tick-1", taskID=taskID, chatID=str(_CHAT_ID),
        operationIndex=4, toolName="web.read", parameters={"url": "https://example.com"},
        anchorIndex=anchorIndex, bot=None, future=loop.create_future(),
        modelCall=1,
    )
    approvalModule._tickets[ticket.ticketID] = ticket
    approvalModule._taskTickets.setdefault(taskID, {})[4] = ticket
    approvalModule._reviews[ticket.ticketID] = {
        "taskID": taskID, "chatID": str(_CHAT_ID),
        "cards": [(_OPS_ID, _REVIEW_MSG_ID)], "createdAt": 9999999999.0,
    }
    approvalModule._cardIndex[f"{_OPS_ID}_{_REVIEW_MSG_ID}"] = ticket.ticketID
    return ticket


def _makeToolQuery(action: str):
    query = MagicMock()
    query.data = f"llm:toolreview:{action}:{_CHAT_ID}"
    query.from_user.id = _OPS_ID
    query.message.chat_id = int(_OPS_ID)
    query.message.message_id = _REVIEW_MSG_ID
    query.message.edit_text = AsyncMock()
    query.answer = AsyncMock()
    return query


@pytest.fixture(autouse=True)
def cleanApprovalState():
    """审批票据模块级状态每个用例起点干净（不受同文件其他用例影响）。"""
    for table in (approvalModule._tickets, approvalModule._taskTickets, approvalModule._reviews, approvalModule._cardIndex):
        table.clear()
    yield
    for table in (approvalModule._tickets, approvalModule._taskTickets, approvalModule._reviews, approvalModule._cardIndex):
        table.clear()


class TestToolReviewCallback:

    async def test_approve_edits_card_and_finalizes(self, mockContext, mockUpdate):
        """批准：票据落定、卡片改已批准、审批项删除而暂存保留（handle 仍要取）。"""
        ticket = _seedTicket()
        query = _makeToolQuery("approve")
        mockUpdate.callback_query = query

        with (
            patch("handlers.llmReview.hasPermission", return_value=True),
            patch("handlers.llmReview.logAction", new_callable=AsyncMock),
        ):
            await handleToolReviewCallback(mockUpdate, mockContext)

        assert ticket.future.result() == DECISION_APPROVED
        assert ticket.ticketID not in approvalModule._reviews
        assert takeTaskTicket(ticket.taskID, 4) is ticket  # 取走即消费，暂存未被 finalize 误删
        assert "已批准" in query.message.edit_text.await_args.args[0]

    async def test_cancel_edits_card_and_finalizes(self, mockContext, mockUpdate):
        ticket = _seedTicket()
        query = _makeToolQuery("cancel")
        mockUpdate.callback_query = query

        with (
            patch("handlers.llmReview.hasPermission", return_value=True),
            patch("handlers.llmReview.logAction", new_callable=AsyncMock),
        ):
            await handleToolReviewCallback(mockUpdate, mockContext)

        assert ticket.future.result() == DECISION_CANCELLED
        assert ticket.ticketID not in approvalModule._reviews
        assert takeTaskTicket(ticket.taskID, 4) is ticket
        assert "已取消" in query.message.edit_text.await_args.args[0]

    async def test_finalized_card_reports_expired(self, mockContext, mockUpdate):
        """另一位 ops 已裁决完毕（条目已收尾）：迟到点击提示失效。"""
        ticket = _seedTicket()
        resolveToolApproval(ticket.ticketID, DECISION_APPROVED)
        finalizeToolReview(ticket.ticketID)
        query = _makeToolQuery("approve")
        mockUpdate.callback_query = query

        with patch("handlers.llmReview.hasPermission", return_value=True):
            await handleToolReviewCallback(mockUpdate, mockContext)

        assert "失效" in query.message.edit_text.await_args.args[0]

    async def test_concurrent_verdict_first_wins(self, mockContext, mockUpdate):
        """两位 ops 并发点击（都过了反查）：先落定的裁决生效，后者静默返回。"""
        ticket = _seedTicket()
        resolveToolApproval(ticket.ticketID, DECISION_APPROVED)  # 先到者
        query = _makeToolQuery("cancel")
        mockUpdate.callback_query = query

        with (
            patch("handlers.llmReview.hasPermission", return_value=True),
            patch("handlers.llmReview.logAction", new_callable=AsyncMock),
        ):
            await handleToolReviewCallback(mockUpdate, mockContext)

        assert ticket.future.result() == DECISION_APPROVED
        query.message.edit_text.assert_not_awaited()  # 卡片由先到者处理

    async def test_unauthorized_click_is_silent(self, mockContext, mockUpdate):
        ticket = _seedTicket()
        query = _makeToolQuery("approve")
        mockUpdate.callback_query = query

        with patch("handlers.llmReview.hasPermission", return_value=False):
            await handleToolReviewCallback(mockUpdate, mockContext)

        assert not ticket.future.done()
        query.answer.assert_not_awaited()
        query.message.edit_text.assert_not_awaited()

    async def test_retry_forks_from_anchor_record(self, mockContext, mockUpdate):
        """重试：原票据按取消收尾后，以锚记录为分叉点构造同构 item 交给 reviewRetry。"""
        ticket = _seedTicket(anchorIndex=3)
        query = _makeToolQuery("retry")
        mockUpdate.callback_query = query

        anchor = SimpleNamespace(operation=SimpleNamespace(index=3, modelCall=1), taskID="task-1")
        basis = SimpleNamespace(request=_makeRequest(), contextID="ctx-1", records=[anchor])
        with (
            patch("handlers.llmReview.takeTaskBasis", return_value=basis),
            _mockRetry(outcome=_forkOutcome()) as env,
        ):
            await handleToolReviewCallback(mockUpdate, mockContext)

        item = env.retry.await_args.args[0]
        assert item["request"] is basis.request
        assert item["forkOf"] == {
            "taskID": "task-1", "contextID": "ctx-1",
            "operationIndex": 3, "modelCall": 1,
        }
        assert env.retry.await_args.kwargs["logLabel"] == "tool retry"
        assert ticket.future.result() == DECISION_CANCELLED  # 重试 = 弃原操作
        assert ticket.ticketID not in approvalModule._reviews
        edits = query.message.edit_text.await_args_list
        assert "正在分叉重试" in edits[0].args[0]
        assert "已分叉重试" in edits[1].args[0]

    async def test_retry_forks_from_inherited_anchor_owner(self, mockContext, mockUpdate):
        """锚行继承自父任务时（分叉任务第一批操作），分叉点跟着锚行真实归属走：
        上下文存储按行归属查档，用当前任务 ID 会在预检处必败。"""
        ticket = _seedTicket(anchorIndex=3)
        query = _makeToolQuery("retry")
        mockUpdate.callback_query = query

        anchor = SimpleNamespace(operation=SimpleNamespace(index=3, modelCall=1), taskID="parent-task")
        basis = SimpleNamespace(request=_makeRequest(), contextID="ctx-1", records=[anchor])
        with (
            patch("handlers.llmReview.takeTaskBasis", return_value=basis),
            _mockRetry(outcome=_forkOutcome()) as env,
        ):
            await handleToolReviewCallback(mockUpdate, mockContext)

        assert env.retry.await_args.args[0]["forkOf"]["taskID"] == "parent-task"

    async def test_retry_without_anchor_reports_no_progress(self, mockContext, mockUpdate):
        """锚点为 0（投卡时还没有已完成的操作）：无法分叉，卡片提示原因。"""
        ticket = _seedTicket(anchorIndex=0)
        query = _makeToolQuery("retry")
        mockUpdate.callback_query = query

        basis = SimpleNamespace(request=_makeRequest(), contextID="ctx-1", records=[])
        with (
            patch("handlers.llmReview.hasPermission", return_value=True),
            patch("handlers.llmReview.takeTaskBasis", return_value=basis),
            patch("handlers.llmReview.reviewRetry", new=AsyncMock()) as retry,
        ):
            await handleToolReviewCallback(mockUpdate, mockContext)

        retry.assert_not_awaited()
        assert not ticket.future.done()
        assert "没有已完成的进度" in query.message.edit_text.await_args.args[0]

    async def test_retry_failure_restores_card(self, mockContext, mockUpdate):
        """reviewRetry 抛 ValueError：原卡带 ⚠️ 恢复（按钮可用），不记 ERROR。"""
        ticket = _seedTicket(anchorIndex=3)
        query = _makeToolQuery("retry")
        mockUpdate.callback_query = query

        anchor = SimpleNamespace(operation=SimpleNamespace(index=3, modelCall=1), taskID="task-1")
        basis = SimpleNamespace(request=_makeRequest(), contextID="ctx-1", records=[anchor])
        with (
            patch("handlers.llmReview.takeTaskBasis", return_value=basis),
            _mockRetry(error=ValueError("状态卡投递失败，重试未开始")),
        ):
            await handleToolReviewCallback(mockUpdate, mockContext)

        edit = query.message.edit_text.await_args
        assert "⚠️" in edit.args[0]
        assert edit.kwargs.get("reply_markup") is not None
        assert ticket.ticketID not in approvalModule._reviews  # 重试已按取消收尾票据
