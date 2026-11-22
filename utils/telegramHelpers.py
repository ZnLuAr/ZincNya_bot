"""
utils/telegramHelpers.py

Telegram 消息操作的公共工具函数。
"""

from datetime import datetime
from html import escape as _htmlEscape

from telegram.constants import MessageEntityType
from telegram.error import BadRequest

from config import TG_MESSAGE_MAX_LEN

from utils.chatHistory import recordBotMessage
from utils.markdownToHtml import convertMarkdownToHtml




def escapeHtml(text: str) -> str:
    """转义 HTML 特殊字符（& < >），用于 TG HTML parse_mode 的动态文本拼接。

    封装标准库 html.escape(quote=False)——只转义 & < >，不转义引号（卡片正文用，
    非属性值）。emoji 等普通 Unicode 字符不受影响，原样保留。
    """
    return _htmlEscape(text, quote=False)




async def safeEditMessage(message, text: str, **kwargs) -> bool:
    """
    安全地编辑消息，抑制 "Message is not modified" 错误。

    当用户快速点击按钮时，可能触发多次编辑请求，
    如果内容相同，Telegram 会抛出 BadRequest。

    返回:
        True  - 编辑成功
        False - 内容未变化（静默忽略）
    """
    try:
        await message.edit_text(text, **kwargs)
        return True
    except BadRequest as e:
        if "Message is not modified" in str(e):
            return False
        raise




def isMentionedByEntity(message, botUsername: str) -> bool:
    """
    按 Telegram mention entity 精确匹配 @botUsername。

    只认 MessageEntityType.MENTION 实体且实体文本与 @botUsername 完全相等
    （子串匹配会让 @notmybot 之类同前缀名误中），同时检查 text 与 caption
    （支持图片 caption @bot 场景）。
    """
    expected = f"@{botUsername}".lower()
    for text, entities in (
        (message.text or "", message.entities or []),
        (message.caption or "", message.caption_entities or []),
    ):
        for entity in entities:
            if entity.type != MessageEntityType.MENTION:
                continue
            mention = text[entity.offset:entity.offset + entity.length].lower()
            if mention == expected:
                return True
    return False




def removeMention(text: str, botUsername: str) -> str:
    """
    去除消息中的 @bot 前缀，返回纯文本。

    参数:
        text: 消息文本
        botUsername: bot 的用户名

    返回:
        去除 @bot 后的纯文本
    """
    import re
    pattern = re.compile(re.escape(f"@{botUsername}"), re.IGNORECASE)
    return pattern.sub("", text).strip()




def getTelegramSenderName(message) -> str:
    """提取 Telegram 消息的发送者名称，缺失时回退为聊天名称或 Unknown。"""
    user = getattr(message, "from_user", None)
    if user:
        return user.username or user.first_name or "Unknown"

    chat = getattr(message, "chat", None)
    if chat:
        return getattr(chat, "title", None) or getattr(chat, "full_name", None) or "Unknown"

    return "Unknown"




def extractTelegramMessageText(message) -> str:
    """提取 Telegram 消息的可读文本，媒体没有正文时返回类型标记。"""
    if message.text:
        return message.text
    if message.caption:
        prefix = ""
        if message.photo:
            prefix = "[图片] "
        elif message.document:
            prefix = "[文件] "
        elif message.video:
            prefix = "[视频] "
        elif message.animation:
            prefix = "[GIF] "
        return prefix + message.caption
    if message.photo:
        return "[图片]"
    if message.sticker:
        emoji = message.sticker.emoji or ""
        return f"[贴纸] {emoji}".strip()
    if message.animation:
        return "[GIF]"
    if message.video:
        return "[视频]"
    if message.voice:
        return "[语音消息]"
    if message.video_note:
        return "[视频留言]"
    if message.audio:
        title = message.audio.title or ""
        return f"[音频] {title}".strip()
    if message.document:
        name = message.document.file_name or ""
        return f"[文件] {name}".strip()
    if message.contact:
        return "[联系人]"
    if message.location:
        return "[位置]"
    if message.poll:
        return f"[投票] {message.poll.question}"
    return ""




def getTelegramMessageTime(message, formatString: str = "%H:%M:%S") -> str:
    """按消息发生时间格式化时间；Telegram 未提供时间时使用当前时间。"""
    messageDate = getattr(message, "date", None)
    if messageDate is None:
        messageDate = datetime.now()
    elif messageDate.tzinfo is not None:
        messageDate = messageDate.astimezone().replace(tzinfo=None)
    return messageDate.strftime(formatString)




