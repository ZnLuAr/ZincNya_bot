"""
utils/llm/review/cards.py

Telegram 审核卡的文字与键盘。

都是纯函数，只构造字符串和 PTB 的 InlineKeyboardMarkup，不发送也不读写状态。
审核卡由发言、记忆能力（utils/llm/capability/）发出，审核项的存取见 items.py；
控制台 / chatScreen 一侧的展示见 console.py。
"""

import json

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from config import LLM_TASK_MAX_MODEL_CALLS, TG_MESSAGE_MAX_LEN

from utils.llm.models import DisplayBlocks
from utils.telegramHelpers import escapeHtml, truncateText

from .items import extractMemoryActionFields


# 审核卡片截断长度（按显示需要设定，非业务阈值——改动触发源是卡片排版而非业务需求，
# 且无跨模块共享；曾短暂放根 config 的 reply 预览长度按常量归属判据撤回至此）
_CARD_CONTENT_LEN = 500  # 记忆审核卡片中 content 的截断长度
_ORIGINAL_MSG_LEN = 1800  # 原始消息区截断长度（与 reply 预览同量级，控制卡片总长 < TG 上限）
_REPLY_PREVIEW_LEN = 1800  # 审核卡片 reply 预览长度（正文 + 框架后留余量）
_FORK_SHORT_ID_LEN = 8  # 分叉重试回执中新任务 ID 的短码长度（与状态卡一致）
_TOOL_ARGS_LEN = 500  # 工具审批卡中参数预览的截断长度（与记忆卡 content 同量级）

# 记忆结果卡读回失败时的降级说明
_RESULT_FALLBACK_NOTE = "（生效后的状态读取失败，以上为提交内容）"

# 任务终态到分叉重试回执的短语（键为 TaskStatus.value）
_TASK_OUTCOME_LABELS = {
    "completed": "已完成",
    "limitReached": "达到调用上限",
    "stopped": "被停止",
    "failed": "失败",
}




def truncateCardText(text: str, limit: int) -> str:
    """审核卡片截断：委托 truncateText 并固定「内容过长」提示（保持既有文案）。"""
    return truncateText(text, limit, suffix="……[内容过长，已截断]")


def renderOriginalMsgBlock(originalMsg: str, displayBlocks: DisplayBlocks | None = None) -> str:
    """
    渲染原始消息区为 HTML blockquote。

    视觉设计思路：blockquote 自带缩进与竖线，是主要的视觉锚点。引用与当前消息
    合并在同一个块里、以粗体小节区分——TG 块的宽度由块内最长行决定（HTML 无法
    设置块宽），分块在内容长短悬殊时两条右边缘参差不齐；合块只留一条边缘。

    displayBlocks 非 None（数据源结构化，models.DisplayBlocks）时走结构化渲染：
    prefix 标注行 + 每 pair 一个合并 blockquote（多消息批次每条消息一块，配对保真）；
    None 时走退化路径：originalMsg 可能是 TaskRequest.displayOriginalMsg 的文本
    （含 [引用的消息]/[当前用户消息] 标记 + <@sender>），按标记切分后同样
    合并为一个双小节块；无标记则整块一个 blockquote。
    两条路径都遵守铁律：先截断原始文本再 escape（截断 → 转义 → 拼），避免断实体。
    """
    if displayBlocks is not None:
        blocks = []
        prefix = (displayBlocks.prefix or "").strip()
        if prefix:
            blocks.append(escapeHtml(truncateCardText(prefix, _ORIGINAL_MSG_LEN)))
        for pair in displayBlocks.pairs:
            replyLine = (pair.get("replyLine") or "").strip()
            currentText = (pair.get("currentText") or "").strip()
            sections = []
            if replyLine:
                sections.append(f"<b>引用消息</b>\n{escapeHtml(truncateCardText(replyLine, _ORIGINAL_MSG_LEN))}")
                sections.append("\n")
            if currentText:
                sections.append(f"<b>当前消息</b>\n{escapeHtml(truncateCardText(currentText, _ORIGINAL_MSG_LEN))}")
            if sections:
                blocks.append(f"<blockquote>{chr(10).join(sections)}</blockquote>")
        return "\n".join(blocks) if blocks else f"<blockquote>{escapeHtml(truncateCardText(originalMsg, _ORIGINAL_MSG_LEN))}</blockquote>"

    truncated = truncateCardText(originalMsg, _ORIGINAL_MSG_LEN)
    replyMark = "[引用的消息]"
    currentMark = "[当前用户消息]"
    if replyMark in truncated and currentMark in truncated:
        replyPart, _, afterCurrent = truncated.partition(currentMark)
        return (
            f"<blockquote><b>引用消息</b>\n{escapeHtml(replyPart.replace(replyMark, '').strip())}"
            "\n\n"
            f"<b>当前消息</b>\n{escapeHtml(afterCurrent.strip())}</blockquote>"
        )
    return f"<blockquote>{escapeHtml(truncated)}</blockquote>"


