"""
tests/utils/llm/review/test_cards.py

测试 Telegram 审核卡的文字与键盘（utils/llm/review/cards.py）：
    - renderReviewCard：回复审核卡的文字、转义、截断与键盘
    - renderMemoryReviewCard：记忆操作审核卡的字段行、提示与键盘
    - formatMemoryResultText：记忆操作批准后的结果卡（生效状态、降级、截断顺序）
    - buildItemMetaLines：从审核项还原任务进度行与分叉来源行
    - displayBlocks：结构化展示块按消息配对渲染，空块退回原始文本
"""

from telegram import InlineKeyboardMarkup

from config import LLM_TASK_MAX_MODEL_CALLS, TG_MESSAGE_MAX_LEN

from utils.llm.models import DisplayBlocks
from utils.llm.operation.types import TaskOutcome, TaskStatus
from utils.llm.review.cards import (
    buildForkSourceLine,
    buildItemMetaLines,
    buildProgressLine,
    formatForkOutcome,
    formatMemoryResultText,
    renderMemoryReviewCard,
    renderReviewCard,
    truncateCardText,
)




# ===========================================================================
# 回复审核卡片渲染
# ===========================================================================

class TestRenderReviewCard:
    def test_returns_text_and_markup(self):
        text, markup = renderReviewCard("原始消息", "回复内容", 12345)
        assert isinstance(text, str)
        assert isinstance(markup, InlineKeyboardMarkup)

    def test_card_contains_label_and_content(self):
        text, _ = renderReviewCard("用户的提问", "锌酱的回答", 1)
        assert "待审核" in text
        assert "<b>" in text  # HTML 化：标题加粗
        assert "<blockquote>" in text  # 原始消息走 blockquote
        assert "用户的提问" in text
        assert "锌酱的回答" in text

    def test_card_contains_edit_and_fb_hints(self):
        """同时含 :edit 与 :fb 提示；:fb 带空格（与 startswith(':fb ') 对齐）"""
        text, _ = renderReviewCard("msg", "reply", 1)
        assert ":edit" in text
        assert ":fb " in text

    def test_suffix_appended(self):
        text, _ = renderReviewCard("msg", "reply", 1, suffix="\n\n⚠️ 警告")
        assert text.endswith("⚠️ 警告")

    def test_overlong_reply_within_tg_limit(self):
        text, _ = renderReviewCard("msg", "x" * 10000, 1)
        assert len(text) <= 4096

    def test_original_msg_merges_into_single_blockquote_when_reply_to(self):
        """originalMsg 含引用与当前消息标记时，合并为一个双小节 blockquote。"""
        originalMsg = (
            "[引用的消息]\n<@zincnya_test_bot> 原引用内容\n\n"
            "[当前用户消息]\n<@ZincPhos> 当前用户说的"
        )
        text, _ = renderReviewCard(originalMsg, "回复", 1)
        assert text.count("<blockquote>") == 1  # 引用与当前同块（宽度不齐问题）
        assert "<b>引用消息</b>" in text
        assert "<b>当前消息</b>" in text
        assert "原引用内容" in text
        assert "当前用户说的" in text

    def test_original_msg_single_blockquote_when_plain(self):
        """普通消息（无引用标记）→ 单个 blockquote"""
        text, _ = renderReviewCard("普通用户消息", "回复", 1)
        assert text.count("<blockquote>") == 1

    def test_dynamic_content_escaped(self):
        """originalMsg/reply 含 < >& → 转义为 HTML 实体，防 BotBadRequest"""
        text, _ = renderReviewCard("<script>x</script>", "a & b < c", 1)
        assert "<script>" not in text  # 原始 < 已转义
        assert "&lt;script&gt;" in text
        assert "&amp;" in text  # & 转义

    def test_keyboard_callback_data_is_4_segments(self):
        """callback_data 4 段 llm:review:{action}:{chatID}（msgID 不编码进 data）"""
        _, markup = renderReviewCard("msg", "reply", 999)
        for row in markup.inline_keyboard:
            for btn in row:
                parts = btn.callback_data.split(":")
                assert len(parts) == 4
                assert parts[0] == "llm"
                assert parts[1] == "review"
                assert parts[3] == "999"

    def test_progress_line_as_italic_paragraph_below_title(self):
        progress = buildProgressLine("t1", 2, 3)
        text, _ = renderReviewCard("msg", "reply", 1, progressLine=progress)
        assert text.split("\n\n")[1] == f"<i>{progress}</i>"

    def test_empty_progress_line_keeps_plain_card(self):
        """旧卡更新路径不传 progressLine，文案与此前完全一致。"""
        assert renderReviewCard("msg", "reply", 1) == renderReviewCard("msg", "reply", 1, progressLine="")


