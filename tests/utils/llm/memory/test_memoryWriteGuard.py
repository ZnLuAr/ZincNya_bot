"""测试模型记忆写入的事务状态 guard。"""

from unittest.mock import patch

import pytest

import utils.core.crypto as crypto
from utils.llm.memory.database import (
    MemoryWriteConflict, addMemory, getMemoryByID, updateMemory, deleteMemory,
)
from utils.llm.memory.types import MemoryWriteGuard, buildMemoryStateFingerprint




@pytest.fixture
def tmpKey(tmp_path, monkeypatch):
    monkeypatch.setattr(crypto, "KEY_PATH", str(tmp_path / ".chatKey"))
    monkeypatch.setattr(crypto, "_fernetCache", None)


@pytest.fixture
def memoryDb(inMemoryDb):
    conn = inMemoryDb
    conn.executescript("""
        CREATE TABLE memory_entries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            scope_type TEXT NOT NULL,
            scope_id TEXT NOT NULL,
            content BLOB NOT NULL,
            tags_json TEXT NOT NULL DEFAULT '[]',
            enabled INTEGER NOT NULL DEFAULT 1,
            priority INTEGER NOT NULL DEFAULT 0,
            source TEXT NOT NULL DEFAULT 'manual',
            mode TEXT NOT NULL DEFAULT 'contextual',
            retrieval_hint BLOB,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)
    return conn


@pytest.fixture
def patchRun(memoryDb):
    with patch("utils.llm.memory.database.memoryDB.run") as mockRun:
        async def _run(func):
            with memoryDb:
                return func(memoryDb)
        mockRun.side_effect = _run
        yield memoryDb


def _guard(memory, *, allowPinned=False):
    return MemoryWriteGuard(
        expectedState=buildMemoryStateFingerprint(memory),
        scopeType=memory["scope_type"],
        scopeID=memory["scope_id"],
        allowPinned=allowPinned,
    )


@pytest.mark.asyncio
async def test_staleGuardCannotOverwriteChangedTarget(tmpKey, patchRun):
    memoryID = await addMemory("user", "42", "旧事实", source="inferred")
    guard = _guard(await getMemoryByID(memoryID))
    patchRun.execute(
        "UPDATE memory_entries SET priority = 2 WHERE id = ?",
        (memoryID,),
    )
    patchRun.commit()

    # guard 拒绝是调用方要处置的预期结果：抛 MemoryWriteConflict，不混成「目标不存在」的 False
    with pytest.raises(MemoryWriteConflict):
        await updateMemory(memoryID, content="新事实", guard=guard)
    assert (await getMemoryByID(memoryID))["content"] == "旧事实"


@pytest.mark.asyncio
async def test_contextualGuardCannotWritePinnedTarget(tmpKey, patchRun):
    memoryID = await addMemory("user", "42", "事实", source="inferred")
    memory = await getMemoryByID(memoryID)
    guard = _guard(memory)

    with pytest.raises(MemoryWriteConflict):
        await updateMemory(
            memoryID,
            mode="pinned",
            guard=guard,
        )
    assert (await getMemoryByID(memoryID))["mode"] == "contextual"


@pytest.mark.asyncio
async def test_staleGuardCannotDeleteChangedTarget(tmpKey, patchRun):
    memoryID = await addMemory("user", "42", "旧事实", source="inferred")
    guard = _guard(await getMemoryByID(memoryID))
    patchRun.execute(
        "UPDATE memory_entries SET priority = 2 WHERE id = ?",
        (memoryID,),
    )
    patchRun.commit()

    with pytest.raises(MemoryWriteConflict):
        await deleteMemory(memoryID, guard=guard)
    assert await getMemoryByID(memoryID) is not None


@pytest.mark.asyncio
async def test_missingTargetStillReturnsFalse(tmpKey, patchRun):
    """目标不存在不是 guard 冲突：两种失败要能区分，这里保持返回 False、不抛。"""
    guard = _guard({"scope_type": "user", "scope_id": "42", "mode": "contextual"}, allowPinned=True)

    assert await updateMemory(999999, content="新事实", guard=guard) is False
    assert await deleteMemory(999999, guard=guard) is False


@pytest.mark.asyncio
async def test_humanGuardCanPromoteUnchangedTarget(tmpKey, patchRun):
    memoryID = await addMemory("user", "42", "事实", source="inferred")
    memory = await getMemoryByID(memoryID)

    assert await updateMemory(
        memoryID,
        mode="pinned",
        guard=_guard(memory, allowPinned=True),
    ) is True
    assert (await getMemoryByID(memoryID))["mode"] == "pinned"


@pytest.mark.asyncio
async def test_guardNeverModifiesManualMemory(tmpKey, patchRun):
    memoryID = await addMemory("global", None, "人工事实", source="manual")
    memory = await getMemoryByID(memoryID)

    with pytest.raises(MemoryWriteConflict):
        await updateMemory(
            memoryID,
            content="模型改写",
            guard=_guard(memory, allowPinned=True),
        )
    assert (await getMemoryByID(memoryID))["content"] == "人工事实"
