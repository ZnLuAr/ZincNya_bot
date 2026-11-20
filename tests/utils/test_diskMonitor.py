"""
tests/utils/test_diskMonitor.py

测试 utils/diskMonitor.py：双阈值判定、大小统计与告警文案的纯函数，
以及单轮检查的触发 / 冷却 / 通知行为（while 外壳不在此测）。
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from telegram.error import TelegramError

from config import DISK_WARNING_THRESHOLD_BYTES

from utils import diskMonitor
from utils.diskMonitor import (
    buildDiskAlertText,
    checkDiskSpaceOnce,
    collectEntrySizes,
    isDiskSpaceLow,
    _formatSize,
)


_T = DISK_WARNING_THRESHOLD_BYTES


# ============================================================================
# isDiskSpaceLow() 测试
# ============================================================================

@pytest.mark.parametrize("total,free,expected", [
    (100 * _T, _T // 2, True),          # 字节与比例双低 → 告警
    (8 * _T, 9 * _T // 10, False),      # 仅字节低（小盘：比例仍剩约 12.5%）
    (1000 * _T, 50 * _T, False),        # 仅比例低（大盘：绝对量仍充足）
    (100 * _T, 50 * _T, False),         # 空间充足
])
def test_isDiskSpaceLow_requires_both_thresholds(total, free, expected):
    """双条件 and 语义：单一条件满足不告警"""
    assert isDiskSpaceLow(total, free) is expected


# ============================================================================
# _formatSize() 测试
# ============================================================================

@pytest.mark.parametrize("sizeBytes,expected", [
    (0, "0B"),
    (512, "512B"),
    (2048, "2.0KB"),
    (3 * 1024 ** 2 + 512 * 1024, "3.5MB"),
    (5 * 1024 ** 3, "5.0GB"),
])
def test_formatSize(sizeBytes, expected):
    assert _formatSize(sizeBytes) == expected


# ============================================================================
# collectEntrySizes() 测试
# ============================================================================

def test_collectEntrySizes_sorted_and_recursive(tmp_path):
    """一级子项按递归总大小降序，嵌套文件计入所属一级目录"""
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "one.bin").write_bytes(b"x" * 100)
    (tmp_path / "a" / "nested").mkdir()
    (tmp_path / "a" / "nested" / "two.bin").write_bytes(b"x" * 50)
    (tmp_path / "b").mkdir()
    (tmp_path / "b" / "three.bin").write_bytes(b"x" * 200)
    (tmp_path / "loose.bin").write_bytes(b"x" * 10)

    sizes = collectEntrySizes(str(tmp_path))

    assert sizes == [("b", 200), ("a", 150), ("loose.bin", 10)]


def test_collectEntrySizes_missing_dir(tmp_path):
    """目录不存在时返回空列表（不抛）"""
    assert collectEntrySizes(str(tmp_path / "nope")) == []


# ============================================================================
# buildDiskAlertText() 测试
# ============================================================================

def test_buildDiskAlertText_with_top_entries():
    """文案含已用比例与占用大头条目"""
    text = buildDiskAlertText(100 * _T, 50 * _T, [("chatExport", 1024), ("llm", 512)])

    assert "50%" in text
    assert "chatExport" in text and "1.0KB" in text
    assert "llm" in text and "512B" in text


def test_buildDiskAlertText_without_entries():
    """无占用数据时不渲染大头段"""
    text = buildDiskAlertText(100 * _T, 50 * _T, [])

    assert "占用大头" not in text


# ============================================================================
# checkDiskSpaceOnce() 测试
# ============================================================================

@pytest.fixture
def diskEnv(monkeypatch):
    """隔离单轮检查的外部依赖：冷却状态、日志、占用统计、ops 名单与发送"""
    app = MagicMock()
    app.bot.send_message = AsyncMock()
    monkeypatch.setattr(diskMonitor, "_lastAlertTime", float("-inf"))
    monkeypatch.setattr(diskMonitor, "logSystemEvent", AsyncMock())
    monkeypatch.setattr(diskMonitor, "collectEntrySizes", lambda _dir: [])
    monkeypatch.setattr(diskMonitor, "getOperatorsWithPermission", lambda _p: ["1", "2"])
    return app


def _patchUsage(monkeypatch, total: int, free: int):
    monkeypatch.setattr(
        diskMonitor, "shutil",
        SimpleNamespace(disk_usage=lambda _path: SimpleNamespace(total=total, free=free)),
    )


async def test_checkDiskSpaceOnce_alerts_and_cools_down(diskEnv, monkeypatch):
    """低空间触发告警并逐个通知；冷却窗口内不重复通知"""
    _patchUsage(monkeypatch, 100 * _T, _T // 2)

    assert await checkDiskSpaceOnce(diskEnv) is True
    assert diskEnv.bot.send_message.await_count == 2

    assert await checkDiskSpaceOnce(diskEnv) is False
    assert diskEnv.bot.send_message.await_count == 2


async def test_checkDiskSpaceOnce_skips_healthy(diskEnv, monkeypatch):
    """空间充足时不记日志不发通知"""
    _patchUsage(monkeypatch, 100 * _T, 50 * _T)

    assert await checkDiskSpaceOnce(diskEnv) is False
    diskEnv.bot.send_message.assert_not_awaited()
    diskMonitor.logSystemEvent.assert_not_awaited()


async def test_checkDiskSpaceOnce_tolerates_telegram_error(diskEnv, monkeypatch):
    """单个 op 发送失败静默跳过，其余 op 照常，不向上抛"""
    _patchUsage(monkeypatch, 100 * _T, _T // 2)
    diskEnv.bot.send_message.side_effect = TelegramError("blocked")

    assert await checkDiskSpaceOnce(diskEnv) is True
    assert diskEnv.bot.send_message.await_count == 2


async def test_checkDiskSpaceOnce_logs_unexpected_send_error(diskEnv, monkeypatch):
    """非 TelegramError 的发送异常逐个记 ERROR 日志，不上抛"""
    _patchUsage(monkeypatch, 100 * _T, _T // 2)
    diskEnv.bot.send_message.side_effect = RuntimeError("boom")

    assert await checkDiskSpaceOnce(diskEnv) is True
    assert diskMonitor.logSystemEvent.await_count == 3  # 1 次告警 + 2 个 op 各一次失败
    loggedDetails = [str(call.args[1]) for call in diskMonitor.logSystemEvent.await_args_list]
    assert any("RuntimeError" in detail for detail in loggedDetails)
