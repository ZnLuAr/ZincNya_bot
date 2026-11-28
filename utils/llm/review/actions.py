"""
utils/llm/review/actions.py

审核动作：批准（发送回复或执行记忆操作）、重试、补充反馈重试、取消、编辑。
回复审核终结时收尾触发消息的 reaction（送审标记让位，见 settleTriggerReaction）。

三个入口（Telegram 按钮 / console / chatScreen）各管自己的交互。记忆项的批准
只有 approveMemoryReview 一处（它交回 MemoryApproval，调用方按 needReconfirm
决定把审核项放回待审还是作废）。回复项在队列入口（console / chatScreen）直接
走 reviewSend / reviewCancel；Telegram 条目存的是 triggerMsgID 而不是队列条目的
messageID，且发送成功后要先改卡、摘掉审核项再做回执与收尾，所以 Telegram
入口自己调 sendLLMReply，回执与收尾仍用这里的 sentReceipt / cancelledReceipt /
writeReviewReceipt / settleTriggerReaction。Telegram 按钮的重试也走这里。

重试是分叉：以被点击的待审操作为分叉点创建新任务（runRequest 的 fork 模式），
新任务的发言与记忆操作走真实能力再次送审，原审核项保持可批准 / 取消。因此
本文件依赖任务入口；items / cards / console 不依赖它，发言、记忆能力送审时
用的是这三个文件。
"""

import json
import time
import uuid
from dataclasses import dataclass
from typing import Awaitable, Callable

from telegram import ReactionTypeEmoji

from config import LLM_REVIEW_FEEDBACK_MAX_LENGTH

from utils.core.logger import logAction, logSystemEvent, LogLevel, LogChildType
from utils.llm.capability import makeDeliveryCapabilities
from utils.llm.capability.reaction import REACTION_CAPABILITY_NAME, toAllowedEmoji
from utils.llm.review.basis import takeTaskBasis
from utils.llm.review.items import getForkRef
from utils.llm.context.lifecycle import getContextStore
from utils.llm.memory.action import (
    MemoryAction,
    MemoryActionContext,
    applyApprovedAction,
    buildMemoryActionReviewPayload,
)
from utils.llm.operation import OperationStatus, TaskOutcome
from utils.llm.promptSafety import neutralizePromptDelimiters
from utils.llm.task import ForkStart, runRequest
from utils.telegramHelpers import sendLLMReply


_LOG_FEEDBACK_LEN = 100  # 日志中反馈补充文本的预览长度
_LOG_EDIT_LEN = 200  # 日志中编辑后文本的预览长度
_RETRY_NOTE_ARGS_LEN = 300  # 重试说明中原操作参数的截断长度

# 分叉任务模型输入尾部的重试意图块：告知分叉来源、被重做的操作与 ops 反馈
_RETRY_NOTE_TEMPLATE = (
    "[管理员重试指示]\n"
    "上一个任务的操作 #{index} 需要重做，本次任务在该操作处分叉重新生成。\n"
    "原操作参数：{args}\n"
    "{feedback}"
)