class TestBuildProgressLine:

    def test_format_carries_task_call_and_operation(self):
        assert buildProgressLine("t1", 2, 3) == (
            f"任务 t1\n模型调用 2/{LLM_TASK_MAX_MODEL_CALLS} 次 · 操作 #3"
        )


class TestBuildForkSourceLine:

    def test_empty_source_returns_empty_string(self):
        """非分叉任务没有来源行：审核卡不出现分叉区块"""
        assert buildForkSourceLine("", 0) == ""

    def test_fork_source_names_task_and_operation(self):
        assert buildForkSourceLine("t-9", 2) == "分叉自 任务 t-9 · 操作 #2"


class TestFormatForkOutcome:

    def test_phrase_carries_short_id_and_label(self):
        outcome = TaskOutcome(status=TaskStatus.COMPLETED, taskID="12345678-90ab-cdef")

        assert formatForkOutcome(outcome) == "新任务 12345678（已完成）"

    def test_limit_reached_label_matches_camel_status_value(self):
        """键是 TaskStatus 的驼峰 value（limitReached），不是下划线写法"""
        outcome = TaskOutcome(status=TaskStatus.LIMIT_REACHED, taskID="12345678-xxxx")

        assert formatForkOutcome(outcome) == "新任务 12345678（达到调用上限）"




# ===========================================================================
# 记忆审核卡片渲染
# ===========================================================================

class TestRenderMemoryReviewCard:
    def _addAction(self):
        return {
            "action": "add",
            "scopeType": "global",
            "scopeID": "global",
            "content": "记住这件事",
            "tags": [],
            "priority": 0,
        }

    def test_returns_text_and_markup(self):
        text, markup = renderMemoryReviewCard(self._addAction(), "触发消息", 123)
        assert isinstance(text, str)
        assert isinstance(markup, InlineKeyboardMarkup)

    def test_memory_card_contains_fields(self):
        text, _ = renderMemoryReviewCard(self._addAction(), "触发", 1)
        assert "ADD" in text
        assert "global" in text
        assert "记住这件事" in text
        assert "优先级</b>：0" in text

    def test_update_card_shows_current_and_proposed_values(self):
        action = {
            "action": "update",
            "scopeType": "global",
            "scopeID": "global",
            "memoryID": 9,
            "originalContent": "当前事实",
            "content": "拟议事实",
            "originalMode": "contextual",
            "mode": "pinned",
        }

        text, _ = renderMemoryReviewCard(action, "触发", 1)

        assert "当前内容</b>：当前事实" in text
        assert "新内容</b>：拟议事实" in text
        assert "当前模式</b>：contextual" in text
        assert "新模式</b>：pinned" in text

    def test_memory_card_has_edit_but_no_fb(self):
        """记忆卡片只有 :edit 提示，无 :fb（memory 不支持 :fb）"""
        text, _ = renderMemoryReviewCard(self._addAction(), "触发", 1)
        assert ":edit" in text
        assert ":fb" not in text

    def test_suffix_appended(self):
        text, _ = renderMemoryReviewCard(self._addAction(), "触发", 1, suffix="\n\n尾注")
        assert text.endswith("尾注")

    def test_progress_line_as_italic_line_below_title(self):
        progress = buildProgressLine("t1", 1, 2)
        text, _ = renderMemoryReviewCard(self._addAction(), "触发", 1, progressLine=progress)
        # 进度行（内部含换行）整体插在标题之后
        assert text.startswith(f"[记忆操作待审核 · ADD]\n<i>{progress}</i>\n")

    def test_keyboard_callback_data_is_4_segments(self):
        """记忆 callback_data 4 段 llm:memreview:{action}:{chatID}"""
        _, markup = renderMemoryReviewCard(self._addAction(), "触发", 888)
        for row in markup.inline_keyboard:
            for btn in row:
                parts = btn.callback_data.split(":")
                assert len(parts) == 4
                assert parts[0] == "llm"
                assert parts[1] == "memreview"
                assert parts[3] == "888"




# ===========================================================================
# 记忆操作批准后的结果卡
# ===========================================================================

# 执行结果带出的生效记录（MemoryActionResult.fields）
_RESULT_FIELDS = {
    "action": "update",
    "scopeType": "global",
    "scopeID": "global",
    "memoryID": 9,
    "content": "改后事实",
    "tags": ["偏好", "饮食"],
    "priority": 1,
    "mode": "contextual",
    "retrievalHint": "问口味时相关",
}


