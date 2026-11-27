"""
tests/utils/llm/context/test_lifecycle.py

存储实例的安装与取得、闲置上下文清理（utils/llm/context/lifecycle.py）。
"""

from unittest.mock import MagicMock

import pytest
from cryptography.fernet import Fernet

from utils.core import crypto
from utils.core.database import Database
from utils.core.stateManager import StateManager
from utils.llm.context.lifecycle import cleanupStaleContextsOnce, getContextStore, initContextStore
from utils.llm.context.store import ContextStore, StorageNotInitialized


def test_initContextStoreInstallsIntoStateManager(tmp_path, monkeypatch):
    """初始化把存储实例装进 stateManager；任务入口之后经 getContextStore 取到同一个"""
    state = StateManager()
    monkeypatch.setattr("utils.llm.context.lifecycle.getStateManager", lambda: state)
    dbPath = str(tmp_path / "ctx.db")

    initContextStore(dbPath)

    store = getContextStore()
    assert isinstance(store, ContextStore)
    assert store._db._dbPath == dbPath


def test_getContextStoreRaisesBeforeInit(monkeypatch):
    """没安装存储就取用：抛 StorageNotInitialized，任务入口据此报告初始化失败"""
    monkeypatch.setattr("utils.llm.context.lifecycle.getStateManager", lambda: StateManager())

    with pytest.raises(StorageNotInitialized):
        getContextStore()


async def test_cleanupStaleContextsOnceRemovesIdleContexts(journalEnv, monkeypatch):
    """闲置超期的上下文被清理轮删掉，返回删除数量。"""
    import time as timeModule

    _, store, db = journalEnv
    await store.finishTask("journal-task", "completed", 1)
    stale = timeModule.time() - 30 * 86400
    await db.run(lambda conn: conn.execute("UPDATE contexts SET lastActivity=?", (stale,)))
    monkeypatch.setattr("utils.llm.context.lifecycle.getContextStore", lambda: store)

    assert await cleanupStaleContextsOnce() == 1
    assert await store.listContexts() == []


async def test_cleanupStaleContextsOnceInitializesFreshStore(tmp_path, monkeypatch):
    """没跑过任务的空库也能直接进清理轮：Once 内部补建表，不依赖首个 LLM 任务。"""
    monkeypatch.setattr(crypto, "KEY_PATH", str(tmp_path / ".chatKey"))
    monkeypatch.setattr(crypto, "_fernetCache", Fernet(Fernet.generate_key()))
    monkeypatch.setattr("utils.core.database.getResourceManager", lambda: MagicMock())
    store = ContextStore(Database(str(tmp_path / "fresh.db"), "ContextCleanupTest"))

    monkeypatch.setattr("utils.llm.context.lifecycle.getContextStore", lambda: store)

    assert await cleanupStaleContextsOnce() == 0
    assert await store.listContexts() == []