def buildProgressLine(taskID: str, modelCall: int, operationIndex: int) -> str:
    """构造审核卡的任务进度（纯文本，转义由渲染函数统一完成）：任务 UUID、模型调用进度与操作序号。"""
    return f"任务 {taskID}\n模型调用 {modelCall}/{LLM_TASK_MAX_MODEL_CALLS} 次 · 操作 #{operationIndex}"


def buildForkSourceLine(sourceTaskID: str, sourceOperationIndex: int) -> str:
    """构造分叉来源行（纯文本，转义由渲染函数统一完成）；非分叉任务返回空串。"""
    if not sourceTaskID:
        return ""
    return f"分叉自 任务 {sourceTaskID} · 操作 #{sourceOperationIndex}"


def buildItemMetaLines(item: dict) -> tuple[str, str]:
    """从审核项保存的任务定位还原（进度行, 来源行）同一张卡的各次改写共用。

    forkOf 由 makeForkRef 产出；
    定位键缺失（升级前发出的旧条目）时返回两个空串，此时卡片只是没有任务行。
    """
    forkOf = item.get("forkOf")
    progressLine = ""
    if forkOf:
        progressLine = buildProgressLine(forkOf["taskID"], forkOf["modelCall"], forkOf["operationIndex"])
    return (
        progressLine,
        buildForkSourceLine(item.get("sourceTaskID") or "", item.get("sourceOperationIndex") or 0),
    )


def formatForkOutcome(outcome) -> str:
    """构造分叉重试的回执短语（纯文本）：新任务短码与终态；供原卡回执与 CLI 回显共用。"""
    label = _TASK_OUTCOME_LABELS.get(outcome.status.value, outcome.status.value)
    return f"新任务 {outcome.taskID[:_FORK_SHORT_ID_LEN]}（{label}）"


def formatReviewText(
    originalMsg: str, reply: str, displayBlocks: DisplayBlocks | None = None,
    progressLine: str = "", forkSourceLine: str = "",
) -> str:
    """
    构造回复审核卡片 HTML（blockquote 原始消息区 + <pre> Monospace 回复块）。

    回复展示生成物原文（等宽），不做 Markdown 富文本渲染——富文本在发送路径
    sendLLMReply → prepareMarkdownReply 才生效。
    各动态段先截断原始再转义（铁律），整体不裸截断 escape 文本。
    保留为纯文本入口（返回 HTML 字符串），供 renderReviewCard 加 suffix 后发给 ops。
    displayBlocks 透传 renderOriginalMsgBlock（结构化展示，None 走退化路径）。
    progressLine 非空时作为斜体行插在标题下（buildProgressLine 的产出）。
    forkSourceLine 非空时作为斜体行插在进度行下（buildForkSourceLine 的产出，
    分叉任务的发言标明来源任务与分叉操作）。
    """
    # 回复以 <pre> Monospace 块展示生成物原文：审核视角看的就是将要发送的内容，
    # 不做 Markdown 富文本渲染（富文本在发送路径 sendLLMReply → prepareMarkdownReply 才生效）
    replyBlock = f"<pre>{escapeHtml(truncateCardText(reply, _REPLY_PREVIEW_LEN))}</pre>"
    originalBlock = renderOriginalMsgBlock(originalMsg, displayBlocks)
    metaParts = [part for part in (progressLine, forkSourceLine) if part]
    # 表达式内不能带反斜杠（生产 3.11 的 f-string 限制），join 先提出来
    metaText = "\n".join(metaParts)
    meta = f"<i>{escapeHtml(metaText)}</i>\n\n" if metaParts else ""
    return (
        "[生成回复待审核]\n\n"
        f"{meta}"
        f"{originalBlock}\n\n"
        f"<b>回复</b>\n{replyBlock}\n\n"
        f"<i>💡 回复此消息以 :edit 修改 / :fb 补充反馈喵</i>"
    )


