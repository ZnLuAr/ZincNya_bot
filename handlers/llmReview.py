"""
handlers/llmReview.py

Telegram 端 LLM 审核回调处理器（PTB 交互层）

职责：
    - 处理审核按钮回调（发送 / 重试 / 取消）
    - 处理 ops 对审核消息的 :edit 编辑
    - 处理 ops 对审核消息的 :fb 补充反馈重试
    - 处理工具审批按钮回调（批准 / 重试 / 取消）

审核卡由发言、记忆能力（utils/llm/capability/）发出；卡片的文字与键盘、bot_data 里
审核项的存取、重试等审核动作在 utils/llm/review/。

支持三类审核项：
    - llm_review_*：回复审核（发送 / 重试 / 取消 / :edit 编辑 / :fb 补充反馈）
    - llm_memreview_*：LLM 记忆操作审核（批准 / 取消 / :edit 编辑 add/update）
    - llm:toolreview:*：AFC 工具调用审批（批准 / 重试 / 取消；票据在
      utils/llm/review/approval.py 的模块级状态里，不经 bot_data）
"""

import time

from telegram import Update
from telegram.ext import ContextTypes, CallbackQueryHandler

from config import Permission, TG_MESSAGE_MAX_LEN

from utils.core.errorDecorators import handleTelegramErrors
from utils.llm.config import getAutoMode
from utils.llm.review.basis import takeTaskBasis
from utils.llm.memory.action import MemoryAction, MemoryActionContext, executeAction
from utils.llm.review.actions import (
    refreshMemoryReviewItem,
    reviewRetry,
    settleTriggerReaction,
    writeReviewReceipt,
)
from utils.llm.review.approval import (
    DECISION_APPROVED,
    DECISION_CANCELLED,
    cleanupExpiredToolApprovals,
    finalizeToolReview,
    findTicketByCard,
    resolveToolApproval,
)
from utils.llm.review.cards import (
    buildForkSourceLine,
    buildItemMetaLines,
    buildProgressLine,
    formatForkOutcome,
    formatMemoryResultText,
    formatReviewText,
    renderMemoryReviewCard,
    renderOriginalMsgBlock,
    renderReviewCard,
    renderToolApprovalCard,
    truncateCardText,
)
from utils.llm.review.items import (
    cleanupExpiredReviews,
    deleteReviewEntry,
    editIndexKey,
    isMemoryReviewKey,
    memoryReviewKey,
    replyReviewKey,
)
from utils.core.logger import logAction, LogLevel, LogChildType, logSystemEvent
from utils.llm.statusCards import (
    STATUS_PREVIEW_LEN,
    finalizeTaskStatusCards,
    sendTaskStatusCards,
    updateTaskStatusCards,
)
from utils.operators import hasPermission
from utils.telegramHelpers import escapeHtml, safeEditMessage, sendLLMReply


_TG_MAX_LEN = TG_MESSAGE_MAX_LEN  # Telegram 消息上限（平台硬约束，复用 config）
_REPLY_PREVIEW_LEN = 1800  # send 回显中 reply 预览长度（与卡片同量级）

# 日志的截断长度（按显示需要设定，非业务阈值）
_LOG_LEN = 100  # 日志中截断展示的字符数




