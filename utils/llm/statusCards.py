"""
utils/llm/statusCards.py

任务状态卡：任务开始前向 ops 投递带停止按钮的卡片，结束后改写为终态。

首次生成（handlers/llm.py）与审核分叉重试（utils/llm/review/actions.py 经回调）
共用。只负责卡片的文字与投递，停止信号在 utils/llm/context/runtime.py 的任务
登记表里，按钮回调本身在 handlers/llm.py。
"""

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ContextTypes

from utils.core.logger import LogChildType, logAction, LogLevel
from utils.llm.models import TaskRequest
from utils.llm.operation import TaskOutcome
from utils.llm.review.cards import truncateCardText
from utils.telegramHelpers import escapeHtml




# 状态卡预览显示触发消息的长度上限（调用方组装终态卡 preview 参数时复用）
STATUS_PREVIEW_LEN = 80

# 状态卡上 taskID 只显示短码；完整 UUID 在任务日志里，停止按钮的 callback 仍携带完整值
_STATUS_SHORT_ID_LEN = 8

# 任务终态到状态卡展示（图标, 短语），标题渲染为「{图标} LLM 任务{短语}」
TASK_END_LABELS = {
    "completed": ("✅", "已完成"),
    "limitReached": ("⚠️", "达到调用上限"),
    "stopped": ("⏹", "被停止"),
    "failed": ("❌", "失败"),
}




async def sendTaskStatusCards(
    context: ContextTypes.DEFAULT_TYPE,
    request: TaskRequest,
    taskID: str,
    opsList: list,
) -> list[tuple[int, int]]:
    """
    任务开始前向 ops 投递带停止按钮的状态卡，返回成功投递的 (opsID, messageID)。

    一位投递失败不影响其余；一张都没投出去时怎么办（要不要中止任务）由调用方决定。
    """
    truncated = truncateCardText(request.displayOriginalMsg, STATUS_PREVIEW_LEN)
    text = (
        "🟢 LLM 任务启动\n\n"
        f"<code>{escapeHtml(taskID[:_STATUS_SHORT_ID_LEN])}</code> · "
        f"Chat <code>{escapeHtml(str(request.chatID))}</code>\n\n"
        f"<blockquote>{escapeHtml(truncated)}</blockquote>\n\n"
        "⏳ 运行中……"
    )
    markup = InlineKeyboardMarkup([[
        InlineKeyboardButton("⏹ 停止任务", callback_data=f"llm:stop:{taskID}"),
    ]])
    cards = []
    for opsID in opsList:
        try:
            sent = await context.bot.send_message(
                chat_id=int(opsID), text=text, reply_markup=markup, parse_mode="HTML",
            )
            cards.append((int(opsID), sent.message_id))
        except Exception as e:
            await logAction(
                "System", f"LLM 状态卡投递失败：{request.chatID}",
                f"opsID={opsID}, taskID={taskID}, {type(e).__name__}",
                LogLevel.WARNING, LogChildType.WITH_ONE_CHILD,
            )
    return cards


async def finalizeTaskStatusCards(
    context: ContextTypes.DEFAULT_TYPE,
    cards: list[tuple[int, int]],
    outcome: TaskOutcome,
    preview: str = "",
) -> None:
    """把状态卡改写为终态并移除停止按钮；卡可能已被删除，失败静默即可。"""
    if not cards:
        return
    icon, label = TASK_END_LABELS.get(outcome.status.value, ("❓", outcome.status.value))
    text = (
        f"{icon} LLM 任务{label}\n\n"
        f"<code>{escapeHtml(outcome.taskID[:_STATUS_SHORT_ID_LEN])}</code> · "
        f"模型调用 {outcome.modelCalls} 次 · 操作 {len(outcome.records)} 个"
    )
    if preview:
        text += f"\n\n<blockquote>{escapeHtml(preview)}</blockquote>"
    if outcome.detail:
        text += f"\n{escapeHtml(outcome.detail)}"
    for opsID, messageID in cards:
        try:
            await context.bot.edit_message_text(
                chat_id=opsID, message_id=messageID, text=text, parse_mode="HTML",
                reply_markup=None,
            )
        except Exception:
            # 终态汇总在任务日志里也有记录，单张卡改写失败不需要报告
            pass