def buildReviewKeyboard(chatID) -> InlineKeyboardMarkup:
    """构造回复审核 inline keyboard（callback_data 不含 msgID，由 query.message.message_id 取）"""
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("✅ 发送", callback_data=f"llm:review:send:{chatID}"),
            InlineKeyboardButton("🔄 重试", callback_data=f"llm:review:retry:{chatID}"),
            InlineKeyboardButton("❌ 取消", callback_data=f"llm:review:cancel:{chatID}"),
        ],
    ])


def renderReviewCard(
    originalMsg: str, reply: str, chatID, suffix: str = "",
    displayBlocks: DisplayBlocks | None = None, progressLine: str = "", forkSourceLine: str = "",
) -> tuple[str, InlineKeyboardMarkup]:
    """
    构造回复审核卡片 (text, markup)。
    suffix 接 retry/feedback 的动态后缀（正在生成 / 失败恢复），整体再截断到 TG 上限。
    displayBlocks 透传 formatReviewText（结构化展示，None 走退化路径）。
    progressLine 透传 formatReviewText（任务进度行，旧卡更新路径不传）。
    forkSourceLine 透传 formatReviewText（分叉来源行，非分叉任务不传）。
    """
    text = formatReviewText(originalMsg, reply, displayBlocks, progressLine, forkSourceLine) + suffix
    return truncateCardText(text, TG_MESSAGE_MAX_LEN), buildReviewKeyboard(chatID)


def formatMemoryReviewText(
    action: dict, originalMsg: str, displayBlocks: DisplayBlocks | None = None,
    progressLine: str = "", forkSourceLine: str = "",
) -> str:
    """
    构造记忆审核卡片 HTML（普通文本标题 + 字段行 + 触发消息 blockquote）。

    与回复卡同风格：标题用 [xxx] 普通文本（不用粗体大标题）；字段名加粗作行内标签。
    各动态段先截断原始再 escape（铁律）。触发消息走 renderOriginalMsgBlock
    （用户 reply 触发记忆操作时同样可能含引用；displayBlocks 非 None 时走结构化渲染）。
    """
    f = extractMemoryActionFields(action)

    lines = [
        f"[记忆操作待审核 · {escapeHtml(f['actionType'].upper())}]",
        "",
        f"<b>范围</b>：{escapeHtml(f['scopeType'])}:{escapeHtml(f['scopeID'] or 'global')}",
    ]
    if f["memoryID"] is not None:
        lines.append(f"<b>目标 ID</b>：#{f['memoryID']}")
    if f["originalContent"]:
        lines.append(
            f"<b>当前内容</b>："
            f"{escapeHtml(truncateCardText(f['originalContent'], _CARD_CONTENT_LEN))}"
        )
    if f["content"]:
        label = "新内容" if f["originalContent"] else "内容"
        lines.append(
            f"<b>{label}</b>："
            f"{escapeHtml(truncateCardText(f['content'], _CARD_CONTENT_LEN))}"
        )
    if f["tags"]:
        lines.append(f"<b>标签</b>：{escapeHtml(', '.join(f['tags']))}")
    if f["priority"] is not None:
        lines.append(f"<b>优先级</b>：{f['priority']}")
    if f["originalMode"] is not None:
        lines.append(f"<b>当前模式</b>：{escapeHtml(f['originalMode'])}")
    if f["mode"] is not None:
        label = "新模式" if f["originalMode"] is not None else "模式"
        lines.append(f"<b>{label}</b>：{escapeHtml(f['mode'])}")
    if f["retrievalHint"] is not None:
        hintText = f["retrievalHint"] or "(清空)"
        lines.append(f"<b>检索说明</b>：{escapeHtml(hintText)}")
    if f["reason"]:
        lines.append(f"<b>理由</b>：{escapeHtml(truncateCardText(f['reason'], _CARD_CONTENT_LEN))}")
    lines.append("")
    lines.append("<b>触发消息</b>")
    lines.append(renderOriginalMsgBlock(originalMsg, displayBlocks))

    if f["actionType"] in ("add", "update"):
        lines.append("\n<i>💡 回复此消息并以 :edit 开头修改记忆内容</i>")

    if progressLine or forkSourceLine:
        # 进度行与来源行插在标题之后：重组一次比在字段段中间插入更稳
        metaParts = [part for part in (progressLine, forkSourceLine) if part]
        metaText = "\n".join(metaParts)
        lines.insert(1, f"<i>{escapeHtml(metaText)}</i>")
        lines.insert(2, "")
    return "\n".join(lines)