class TestFormatMemoryResultText:
    def test_add_card_lists_effective_record(self):
        fields = dict(_RESULT_FIELDS, action="add", memoryID=123, tags=[], retrievalHint="")
        action = {"action": "add", "scopeType": "global", "scopeID": "global", "content": "新事实", "reason": "模型给的理由"}

        text = formatMemoryResultText(fields, action, "触发")

        assert text.startswith("[记忆操作已批准 · 已生效]\n\n<b>操作</b>：ADD\n")
        assert "<b>记忆 ID</b>：#123" in text
        assert "<b>生效内容</b>：改后事实" in text
        # 读回的记录里没有标签 / 检索说明也是事实，显式写 (无)
        assert "<b>标签</b>：(无)" in text
        assert "<b>检索说明</b>：(无)" in text
        assert "理由" not in text
        assert "<b>触发消息</b>" in text

    def test_update_card_shows_merged_state_not_patch(self):
        """update 只提交 content 时，展示的是执行结果带出的完整状态。"""
        action = {
            "action": "update", "scopeType": "global", "scopeID": "global", "memoryID": 9,
            "content": "改后事实", "originalContent": "旧事实",
        }

        text = formatMemoryResultText(_RESULT_FIELDS, action, "触发")

        assert "<b>操作</b>：UPDATE" in text
        assert "<b>标签</b>：偏好, 饮食" in text
        assert "<b>优先级</b>：1" in text
        assert "<b>模式</b>：contextual" in text
        assert "<b>检索说明</b>：问口味时相关" in text
        assert "旧事实" not in text
        assert "新内容" not in text

    def test_delete_card_shows_record_before_deletion(self):
        fields = dict(_RESULT_FIELDS, action="delete", content="被删的事实")
        action = {"action": "delete", "scopeType": "global", "scopeID": "global", "memoryID": 9}

        text = formatMemoryResultText(fields, action, "触发")

        assert text.startswith("[记忆操作已批准 · 已删除]")
        assert "<b>已删除内容</b>：被删的事实" in text

    def test_missing_fields_falls_back_to_submitted_action(self):
        """读回失败：退回提交内容并注明；update 没带的字段不当成空。"""
        action = {
            "action": "update", "scopeType": "global", "scopeID": "global", "memoryID": 9,
            "content": "改后事实", "originalMode": "pinned",
        }

        text = formatMemoryResultText(None, action, "触发")

        assert "<b>生效内容</b>：改后事实" in text
        assert "（生效后的状态读取失败，以上为提交内容）" in text
        assert "标签" not in text
        # 未提交 mode，取审核时的原模式
        assert "<b>模式</b>：pinned" in text
        assert "检索说明" not in text

    def test_meta_lines_follow_title(self):
        progress = buildProgressLine("t1", 2, 3)
        source = buildForkSourceLine("t0", 4)

        text = formatMemoryResultText(_RESULT_FIELDS, {}, "触发", progressLine=progress, forkSourceLine=source)

        assert text.startswith(f"[记忆操作已批准 · 已生效]\n<i>{progress}\n{source}</i>\n")

    def test_long_trigger_block_is_cut_after_fields(self):
        """触发消息超长时被截的只是触发消息区：记忆字段全部保留、总长不超过 TG 上限。"""
        blocks = _blocks(pairs=[
            {"replyLine": "", "currentText": "长" * 1800},
            {"replyLine": "", "currentText": "文" * 1800},
            {"replyLine": "", "currentText": "字" * 1800},
        ])

        text = truncateCardText(
            formatMemoryResultText(_RESULT_FIELDS, {}, "触发", displayBlocks=blocks), TG_MESSAGE_MAX_LEN,
        )

        assert len(text) <= TG_MESSAGE_MAX_LEN
        assert "<b>检索说明</b>：问口味时相关" in text
        assert "<b>触发消息</b>" in text
        assert text.index("检索说明") < text.index("触发消息") < text.index("内容过长")

    def test_escapes_record_content(self):
        fields = dict(_RESULT_FIELDS, content="<b>假粗体</b> & more")

        text = formatMemoryResultText(fields, {}, "触发")

        assert "<b>假粗体</b>" not in text
        assert "&lt;b&gt;假粗体&lt;/b&gt; &amp; more" in text




# ===========================================================================
# 审核项的任务定位行
# ===========================================================================

