"""
utils/llm/context/lifecycle.py

存储实例的安装与取得、闲置上下文的周期清理。

启动时安装本次运行的存储实例，首个任务异步建表并整理上次运行中断的状态；
后台任务按日扫描，连续无活动超过保留期限的上下文连同聊天的当前指向一并删除。
"""

import asyncio

from config import (
    LLM_CONTEXT_CLEANUP_INTERVAL_SECONDS,
    LLM_CONTEXT_DB_PATH,
    LLM_CONTEXT_IDLE_DELETE_DAYS,
)

from utils.core.database import Database
from utils.core.logger import logSystemEvent, LogLevel
from utils.core.stateManager import getStateManager

from .store import ContextStore, StorageNotInitialized




# 启动后首轮清理的延迟：扫描间隔是一天，每日重启的部署等不到第一轮
_FIRST_CLEANUP_DELAY_SECONDS = 300




def initContextStore(dbPath: str = LLM_CONTEXT_DB_PATH):
    """初始化本次运行的存储实例；首个任务异步建表并整理上次运行中断的状态。"""
    store = ContextStore(Database(dbPath, "LLMContext"))
    getStateManager().setLLMContextStore(store)


def getContextStore() -> ContextStore:
    """取得启动时安装的存储，初始化失败时向任务入口报告。"""
    store = getStateManager().getLLMContextStore()
    if store is None:
        raise StorageNotInitialized("工作上下文存储尚未初始化")
    return store


async def cleanupStaleContextsOnce() -> int:
    """清理一轮闲置上下文；建表尚未发生时在此补做（重启后 recover 语义正确）。"""
    store = getContextStore()
    await store.initialize()
    removed = await store.deleteStaleContexts(LLM_CONTEXT_IDLE_DELETE_DAYS * 86400)
    if removed:
        await logSystemEvent(
            "LLM 工作上下文闲置清理", f"删除 {len(removed)} 个上下文", LogLevel.INFO,
        )
    return len(removed)


async def cleanupStaleContexts():
    """后台任务：周期清理闲置超过保留期限的工作上下文。"""
    firstRound = True
    while True:
        try:
            delay = _FIRST_CLEANUP_DELAY_SECONDS if firstRound else LLM_CONTEXT_CLEANUP_INTERVAL_SECONDS
            firstRound = False
            await asyncio.sleep(delay)
            await cleanupStaleContextsOnce()
        except asyncio.CancelledError:
            break
        except Exception as e:
            await logSystemEvent(
                "LLM 工作上下文清理失败", type(e).__name__, LogLevel.ERROR, exception=e,
            )