def buildMemoryReviewKeyboard(chatID) -> InlineKeyboardMarkup:
    """构造记忆审核 inline keyboard（callback_data 不含 msgID，由 query.message.message_id 取）"""
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("✅ 批准", callback_data=f"llm:memreview:approve:{chatID}"),
            InlineKeyboardButton("❌ 取消", callback_data=f"llm:memreview:cancel:{chatID}"),
        ],
    ])


def renderMemoryReviewCard(
    action: dict, originalMsg: str, chatID, suffix: str = "",
    displayBlocks: DisplayBlocks | None = None, progressLine: str = "", forkSourceLine: str = "",
) -> tuple[str, InlineKeyboardMarkup]:
    """
    构造记忆审核卡片 (text, markup)。
    memory 审核不支持 :fb（handleFeedbackRetry 拒绝 llm_memreview_），故提示只有 :edit。
    displayBlocks 透传 formatMemoryReviewText（结构化展示，None 走退化路径）。
    progressLine 透传 formatMemoryReviewText（任务进度行，buildItemMetaLines 的产出；
    初发、:edit 重渲染与冲突刷新都传，旧条目没有定位时为空）。
    forkSourceLine 透传 formatMemoryReviewText（分叉来源行，非分叉任务不传）。
    """
    text = formatMemoryReviewText(action, originalMsg, displayBlocks, progressLine, forkSourceLine) + suffix

    return truncateCardText(text, TG_MESSAGE_MAX_LEN), buildMemoryReviewKeyboard(chatID)


