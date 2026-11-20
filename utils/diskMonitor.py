"""
utils/diskMonitor.py

磁盘空间监控后台任务
"""

import os
import time
import shutil
import asyncio

from telegram.error import TelegramError

from config import (
    DATA_DIR,
    DISK_MONITOR_INTERVAL,
    DISK_WARNING_THRESHOLD_BYTES,
    DISK_WARNING_THRESHOLD_RATIO,
    DISK_ALERT_COOLDOWN,
    Permission,
)

from utils.core.logger import logSystemEvent, LogLevel, LogChildType
from utils.operators import getOperatorsWithPermission


# 告警消息里最多列出的占用大头数量（data 一级子项按大小取前 N）
_TOP_ENTRIES = 5

# 上次告警的 monotonic 时间；初始负无穷表示「从未告警」——进程刚启动时
# monotonic 读数小，若初始为 0 会被误判为冷却未过而吞掉首个告警
_lastAlertTime: float = float("-inf")




async def monitorDisk(app):
    """
    磁盘监控后台任务

    每隔 DISK_MONITOR_INTERVAL 秒检查 DATA_DIR 所在文件系统的可用空间，
    低于双阈值（字节与比例同时满足）时经冷却去重后通知 NOTIFY 权限的 OP。
    """

    while True:
        try:
            await asyncio.sleep(DISK_MONITOR_INTERVAL)
            await checkDiskSpaceOnce(app)
        except asyncio.CancelledError:
            break
        except Exception as e:
            await logSystemEvent(
                "磁盘监控任务异常",
                str(e),
                level=LogLevel.ERROR,
                childType=LogChildType.WITH_ONE_CHILD
            )
            await asyncio.sleep(min(DISK_MONITOR_INTERVAL, 10))




async def checkDiskSpaceOnce(app) -> bool:
    """
    检查一轮磁盘空间；发出告警返回 True，空间充足或冷却未过返回 False

    占用统计只在告警触发时进行（递归 walk 有成本，健康时不做）。
    """
    global _lastAlertTime

    usage = shutil.disk_usage(DATA_DIR)
    if not isDiskSpaceLow(usage.total, usage.free):
        return False

    now = time.monotonic()
    if (now - _lastAlertTime) <= DISK_ALERT_COOLDOWN:
        return False
    _lastAlertTime = now

    await logSystemEvent(
        "磁盘空间不足告警",
        f"可用：{_formatSize(usage.free)} / {_formatSize(usage.total)}",
        level=LogLevel.WARNING,
        childType=LogChildType.WITH_ONE_CHILD
    )

    text = buildDiskAlertText(usage.total, usage.free, collectEntrySizes(DATA_DIR))

    for opID in getOperatorsWithPermission(Permission.NOTIFY):
        try:
            await app.bot.send_message(chat_id=int(opID), text=text)
        except TelegramError:
            pass  # 用户 block bot / chat not found 等预期失败
        except Exception as e:
            await logSystemEvent(
                "磁盘告警发送失败",
                f"OP {opID}: {type(e).__name__}: {str(e)}",
                level=LogLevel.ERROR,
                childType=LogChildType.WITH_ONE_CHILD
            )

    return True




def isDiskSpaceLow(total: int, free: int) -> bool:
    """
    判定磁盘可用空间是否触发告警

    双条件须同时满足（and 语义）：可用字节低于 DISK_WARNING_THRESHOLD_BYTES，
    且可用比例低于 DISK_WARNING_THRESHOLD_RATIO。单一条件不告警——大盘低比例
    （剩余几十 GB 但低于比例线）与小盘高比例（比例还剩三成但绝对量见底）
    都不值得半夜叫醒 OP。
    """
    return (
        free < DISK_WARNING_THRESHOLD_BYTES
        and free < total * DISK_WARNING_THRESHOLD_RATIO
    )




def _formatSize(sizeBytes: int) -> str:
    """字节数转人类可读（1024 进制）"""
    value = float(sizeBytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{int(value)}B" if unit == "B" else f"{value:.1f}{unit}"
        value /= 1024


def collectEntrySizes(baseDir: str) -> list[tuple[str, int]]:
    """
    统计目录一级子项各自的总大小（递归），按大小降序

    单个子项消失或不可读时跳过：统计只服务于告警消息的展示，
    不追求精确到字节。
    """
    if not os.path.isdir(baseDir):
        return []

    entrySizes: list[tuple[str, int]] = []
    with os.scandir(baseDir) as scan:
        for entry in scan:
            try:
                entrySizes.append((entry.name, _entryDiskSize(entry)))
            except OSError:
                pass
    entrySizes.sort(key=lambda item: item[1], reverse=True)
    return entrySizes


def _entryDiskSize(entry) -> int:
    """单个一级子项的递归大小：文件取自身，目录 walk 累加"""
    if entry.is_file(follow_symlinks=False):
        return entry.stat(follow_symlinks=False).st_size

    total = 0
    for root, _, files in os.walk(entry.path, followlinks=False):
        for name in files:
            try:
                total += os.stat(os.path.join(root, name), follow_symlinks=False).st_size
            except OSError:
                pass
    return total


def buildDiskAlertText(total: int, free: int, entrySizes: list[tuple[str, int]]) -> str:
    """构建磁盘告警文案：可用量、已用比例与 data 目录占用大头"""
    usedPercent = (total - free) / total * 100 if total > 0 else 0.0

    text = (
        "呜哇……磁盘快见底了\n\n"
        f"可用空间只剩 {_formatSize(free)} 了喵……"
        f"（共 {_formatSize(total)}，已用 {usedPercent:.0f}%）"
    )

    if entrySizes:
        text += "\n\ndata 目录占用大头：\n"
        text += "\n".join(
            f"· {name}  {_formatSize(sizeBytes)}"
            for name, sizeBytes in entrySizes[:_TOP_ENTRIES]
        )

    return text