async def handleEditReply(message, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """
    处理 ops 对审核消息的 :edit 编辑
    返回 True 表示消息已处理，调用方应 return

    安全约束：
        - 只有拥有 Permission.LLM 的 ops 本人才能编辑审核消息
        - 无权用户或点错消息时静默忽略，不打断正常群聊/审核流程
    """
    if not (message.reply_to_message and message.text and message.text.startswith(":edit ")):
        return False

    senderID = str(message.from_user.id) if message.from_user else None
    if not senderID or not hasPermission(senderID, Permission.LLM):
        return True

    replyToID = message.reply_to_message.message_id
    reviewKey = (context.bot_data or {}).get(editIndexKey(replyToID))
    if not reviewKey:
        return True

    reviewData = context.bot_data.get(reviewKey)
    if not reviewData or str(reviewData.get("opsID")) != senderID:
        return True

    isMemoryReview = isMemoryReviewKey(reviewKey)

    newText = message.text[6:].strip()
    if newText:
        chatIDEdit = reviewData["chatID"]
        if isMemoryReview:
            # 记忆审核编辑，只允许 add/update
            actionData = reviewData.get("action", {})
            if actionData.get("action") not in ("add", "update"):
                return True
            context.bot_data[reviewKey]["action"]["content"] = newText
            # hint 是从原正文派生的检索元数据；人工改写正文后旧 hint 不再可信。
            context.bot_data[reviewKey]["action"]["retrievalHint"] = ""
            progressLine, forkSourceLine = buildItemMetaLines(reviewData)
            textEdit, markupEdit = renderMemoryReviewCard(
                context.bot_data[reviewKey]["action"], reviewData["originalMsg"], chatIDEdit,
                displayBlocks=reviewData.get("displayBlocks"),
                progressLine=progressLine, forkSourceLine=forkSourceLine,
            )
        else:
            context.bot_data[reviewKey]["reply"] = newText
            textEdit, markupEdit = renderReviewCard(
                reviewData["originalMsg"], newText, chatIDEdit,
                displayBlocks=reviewData.get("displayBlocks"),
            )
        await context.bot.edit_message_text(
            chat_id=senderID,
            message_id=replyToID,
            text=textEdit,
            reply_markup=markupEdit,
            parse_mode="HTML",
        )
        await message.delete()
    return True




def _makeStatusCardCallbacks(context, request, opsList: list):
    """把状态卡投递 / 运行中进度 / 收尾包成分叉重试的卡片回调。"""
    preview = truncateCardText(request.displayOriginalMsg, STATUS_PREVIEW_LEN)
    runningCards: list = []
    runningTaskID = ""

    async def startCards(taskID: str) -> list:
        nonlocal runningTaskID
        runningTaskID = taskID
        runningCards[:] = await sendTaskStatusCards(context, request, taskID, opsList)
        return list(runningCards)

    async def reportProgress(modelCalls: int, operationCount: int) -> None:
        # 投递全失败时重试直接中止，能进循环说明卡片存在
        await updateTaskStatusCards(
            context, runningCards, taskID=runningTaskID, chatID=request.chatID,
            preview=preview, modelCalls=modelCalls, operationCount=operationCount,
        )

    async def finishCards(cards: list, outcome) -> None:
        await finalizeTaskStatusCards(context, cards, outcome, preview=preview)

    return startCards, reportProgress, finishCards




@handleTelegramErrors(errorReply="……诶、操作好像出了点问题……")
async def handleReviewCallback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """处理回复审核按钮点击（发送 / 重试 / 取消）。无权用户点击时静默忽略。"""
    query = update.callback_query
    clickerID = str(query.from_user.id) if query.from_user else None
    if not clickerID:
        return

    cleanupExpiredReviews(context.bot_data)
    cleanupExpiredToolApprovals()

    parts = query.data.split(":")
    if len(parts) != 4 or query.message is None:
        await query.answer()
        if query.message is not None:
            await safeEditMessage(query.message, "[无效的操作喵]", parse_mode="HTML")
        return
    action, chatID = parts[2:]
    chatID = int(chatID)
    msgID = str(query.message.message_id)

    key = replyReviewKey(chatID, msgID)
    reviewData = context.bot_data.get(key)
    if not reviewData:
        await query.answer()
        await safeEditMessage(query.message, "[消息已过期喵]", parse_mode="HTML")
        return

    opsID = str(reviewData["opsID"])
    if clickerID != opsID or not hasPermission(clickerID, Permission.LLM):
        return

    await query.answer()

    if action == "send":
        chatRowID: int = await sendLLMReply(
            bot=context.bot,
            chatID=chatID,
            reply=reviewData["reply"],
            replyToMessageID=reviewData.get("triggerMsgID"),
            maxLength=_TG_MAX_LEN,
        )

        sentText = (
            "[消息已发送]\n\n"
            f"{renderOriginalMsgBlock(reviewData['originalMsg'], reviewData.get('displayBlocks'))}\n\n"
            f"<b>回复</b>\n"
            f"<pre>{escapeHtml(truncateCardText(reviewData['reply'], _REPLY_PREVIEW_LEN))}</pre>"
        )
        await safeEditMessage(query.message, truncateCardText(sentText, _TG_MAX_LEN), parse_mode="HTML")

        deleteReviewEntry(context.bot_data, key)
        await logAction("System", f"LLM 生成内容审核通过：{chatID}", f"原文：{reviewData['originalMsg']}", LogLevel.INFO, LogChildType.WITH_CHILD)
        await logAction("System", "", f"生成的消息：{reviewData['reply']}", LogLevel.INFO, LogChildType.LAST_CHILD)
        await writeReviewReceipt(
            reviewData,
            {"outcome": "sent", "text": reviewData["reply"], "at": time.time(), "chatRowID": chatRowID},
        )
        await settleTriggerReaction(reviewData, context.bot)

    elif action == "retry":
        # 中间态：禁用按钮，提示正在分叉重试（与 :fb 路径同款交互——生成期间不可重复点击）
        generatingText = formatReviewText(
            reviewData["originalMsg"], reviewData["reply"], reviewData.get("displayBlocks"),
        ) + "\n\n🔄 正在分叉重试..."
        await safeEditMessage(query.message, generatingText, parse_mode="HTML")

        try:
            startCards, reportProgress, finishCards = _makeStatusCardCallbacks(
                context, reviewData["request"], [reviewData["opsID"]],
            )
            outcome = await reviewRetry(
                reviewData,
                bot=context.bot,
                botData=context.bot_data,
                autoMode=getAutoMode(),
                opsList=[reviewData["opsID"]],
                startCards=startCards,
                finishCards=finishCards,
                progressCallback=reportProgress,
                logLabel="retry",
            )
        except Exception as e:
            # 失败在原卡上恢复并标注（与 :fb 路径同款），不再另发独立消息
            prefix = f"⚠️ {escapeHtml(str(e))}" if isinstance(e, ValueError) else f"❌ 重试失败喵：{escapeHtml(str(e))}"
            recoverText, recoverMarkup = renderReviewCard(
                reviewData["originalMsg"], reviewData["reply"], chatID, suffix=f"\n\n{prefix}",
                displayBlocks=reviewData.get("displayBlocks"),
            )
            await safeEditMessage(query.message, recoverText, reply_markup=recoverMarkup, parse_mode="HTML")
            if not isinstance(e, ValueError):
                await logSystemEvent(
                    "Telegram 审核重试失败",
                    f"chatID={chatID}, error={e}",
                    LogLevel.ERROR,
                    exception=e,
                )
            return

        # 分叉完成：新发言走自己的新审核卡，原卡保持可批准 / 取消并标注去向
        forkText, forkMarkup = renderReviewCard(
            reviewData["originalMsg"], reviewData["reply"], chatID,
            suffix=f"\n\n↪ 已分叉重试：{escapeHtml(formatForkOutcome(outcome))}",
            displayBlocks=reviewData.get("displayBlocks"),
        )
        await safeEditMessage(query.message, forkText, reply_markup=forkMarkup, parse_mode="HTML")
        await logAction(
            "System", f"LLM 生成内容审核重试：{chatID}",
            f"已分叉重试，{formatForkOutcome(outcome)}；原文：{reviewData['originalMsg']}",
            LogLevel.INFO, LogChildType.WITH_ONE_CHILD,
        )

    elif action == "cancel":
        await safeEditMessage(query.message, "[已取消]", parse_mode="HTML")
        deleteReviewEntry(context.bot_data, key)
        await logAction("System", f"LLM 生成内容审核取消：{chatID}", f"原文：{reviewData['originalMsg']}", LogLevel.INFO, LogChildType.WITH_ONE_CHILD)
        await writeReviewReceipt(reviewData, {"outcome": "cancelled", "at": time.time()})
        await settleTriggerReaction(reviewData, context.bot)




@handleTelegramErrors(errorReply="……诶、操作好像出了点问题喵……")
async def handleMemoryReviewCallback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """处理记忆审核按钮；批准使用目标快照，冲突时刷新卡片并要求再次确认。"""
    query = update.callback_query
    clickerID = str(query.from_user.id) if query.from_user else None
    if not clickerID:
        return

    cleanupExpiredReviews(context.bot_data)
    cleanupExpiredToolApprovals()

    parts = query.data.split(":")
    if len(parts) != 4 or query.message is None:
        await query.answer()
        if query.message is not None:
            await safeEditMessage(query.message, "[无效的操作喵]", parse_mode="HTML")
        return
    action, chatID = parts[2:]
    msgID = str(query.message.message_id)

    key = memoryReviewKey(chatID, msgID)
    reviewData = context.bot_data.get(key)
    if not reviewData:
        await query.answer()
        await safeEditMessage(query.message, "[记忆审核已过期喵]", parse_mode="HTML")
        return

    opsID = str(reviewData["opsID"])
    if clickerID != opsID or not hasPermission(clickerID, Permission.LLM):
        return

    await query.answer()

    actionData = reviewData["action"]

    if action == "approve":
        memAction = MemoryAction.fromDict(actionData)
        # 回调里的 actionData 可被模型影响，不能用其中的 scope_id 做授权；
        # 审核项保存的原始 chat/user 才是这次请求的可信身份边界。
        actionContext = MemoryActionContext(
            chatID=reviewData.get("chatID"),
            userID=reviewData.get("userID"),
        )
        result = await executeAction(
            memAction,
            humanApproved=True,
            expectedState=actionData.get("targetState"),
            actionContext=actionContext,
        )
        progressLine, forkSourceLine = buildItemMetaLines(reviewData)
        if not result.success:
            refreshed = await refreshMemoryReviewItem(reviewData)
            warning = (
                "目标状态已变化，需要核对当前内容后再次批准"
                if refreshed else
                "操作不能成功执行，目标可能已删除或不再允许修改"
            )
            retryText, retryMarkup = renderMemoryReviewCard(
                reviewData["action"],
                reviewData["originalMsg"],
                chatID,
                suffix=f"\n\n⚠️ {warning}",
                displayBlocks=reviewData.get("displayBlocks"),
                progressLine=progressLine, forkSourceLine=forkSourceLine,
            )
            await safeEditMessage(
                query.message,
                retryText,
                reply_markup=retryMarkup,
                parse_mode="HTML",
            )
            await logAction(
                "System",
                "LLM 记忆操作需要重新确认",
                f"action={actionData.get('action')}, scope={actionData.get('scopeType')}:{actionData.get('scopeID', '')}, id={actionData.get('memoryID')}",
                LogLevel.WARNING,
                LogChildType.WITH_ONE_CHILD,
            )
            return

        # 写入已经生效：先摘掉审核项再改写卡片，改写失败时也不留一张还能再点的
        # 批准按钮（再点一次 add 会重复写入）。
        deleteReviewEntry(context.bot_data, key)
        memoryID = result.fields["memoryID"] if result.fields else actionData.get("memoryID")
        await logAction(
            "System",
            "LLM 记忆操作审核通过 (成功)",
            f"action={actionData.get('action')}, scope={actionData.get('scopeType')}:{actionData.get('scopeID', '')}, id={memoryID}",
            LogLevel.INFO, LogChildType.WITH_ONE_CHILD,
        )
        resultText = formatMemoryResultText(
            result.fields, actionData, reviewData["originalMsg"],
            displayBlocks=reviewData.get("displayBlocks"),
            progressLine=progressLine, forkSourceLine=forkSourceLine,
        )
        await safeEditMessage(query.message, truncateCardText(resultText, _TG_MAX_LEN), parse_mode="HTML")

    elif action == "cancel":
        await safeEditMessage(query.message, "[记忆操作已取消]", parse_mode="HTML")
        deleteReviewEntry(context.bot_data, key)
        await logAction(
            "System",
            f"LLM 记忆操作审核取消",
            f"action={actionData.get('action')}, scope={actionData.get('scopeType')}:{actionData.get('scopeID', '')}",
            LogLevel.INFO, LogChildType.WITH_ONE_CHILD,
        )




def _restoreToolCard(ticket, suffix: str = ""):
    """按票据重建审批卡 (text, markup)；重试失败恢复原卡时用。"""
    return renderToolApprovalCard(
        ticket.toolName, ticket.parameters, ticket.chatID, suffix=suffix,
        progressLine=buildProgressLine(ticket.taskID, ticket.modelCall, ticket.operationIndex),
        forkSourceLine=buildForkSourceLine(ticket.sourceTaskID, ticket.sourceOperationIndex),
    )




@handleTelegramErrors(errorReply="……诶、操作好像出了点问题喵……")
async def handleToolReviewCallback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """处理工具审批按钮点击（批准 / 重试 / 取消）；任何一位 LLM ops 都可裁决。"""
    query = update.callback_query
    clickerID = str(query.from_user.id) if query.from_user else None
    if not clickerID:
        return

    cleanupExpiredReviews(context.bot_data)
    cleanupExpiredToolApprovals()

    parts = query.data.split(":")
    if len(parts) != 4 or query.message is None:
        await query.answer()
        if query.message is not None:
            await safeEditMessage(query.message, "[无效的操作喵]", parse_mode="HTML")
        return
    action, chatID = parts[2:]

    # 审批卡投给全部 LLM ops、任何一位可裁决：按卡片位置反查票据（不限投递对象）
    ticket = findTicketByCard(query.message.chat_id, query.message.message_id)
    if ticket is None:
        await query.answer()
        await safeEditMessage(query.message, "[审批卡已失效喵]", parse_mode="HTML")
        return
    # callback 里的 chatID 只是回显；票据上的可信 chatID 对不上说明 data 被改过
    if str(ticket.chatID) != chatID or not hasPermission(clickerID, Permission.LLM):
        return
    await query.answer()

    if action == "approve":
        if not resolveToolApproval(ticket.ticketID, DECISION_APPROVED):
            return  # 已被另一位 ops 裁决或已作废，卡片由先到者处理
        await safeEditMessage(query.message, "[已批准，等待执行]", parse_mode="HTML")
        finalizeToolReview(ticket.ticketID)
        await logAction(
            "System", f"LLM 工具审批通过：{ticket.chatID}",
            f"task={ticket.taskID}, tool={ticket.toolName}, 操作 #{ticket.operationIndex}",
            LogLevel.INFO, LogChildType.WITH_ONE_CHILD,
        )

    elif action == "cancel":
        if not resolveToolApproval(ticket.ticketID, DECISION_CANCELLED):
            return
        await safeEditMessage(query.message, "[已取消，未执行]", parse_mode="HTML")
        finalizeToolReview(ticket.ticketID)
        await logAction(
            "System", f"LLM 工具审批取消：{ticket.chatID}",
            f"task={ticket.taskID}, tool={ticket.toolName}, 操作 #{ticket.operationIndex}",
            LogLevel.INFO, LogChildType.WITH_ONE_CHILD,
        )

    elif action == "retry":
        basis = takeTaskBasis(ticket.taskID)
        anchorRecord = (
            next((r for r in basis.records if r.operation.index == ticket.anchorIndex), None)
            if basis is not None else None
        )
        if basis is None or basis.request is None or ticket.anchorIndex == 0:
            await safeEditMessage(
                query.message,
                "[无法分叉重试：本操作之前没有已完成的进度喵]", parse_mode="HTML",
            )
            return
        if anchorRecord is None:
            await safeEditMessage(
                query.message,
                "[无法分叉重试：锚定进度已被压缩清理喵]", parse_mode="HTML",
            )
            return

        # 重试按丢弃原操作来算。先让原任务按取消收尾、原卡进入中间态，再分叉重跑生成
        resolveToolApproval(ticket.ticketID, DECISION_CANCELLED)
        finalizeToolReview(ticket.ticketID)
        await safeEditMessage(query.message, "🔄 正在分叉重试...", parse_mode="HTML")

        item = {
            "request": basis.request,
            "forkOf": {
                # 锚行可能继承自父任务（分叉任务第一批操作时锚在父任务名下），
                # 上下文存储按行归属查档，分叉点要跟着锚行的真实归属走
                "taskID": anchorRecord.taskID or ticket.taskID,
                "contextID": basis.contextID,
                "operationIndex": anchorRecord.operation.index,
                "modelCall": anchorRecord.operation.modelCall,
            },
        }
        try:
            startCards, reportProgress, finishCards = _makeStatusCardCallbacks(
                context, basis.request, [clickerID],
            )
            outcome = await reviewRetry(
                item,
                bot=context.bot,
                botData=context.bot_data,
                autoMode=getAutoMode(),
                opsList=[clickerID],
                startCards=startCards,
                finishCards=finishCards,
                progressCallback=reportProgress,
                logLabel="tool retry",
            )
        except Exception as e:
            prefix = f"⚠️ {escapeHtml(str(e))}" if isinstance(e, ValueError) else f"❌ 重试失败喵：{escapeHtml(str(e))}"
            recoverText, recoverMarkup = _restoreToolCard(ticket, suffix=f"\n\n{prefix}")
            await safeEditMessage(query.message, recoverText, reply_markup=recoverMarkup, parse_mode="HTML")
            if not isinstance(e, ValueError):
                await logSystemEvent(
                    "Telegram 工具审批重试失败",
                    f"task={ticket.taskID}, tool={ticket.toolName}, error={e}",
                    LogLevel.ERROR,
                    exception=e,
                )
            return

        forkText, forkMarkup = _restoreToolCard(
            ticket, suffix=f"\n\n↪ 已分叉重试：{escapeHtml(formatForkOutcome(outcome))}",
        )
        await safeEditMessage(query.message, forkText, reply_markup=forkMarkup, parse_mode="HTML")
        await logAction(
            "System", f"LLM 工具审批重试：{ticket.chatID}",
            f"[tool retry] 分叉自 任务 {ticket.taskID} #{anchorRecord.operation.index} → "
            f"{outcome.taskID}，tool={ticket.toolName}",
            LogLevel.INFO, LogChildType.WITH_ONE_CHILD,
        )




async def handleFeedbackRetry(message, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """
    处理 ops 对审核消息的 :fb 补充反馈重试
    返回 True 表示消息已处理，调用方应 return

    委托 utils.llm.review.actions.reviewRetry（feedback 参数）完成分叉重试，本函数
    只负责 TG 卡片交互（正在生成中间态、成功/失败回执、:fb 消息清理）。
    反馈超长由 reviewRetry 抛 ValueError（友好提示），在此恢复卡片。

    安全约束：
        - 只有拥有 Permission.LLM 的 ops 本人才能补充反馈
        - 无权用户或点错消息时静默忽略，不打断正常群聊/审核流程
        - 只支持回复审核（不支持记忆审核）
    """
    if not (message.reply_to_message and message.text and message.text.startswith(":fb ")):
        return False

    senderID = str(message.from_user.id) if message.from_user else None
    if not senderID or not hasPermission(senderID, Permission.LLM):
        return True

    replyToID = message.reply_to_message.message_id
    reviewKey = (context.bot_data or {}).get(editIndexKey(replyToID))
    if not reviewKey:
        return True

    reviewData = context.bot_data.get(reviewKey)
    if not reviewData or str(reviewData.get("opsID")) != senderID:
        return True

    # 只支持回复审核（不支持记忆审核）
    if isMemoryReviewKey(reviewKey):
        return True

    feedback = message.text[4:].strip()
    if not feedback:
        return True

    chatIDRetry = reviewData["chatID"]
    originalMsg = reviewData["originalMsg"]
    currentReply = reviewData["reply"]

    # 中间态：禁用按钮，提示正在根据补充信息分叉重试（纯文本，无 markup）
    generatingText = (
        formatReviewText(originalMsg, currentReply, reviewData.get("displayBlocks"))
        + "\n\n🔄 正在根据补充信息分叉重试..."
    )
    await context.bot.edit_message_text(
        chat_id=senderID,
        message_id=replyToID,
        text=generatingText,
        reply_markup=None,
        parse_mode="HTML",
    )

    try:
        startCards, reportProgress, finishCards = _makeStatusCardCallbacks(
            context, reviewData["request"], [reviewData["opsID"]],
        )
        outcome = await reviewRetry(
            reviewData,
            bot=context.bot,
            botData=context.bot_data,
            autoMode=getAutoMode(),
            opsList=[reviewData["opsID"]],
            feedback=feedback,
            startCards=startCards,
            finishCards=finishCards,
            progressCallback=reportProgress,
            logLabel="feedback retry",
        )
    except Exception as e:
        # 恢复审核卡片（带按钮）；ValueError（反馈过长等用户可纠正错误）用友好 ⚠️，其余用 ❌
        prefix = f"⚠️ {escapeHtml(str(e))}" if isinstance(e, ValueError) else f"❌ 生成失败喵：{escapeHtml(str(e))}"
        recoverText, recoverMarkup = renderReviewCard(
            originalMsg, currentReply, chatIDRetry, suffix=f"\n\n{prefix}",
            displayBlocks=reviewData.get("displayBlocks"),
        )
        await context.bot.edit_message_text(
            chat_id=senderID,
            message_id=replyToID,
            text=recoverText,
            reply_markup=recoverMarkup,
            parse_mode="HTML",
        )
        if not isinstance(e, ValueError):
            await logSystemEvent(
                "Telegram 补充反馈重试失败",
                f"error={e}",
                LogLevel.ERROR,
                exception=e,
            )
        return True

    # 分叉完成：新发言走自己的新审核卡，原卡保持可批准 / 取消并标注去向
    forkText, forkMarkup = renderReviewCard(
        originalMsg, currentReply, chatIDRetry,
        suffix=f"\n\n↪ 已分叉重试：{escapeHtml(formatForkOutcome(outcome))}",
        displayBlocks=reviewData.get("displayBlocks"),
    )
    await context.bot.edit_message_text(
        chat_id=senderID,
        message_id=replyToID,
        text=forkText,
        reply_markup=forkMarkup,
        parse_mode="HTML",
    )
    await message.delete()

    await logAction(
        "System",
        "LLM Telegram 审核：补充反馈重试",
        f"反馈：{feedback[:_LOG_LEN]}，{formatForkOutcome(outcome)}",
        LogLevel.INFO,
        LogChildType.WITH_ONE_CHILD,
    )

    return True




def register():
    return {
        "handlers": [
            CallbackQueryHandler(handleReviewCallback, pattern=r"^llm:review:"),
            CallbackQueryHandler(handleMemoryReviewCallback, pattern=r"^llm:memreview:"),
            CallbackQueryHandler(handleToolReviewCallback, pattern=r"^llm:toolreview:"),
        ],
        "name": "LLM Telegram 审核",
        "description": "Telegram 端 LLM 审核按钮回调（回复、记忆操作与工具审批）",
        "auth": False,
    }