async def reviewRetry(
    item: dict,
    *,
    bot,
    botData: dict,
    autoMode: str,
    opsList: list,
    feedback: str = "",
    startCards: Callable[[str], Awaitable[list]] | None = None,
    finishCards: Callable[[list, TaskOutcome], Awaitable[None]] | None = None,
    progressCallback: Callable[[int, int], Awaitable[None]] | None = None,
    logLabel: str = "retry",
) -> TaskOutcome:
    """
    分叉重试一个回复审核项：以目标操作为分叉点创建新任务并同步运行到底。

    参数:
        item: 审核项（须含 forkOf 定位与 request 原始请求）
        bot / botData: Telegram Bot 与存放 Telegram 审核项的 bot_data
        autoMode: 新任务的送出模式，调用方读当前配置传入
        opsList: 新任务送审的对象（通常为发起重试的审核人）
        feedback: ops 的补充反馈，拼入重试意图块；沿用长度上限校验
        startCards: 任务开始前投递状态卡的回调（参数 taskID，返回投递结果列表）；
                    传入但全部投递失败时中止重试
        finishCards: 任务结束后收尾状态卡的回调（参数为投递结果与 outcome）
        progressCallback: 透传给操作循环的进度回调（每次模型调用后触发），
                    运行中改写状态卡的任务余额行
        logLabel: 重试日志的标签

    返回新任务的 TaskOutcome。forkOf 缺失或损坏、任务登记不可用（过期 / 淘汰）或
    目标记录已被压缩清理时抛 ValueError，由调用方按用户可纠正错误回执。
    """
    if item.get("kind", "reply") == "memory":
        raise ValueError("记忆审核项暂不支持重试")

    feedback = feedback.strip()
    if len(feedback) > LLM_REVIEW_FEEDBACK_MAX_LENGTH:
        raise ValueError(
            f"反馈过长喵（{len(feedback)}/{LLM_REVIEW_FEEDBACK_MAX_LENGTH} 字），请精简后重试"
        )

    forkRef = getForkRef(item)
    if forkRef is None:
        raise ValueError("审核项缺少生成任务定位，无法分叉重试")

    basis = takeTaskBasis(forkRef.taskID)
    if basis is None:
        raise ValueError("重试依据已失效（可能已过期或重启过），无法分叉")

    store = getContextStore()
    await store.initialize()
    # 预检只为在投递状态卡前给出明确回执；正确性由 forkContext 在复制事务内
    # 按同一身份解析保证，预检与复制之间被压缩清理的极小窗口以任务失败收场
    if not await store.hasOperation(
        forkRef.contextID, forkRef.taskID, forkRef.operationIndex,
    ):
        raise ValueError("目标操作记录已不存在（可能已被压缩清理），无法分叉")

    # 登记的记录按执行顺序排列：目标操作之前的记录（含同批前序操作）就是
    # 重试任务要当作已有进度继承的范围
    targetKey = (forkRef.modelCall, forkRef.operationIndex)
    targetPos = next(
        (i for i, record in enumerate(basis.records)
         if (record.operation.modelCall, record.operation.index) == targetKey),
        None,
    )
    if targetPos is None:
        raise ValueError("重试依据已失效（可能已过期或重启过），无法分叉")
    target = basis.records[targetPos]
    inheritedRecords = tuple(basis.records[:targetPos])

    argsPreview = json.dumps(target.operation.args, ensure_ascii=False)
    if len(argsPreview) > _RETRY_NOTE_ARGS_LEN:
        argsPreview = argsPreview[:_RETRY_NOTE_ARGS_LEN] + "……（已截断）"
    # 参数与反馈出自不可信文本（模型输出 / 用户输入），截断后中和，防止伪
    # 造分隔标签破坏输入结构；模板自身的结构标记不参与中和
    argsPreview = neutralizePromptDelimiters(argsPreview)
    feedbackPart = (
        f"管理员补充反馈：{neutralizePromptDelimiters(feedback)}\n" if feedback else ""
    )
    retryNote = _RETRY_NOTE_TEMPLATE.format(
        index=forkRef.operationIndex, args=argsPreview, feedback=feedbackPart,
    )

    taskID = str(uuid.uuid4())
    statusCards = []
    if startCards is not None:
        statusCards = await startCards(taskID)
        if not statusCards:
            raise ValueError("状态卡投递失败，重试未开始")

    request = item["request"]
    outcome = await runRequest(
        request,
        # 重试产生的记忆操作始终送审（respectAutoApprove=False）：ops 要看
        # 过新回复才能定夺
        capabilities=makeDeliveryCapabilities(
            request, bot=bot, botData=botData, autoMode=autoMode, opsList=opsList,
            respectAutoApprove=False,
        ),
        # 分叉任务同样可能调用需审批工具，Bot 实例要能到达票据投卡
        bot=bot,
        taskID=taskID,
        fork=ForkStart(
            parentContextID=forkRef.contextID,
            modelInput=basis.modelInput,
            inheritedRecords=inheritedRecords,
            retryNote=retryNote,
            sourceTaskID=forkRef.taskID,
            sourceOperationIndex=forkRef.operationIndex,
        ),
        progressCallback=progressCallback,
    )

    if finishCards is not None:
        await finishCards(statusCards, outcome)

    title = "LLM 审核：补充反馈重试" if feedback else "LLM 审核：重新生成"
    detail = f"[{logLabel}] 分叉自 任务 {forkRef.taskID} #{forkRef.operationIndex} → {outcome.taskID}"
    if feedback:
        detail += f"，补充：{feedback[:_LOG_FEEDBACK_LEN]}"
    await logAction("System", title, detail, LogLevel.INFO, LogChildType.WITH_ONE_CHILD)
    return outcome


@dataclass(frozen=True)
class MemoryApproval:
    """记忆操作批准的结果；三个入口（Telegram / console / chatScreen）据此决定下一步。"""

    # 是否已生效
    success: bool
    # 生效（删除则是删除前）的记录状态；success 为 True 且读回失败时为 None
    fields: dict | None = None
    # 失败原因码，取值同 MemoryActionResult.reason；成功时为 None
    reason: str | None = None
    # 失败后是否已把传入的审核项刷成当前目标状态——为 True 时调用方应把同一个
    # item 放回待审，让人核对后再批准；为 False 时目标已不可用，直接作废
    needReconfirm: bool = False

    def describeFailure(self) -> str:
        """失败原因的人读提示（含处置：重新确认还是已作废）；成功时没有意义，不要调用。"""
        if self.needReconfirm:
            return "目标状态已变化，需要核对当前内容后再次批准"
        return "操作不能成功执行（目标可能已删除或不再允许修改），已作废"