def truncateText(text: str, limit: int, *, suffix: str = "…") -> str:
    """
    按 Unicode 码点长度截断文本，超出 limit 时附加 suffix，保证返回长度 ≤ limit。

    limit ≤ len(suffix) 时返回 suffix 前 limit 个字符，避免负切片。
    suffix 默认单字省略号；调用方可传 "……[内容过长，已截断]" / "..." 等自定义提示。

    与 scripts/merge_data.py 的 _truncate（按显示宽度 east_asian_width 截断，做终端表格列对齐）
    语义不同，有意不统一。
    """
    if len(text) <= limit:
        return text
    if limit <= len(suffix):
        return suffix[:limit]
    return text[:limit - len(suffix)] + suffix




def prepareMarkdownReply(reply: str, maxLength: int = TG_MESSAGE_MAX_LEN) -> tuple[str, str]:
    """
    准备 LLM 回复文本：转换 Markdown → HTML

    功能：
    - 将 LLM 输出的 Markdown 格式转换为 Telegram HTML
    - 自动截断过长消息
    - 返回 (text, parse_mode) 元组，供调用方发送

    参数：
        reply: LLM 原始回复（Markdown 格式）
        maxLength: 最大消息长度（默认 4096）

    返回：
        (text, parse_mode) 元组
        - text: 转换后的 HTML 文本（已截断）
        - parse_mode: "HTML"

    示例：
        >>> prepareMarkdownReply("这是 **重要** 内容")
        ('这是 <b>重要</b> 内容', 'HTML')
    """
    htmlText = convertMarkdownToHtml(reply)
    htmlText = truncateText(htmlText, maxLength, suffix="...")
    return (htmlText, "HTML")




async def sendLLMReply(
    bot,
    chatID: str | int,
    reply: str,
    replyToMessageID: int | None = None,
    maxLength: int = TG_MESSAGE_MAX_LEN,
) -> int | None:
    """
    发送 LLM 回复：转换 Markdown → HTML + 自动错误降级

    功能：
    - 调用 prepareMarkdownReply 转换格式
    - 发送消息
    - 如果 Telegram HTML 解析失败，自动降级为纯文本重新发送
    - 发送成功后写入聊天历史（chatHistory.recordBotMessage）

    参数：
        bot: Telegram Bot 实例
        chatID: 目标聊天 ID
        reply: LLM 原始回复（Markdown 格式）
        replyToMessageID: 回复的消息 ID（可选）
        maxLength: 最大消息长度（默认 4096）

    返回：
        聊天历史记录 ID（供发言操作关联，工作上下文补新时跳过已呈现的发言）；
        写库失败返回 None。只关心成功与否的调用方按真值使用不受影响。

    示例：
        await sendLLMReply(
            bot=context.bot,
            chatID=123456,
            reply="这是 **重要** 内容",
            replyToMessageID=789,
        )
    """
    from utils.core.logger import logAction, LogLevel, LogChildType

    text, parse_mode = prepareMarkdownReply(reply, maxLength)

    try:
        sent = await bot.send_message(
            chat_id=chatID,
            text=text,
            parse_mode=parse_mode,
            reply_to_message_id=replyToMessageID,
        )
    except BadRequest as e:
        if "can't parse entities" in str(e).lower():
            # HTML 解析失败，降级为纯文本
            await logAction(
                "System",
                "LLM 回复 HTML 解析失败，降级为纯文本",
                str(e),
                LogLevel.WARNING,
                LogChildType.WITH_ONE_CHILD,
            )
            truncated = truncateText(reply, maxLength, suffix="...")
            sent = await bot.send_message(
                chat_id=chatID,
                text=truncated,
                reply_to_message_id=replyToMessageID,
            )
        else:
            raise

    # 发送成功（含 HTML 解析失败降级重发路径）→ 写入聊天历史。
    # 记转换前的原始 Markdown reply（与 mainLoop 记 textToSend 原文同语义）；
    # recordBotMessage 内部自带 try/except 返回 None，发送路径不会被写库失败炸掉。
    # 带 Telegram 消息 ID：同一条消息重复入库自然去重
    return await recordBotMessage(
        str(chatID), reply, telegramMessageID=sent.message_id,
    )