def formatMemoryResultText(
    fields: dict | None, action: dict, originalMsg: str, displayBlocks: DisplayBlocks | None = None,
    progressLine: str = "", forkSourceLine: str = "",
) -> str:
    """
    构造记忆操作批准后的结果卡 HTML：生效（删除操作则是删除前）的记录状态 + 触发消息 blockquote。

    fields 是执行结果带出的记录状态（MemoryActionResult.fields，键同 action）；
    None 表示写入成功但读不回记录，退回展示 action 的提交内容并注明降级。
    与待审卡的区别：没有「当前 / 新」对比和理由，批准后只剩一种状态。字段行
    在前、触发消息在最后，整体截断到 TG 上限时被截掉的只会是触发消息。
    """
    f = extractMemoryActionFields(action if fields is None else fields)
    deleted = f["actionType"] == "delete"
    outcome = "已删除" if deleted else "已生效"

    lines = [f"[记忆操作已批准 · {outcome}]"]
    metaParts = [part for part in (progressLine, forkSourceLine) if part]
    if metaParts:
        metaText = "\n".join(metaParts)
        lines.append(f"<i>{escapeHtml(metaText)}</i>")
    lines.append("")
    lines.append(f"<b>操作</b>：{escapeHtml(f['actionType'].upper())}")
    lines.append(f"<b>范围</b>：{escapeHtml(f['scopeType'])}:{escapeHtml(f['scopeID'] or 'global')}")
    if f["memoryID"] is not None:
        lines.append(f"<b>记忆 ID</b>：#{f['memoryID']}")
    if f["content"]:
        contentLabel = "已删除内容" if deleted else "生效内容"
        lines.append(
            f"<b>{contentLabel}</b>：{escapeHtml(truncateCardText(f['content'], _CARD_CONTENT_LEN))}"
        )

    # 读回的记录里空值也是事实（没有标签 / 没有检索说明），显式写 (无)；
    # 降级到提交内容时只展示提交了的字段：update 不带的字段并不是空
    fromRecord = fields is not None
    tagsText = ", ".join(f["tags"])
    if tagsText or fromRecord:
        lines.append(f"<b>标签</b>：{escapeHtml(tagsText or '(无)')}")
    if f["priority"] is not None:
        lines.append(f"<b>优先级</b>：{f['priority']}")
    mode = f["mode"] if f["mode"] is not None else f["originalMode"]
    if mode is not None:
        lines.append(f"<b>模式</b>：{escapeHtml(mode)}")
    if f["retrievalHint"] is not None or fromRecord:
        lines.append(f"<b>检索说明</b>：{escapeHtml(f['retrievalHint'] or '(无)')}")
    if not fromRecord:
        lines.append(f"<i>{_RESULT_FALLBACK_NOTE}</i>")

    lines.append("")
    lines.append("<b>触发消息</b>")
    lines.append(renderOriginalMsgBlock(originalMsg, displayBlocks))
    return "\n".join(lines)




# ===========================================================================
# 工具审批卡
# ===========================================================================


def formatToolApprovalText(
    toolName: str, parameters, progressLine: str = "", forkSourceLine: str = "",
) -> str:
    """构造工具审批卡片 HTML：工具名 + 参数预览（<pre> 等宽），进度与来源行同记忆卡。"""
    # f-string 里不能嵌套同引号（生产 3.11），dumps 先提出
    argsJson = json.dumps(parameters, ensure_ascii=False) if parameters is not None else "{}"
    argsBlock = f"<pre>{escapeHtml(truncateCardText(argsJson, _TOOL_ARGS_LEN))}</pre>"

    lines = [f"[工具调用待审批]", ""]
    metaParts = [part for part in (progressLine, forkSourceLine) if part]
    if metaParts:
        metaText = "\n".join(metaParts)
        lines.append(f"<i>{escapeHtml(metaText)}</i>")
        lines.append("")
    lines.append(f"<b>工具</b>：{escapeHtml(toolName)}")
    lines.append(f"<b>参数</b>\n{argsBlock}")
    return "\n".join(lines)


def buildToolApprovalKeyboard(chatID) -> InlineKeyboardMarkup:
    """构造工具审批 inline keyboard（callback_data 不含 msgID，由 query.message.message_id 取）"""
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("✅ 批准", callback_data=f"llm:toolreview:approve:{chatID}"),
            InlineKeyboardButton("🔄 重试", callback_data=f"llm:toolreview:retry:{chatID}"),
            InlineKeyboardButton("❌ 取消", callback_data=f"llm:toolreview:cancel:{chatID}"),
        ],
    ])


def renderToolApprovalCard(
    toolName: str, parameters, chatID, suffix: str = "",
    progressLine: str = "", forkSourceLine: str = "",
) -> tuple[str, InlineKeyboardMarkup]:
    """
    构造工具审批卡片 (text, markup)；suffix 接裁决后的动态标注（已批准 / 已取消等）。
    progressLine / forkSourceLine 透传 formatToolApprovalText。
    """
    text = formatToolApprovalText(toolName, parameters, progressLine, forkSourceLine) + suffix
    return truncateCardText(text, TG_MESSAGE_MAX_LEN), buildToolApprovalKeyboard(chatID)