# 这些原因下目标根本没法重新确认，不去刷新
_NO_REFRESH_REASONS = frozenset({"validation"})


async def approveMemoryReview(item: dict) -> MemoryApproval:
    """批准记忆审核项并执行；失败时尝试把 item 刷成当前目标状态，供再次确认。

    scope 授权只用审核项保存的 chat/user（生成请求带来的可信身份），不用
    action 里模型给的 scope ID。执行后的生效状态随结果带出，供结果卡展示。

    刷新是原地改 item["action"]：needReconfirm 为 True 时调用方拿同一个 item
    重渲染待审卡就能看到当前目标；审核项本身留在原来的存储位置不动。
    """
    actionData = item["action"]
    action = MemoryAction.fromDict(actionData)
    # 审核卡保存的 chat/user 来自生成请求，是批准时仍可信的授权上下文；
    # 不能改用 actionData 中由模型生成、或卡片展示层重新拼出的 scope ID。
    actionContext = MemoryActionContext(
        chatID=item.get("chatID"),
        userID=item.get("userID"),
    )
    result = await applyApprovedAction(
        action,
        expectedState=actionData.get("targetState") or "",
        actionContext=actionContext,
    )
    if result.success:
        await _logMemoryApproval(action, result.fields, success=True)
        return MemoryApproval(success=True, fields=result.fields)

    needReconfirm = (
        result.reason not in _NO_REFRESH_REASONS
        and await refreshMemoryReviewItem(item)
    )
    await _logMemoryApproval(action, None, success=False)
    return MemoryApproval(success=False, reason=result.reason, needReconfirm=needReconfirm)


async def _logMemoryApproval(action: MemoryAction, fields: dict | None, *, success: bool) -> None:
    status = "成功" if success else "失败"
    detail = f"scope={action.scopeType}:{action.scopeID}"
    # add 的记录 ID 只在执行结果里
    memoryID = fields["memoryID"] if fields else action.memoryID
    if memoryID is not None:
        detail += f", id=#{memoryID}"
    await logAction(
        "System", f"LLM 审核：记忆操作 {action.action} {status}",
        detail,
        LogLevel.INFO, LogChildType.WITH_ONE_CHILD,
    )


async def refreshMemoryReviewItem(item: dict) -> bool:
    """以当前数据库目标刷新 action 与 ``targetState``；不可用时返回 False。"""
    actionData = item.get("action")
    if not isinstance(actionData, dict):
        return False

    try:
        action = MemoryAction.fromDict(actionData)
    except (KeyError, TypeError, ValueError):
        return False
    if action.memoryID is None:
        return False

    refreshedAction = await buildMemoryActionReviewPayload(action)
    if not refreshedAction.get("targetState"):
        return False
    item["action"] = refreshedAction
    return True


def _updateReviewItemText(item: dict, editedText: str) -> dict:
    """返回编辑后的审核项；memory 正文变化时同步清空旧 hint。"""
    kind = item.get("kind", "reply")
    if kind == "memory":
        return {
            **item,
            "action": {
                **item["action"],
                "content": editedText,
                "retrievalHint": "",
            },
        }
    return {**item, "reply": editedText}


async def settleTriggerReaction(item: dict, bot) -> None:
    """
    回复审核终结时收尾触发消息的 reaction。

    送审时挂上的 👀 标记随审核结束让位：任务操作记录里有已完成的 reaction
    就恢复它（同一条消息只保留最后一次的回应），没有就清空标记。事实取自
    basis 登记的操作记录（与审核项同寿命），不依赖操作的执行顺序；登记已
    失效或旧审核项缺 forkOf 时降级为只清标记。收尾失败只记日志，不影响
    审核动作本身。
    """
    messageID = item.get("messageID") or item.get("triggerMsgID")
    chatID = item.get("chatID")
    if messageID is None or chatID is None:
        return

    emoji = None
    forkRef = getForkRef(item)
    if forkRef is not None:
        basis = takeTaskBasis(forkRef.taskID)
        if basis is None:
            await logSystemEvent(
                "LLM 审核收尾找不到任务登记，只清除送审标记",
                f"task={forkRef.taskID}, chat={chatID}", LogLevel.WARNING,
            )
        else:
            emoji = next(
                (
                    toAllowedEmoji(record.operation.args.get("emoji", ""))
                    for record in reversed(basis.records)
                    if record.operation.name == REACTION_CAPABILITY_NAME
                    and record.result.status == OperationStatus.DONE
                ),
                None,
            )

    try:
        await bot.set_message_reaction(
            chat_id=chatID,
            message_id=messageID,
            reaction=[ReactionTypeEmoji(emoji=emoji)] if emoji else [],
        )
    except Exception as e:
        await logSystemEvent(
            "LLM 审核收尾 reaction 失败",
            f"chat={chatID}, emoji={emoji or '（清除）'} | {type(e).__name__}: {e}",
            LogLevel.WARNING,
        )


