"""context 包测试共用的夹具：临时数据库与密钥，包内各模块的日志接替身。"""

from unittest.mock import AsyncMock, MagicMock

import pytest
from cryptography.fernet import Fernet

from utils.core import crypto
from utils.core.database import Database
from utils.llm.context.journal import ContextJournal
from utils.llm.context.store import ContextStore


@pytest.fixture
async def journalEnv(tmp_path, monkeypatch):
    """数据库与密钥都限定在测试目录，不读取项目的真实 data。"""
    monkeypatch.setattr(crypto, "KEY_PATH", str(tmp_path / ".chatKey"))
    monkeypatch.setattr(crypto, "_fernetCache", Fernet(Fernet.generate_key()))
    monkeypatch.setattr("utils.core.database.getResourceManager", lambda: MagicMock())
    for module in ("store", "history", "chatSync", "compaction", "lifecycle"):
        monkeypatch.setattr(f"utils.llm.context.{module}.logSystemEvent", AsyncMock())
    db = Database(str(tmp_path / "contexts.db"), "ContextJournalTest")
    store = ContextStore(db)
    await store.initialize()
    contextID = await store.createContext("-100")
    await store.createTask(contextID, "journal-task")
    return ContextJournal(store, contextID, "journal-task"), store, db