class TestBuildItemMetaLines:
    def test_item_with_fork_and_source(self):
        item = {
            "forkOf": {"taskID": "t1", "contextID": "c1", "operationIndex": 2, "modelCall": 3},
            "sourceTaskID": "t0",
            "sourceOperationIndex": 4,
        }

        progress, source = buildItemMetaLines(item)

        assert progress == buildProgressLine("t1", 3, 2)
        assert source == "分叉自 任务 t0 · 操作 #4"

    def test_item_with_fork_but_no_source(self):
        item = {"forkOf": {"taskID": "t1", "contextID": "c1", "operationIndex": 2, "modelCall": 3}}

        assert buildItemMetaLines(item) == (buildProgressLine("t1", 3, 2), "")

    def test_legacy_item_without_locating_keys(self):
        """升级前发出的审核项没有定位键：两个空串，卡片只是没有任务行。"""
        assert buildItemMetaLines({"action": {}}) == ("", "")




# ===========================================================================
# displayBlocks 结构化渲染（数据源拆分——引用/当前配对 + 小标题）
# ===========================================================================

def _blocks(prefix="", pairs=None):
    return DisplayBlocks(prefix=prefix, pairs=pairs or [])


class TestDisplayBlocksRendering:
    def test_structured_single_pair_merged_block(self):
        """单消息带引用：合并为一个双小节 blockquote（宽度不齐问题的解法）"""
        blocks = _blocks(pairs=[{"replyLine": "<@rep> 被引用的话", "currentText": "当前说的"}])
        text, _ = renderReviewCard("原始", "回复", 1, displayBlocks=blocks)

        assert text.count("<blockquote>") == 1
        assert "<b>引用消息</b>" in text
        assert "<b>当前消息</b>" in text
        assert "被引用的话" in text
        assert "当前说的" in text

    def test_structured_multi_pair_pairing_preserved(self):
        """多消息批次：每条消息一个块、块内引用/当前配对（旧 partition 只切第一个的 bug 修复）"""
        blocks = _blocks(pairs=[
            {"replyLine": "<@rep> 引用一", "currentText": "消息一"},
            {"replyLine": "", "currentText": "消息二"},
            {"replyLine": "<@rep> 引用三", "currentText": "消息三"},
        ])
        text, _ = renderReviewCard("原始", "回复", 1, displayBlocks=blocks)

        assert text.count("<blockquote>") == 3          # 每条消息一块
        assert text.count("<b>引用消息</b>") == 2
        assert text.count("<b>当前消息</b>") == 3

    def test_structured_no_reply_single_block_with_heading(self):
        """无引用消息：单个当前块（带小节标题）"""
        blocks = _blocks(pairs=[{"replyLine": "", "currentText": "纯消息"}])
        text, _ = renderReviewCard("原始", "回复", 1, displayBlocks=blocks)

        assert text.count("<blockquote>") == 1
        assert "<b>引用</b>" not in text
        assert "<b>当前消息</b>" in text

    def test_structured_prefix_line(self):
        """prefix（图片标注/URL 摘要）渲染为普通文本行（不加粗，视觉弱化）"""
        blocks = _blocks(prefix="[附带 2 张图片]", pairs=[{"replyLine": "", "currentText": "看图"}])
        text, _ = renderReviewCard("原始", "回复", 1, displayBlocks=blocks)

        assert "[附带 2 张图片]" in text
        assert "<b>[附带 2 张图片]</b>" not in text

    def test_structured_dynamic_escaped(self):
        """结构化路径同样转义动态内容（截断→转义→拼铁律）"""
        blocks = _blocks(pairs=[{"replyLine": "<@rep> <script>alert(1)</script>", "currentText": "a & b < c"}])
        text, _ = renderReviewCard("原始", "回复", 1, displayBlocks=blocks)

        assert "<script>" not in text
        assert "&lt;script&gt;" in text
        assert "&amp;" in text

    def test_structured_empty_pairs_falls_back_to_original(self):
        """pairs 为空：回退原始字符串单 blockquote"""
        blocks = _blocks(pairs=[])
        text, _ = renderReviewCard("原始消息", "回复", 1, displayBlocks=blocks)

        assert text.count("<blockquote>") == 1
        assert "原始消息" in text

    def test_memory_card_uses_structured_blocks(self):
        """记忆审核卡同样走结构化合并渲染"""
        blocks = _blocks(pairs=[{"replyLine": "<@rep> 引用", "currentText": "触发记忆的消息"}])
        action = {"action": "add", "scopeType": "global", "scopeID": "global", "content": "内容"}
        text, _ = renderMemoryReviewCard(action, "原始", 1, displayBlocks=blocks)

        assert text.count("<blockquote>") == 1
        assert "<b>引用消息</b>" in text
        assert "触发记忆的消息" in text