async def writeReviewReceipt(item: dict, receipt: dict) -> None:
    """把审核回执写进产生该内容的操作记录；记录已不存在或存储异常时降级 WARNING。"""
    forkRef = getForkRef(item)
    if forkRef is None:
        return
    try:
        store = getContextStore()
        written = await store.appendReceipt(
            forkRef.contextID, forkRef.taskID, forkRef.operationIndex, receipt,
        )
        if not written:
            await logSystemEvent(
                "LLM 审核回执落空", "目标操作记录已不存在（可能已被清理或压缩）", LogLevel.WARNING,
            )
    except Exception as e:
        await logSystemEvent(
            "LLM 审核回执写入失败", type(e).__name__, LogLevel.WARNING, exception=e,
        )


def sentReceipt(item: dict, chatRowID: int | None) -> dict:
    """回复已发到目标聊天的审核回执；chatRowID 是聊天历史里的行 ID。"""
    return {"outcome": "sent", "text": item["reply"], "at": time.time(), "chatRowID": chatRowID}


def cancelledReceipt() -> dict:
    """审核项被取消的审核回执。"""
    return {"outcome": "cancelled", "at": time.time()}


async def reviewSend(bot, item: dict) -> None:
    """
    发送回复审核项的 reply 至目标聊天，写回执并收尾触发消息的 reaction。

    只处理队列里的回复项（读 messageID）；记忆项的批准走 approveMemoryReview
    （三条入口共用），传进来按误用抛 ValueError。Telegram 条目不经这里，缘由见
    模块说明。
    """
    if item.get("kind", "reply") == "memory":
        raise ValueError("记忆审核项的批准走 approveMemoryReview，不经 reviewSend")

    chatRowID = await sendLLMReply(
        bot=bot,
        chatID=item["chatID"],
        reply=item["reply"],
        replyToMessageID=item.get("messageID"),
    )
    await logAction(
        "System", "LLM 审核：发送",
        f"原文：{item['originalMsg']}", LogLevel.INFO, LogChildType.WITH_ONE_CHILD,
    )
    await writeReviewReceipt(item, sentReceipt(item, chatRowID))
    await settleTriggerReaction(item, bot)


async def reviewCancel(bot, item: dict) -> None:
    """
    取消审核项，记录日志。

    参数:
        bot: Telegram Bot 实例，用于收尾触发消息的 reaction
        item: 审核项
    """
    kind = item.get("kind", "reply")
    if kind == "memory":
        action = item.get("action", {})
        await logAction(
            "System", "LLM 审核：记忆操作取消",
            f"{action.get('action', '?')} | "
            f"scope={action.get('scopeType', '?')}:{action.get('scopeID', '')}",
            LogLevel.INFO, LogChildType.WITH_ONE_CHILD,
        )
        return

    await logAction(
        "System", "LLM 审核：取消",
        f"原文：{item['originalMsg']}", LogLevel.INFO, LogChildType.WITH_ONE_CHILD,
    )
    await writeReviewReceipt(item, cancelledReceipt())
    await settleTriggerReaction(item, bot)


async def reviewEditSubmit(item: dict, editedText: str) -> dict:
    """
    提交编辑后的审核项，记录日志，返回更新后的审核项。
    若编辑内容为空则返回原始 item（不修改）。

    参数:
        item: 原始审核项
        editedText: 编辑后的文本

    返回:
        更新后的审核项
    """
    if not editedText.strip():
        return item

    kind = item.get("kind", "reply")
    editedItem = _updateReviewItemText(item, editedText)

    if kind == "memory":
        actionData = item.get("action", {})
        actionType = actionData.get("action", "?")
        scopeType = actionData.get("scopeType", "?")
        scopeID = actionData.get("scopeID", "")
        memoryID = actionData.get("memoryID")
        detail = f"{actionType} | scope={scopeType}:{scopeID}"
        if memoryID is not None:
            detail += f" | id=#{memoryID}"
        await logAction(
            "System",
            "LLM 审核：记忆操作编辑完成",
            detail,
            LogLevel.INFO, LogChildType.WITH_ONE_CHILD,
        )
        return editedItem

    # kind == "reply"
    await logAction(
        "System",
        "LLM 审核：编辑完成",
        f"原文：{item['originalMsg']}", LogLevel.INFO, LogChildType.WITH_CHILD,
    )
    await logAction(
        "System", "",
        f"编辑后：{editedText[:_LOG_EDIT_LEN]}", LogLevel.INFO, LogChildType.LAST_CHILD,
    )
    return editedItem
