"""用临时数据库和临时密钥验证工作上下文的事务、恢复与故障边界。"""

import asyncio
import json
import sqlite3
import threading
import time
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from cryptography.fernet import Fernet

from utils.core import crypto
from utils.core.database import Database
from utils.llm.context import store as storeModule
from utils.llm.context.store import ContextStore, ContextStorageError




@pytest.fixture
async def storeEnv(tmp_path, monkeypatch):
    monkeypatch.setattr(crypto, "_fernetCache", Fernet(Fernet.generate_key()))
    monkeypatch.setattr("utils.core.database.getResourceManager", lambda: MagicMock())
    monkeypatch.setattr(storeModule, "logSystemEvent", AsyncMock())
    path = tmp_path / "contexts.db"
    db = Database(str(path), "ContextStoreTest")
    store = ContextStore(db)
    await store.initialize()
    return store, db, path


async def newTask(store, *, shared=False):
    contextID = await store.createContext("-100", shared=shared)
    taskID = str(uuid4())
    await store.createTask(contextID, taskID)
    return contextID, taskID


async def queryRows(db, sql, args=()):
    return await db.run(lambda conn: [dict(row) for row in conn.execute(sql, args)])




async def test_EncryptedRoundTripPreservesOperationAndMetadata(storeEnv):
    store, db, path = storeEnv
    contextID, taskID = await newTask(store)
    UUID(contextID)
    await store.beginOperation(contextID, taskID, 1, "说话", {"text": "保密正文向量甲乙丙"})
    before = await store.readRecords(contextID)
    assert before[0]["status"] == "executing"
    await store.finishOperation(contextID, taskID, 1, "done", {"modelText": "成功结果私密丁戊己"})
    await store.finishTask(taskID, "completed", 2)
    records = await store.readRecords(contextID)
    assert records[0] | {"createdAt": 0} == {
        "contextID": contextID, "taskID": taskID, "operationIndex": 1,
        "kind": "operation", "status": "done", "position": 1, "createdAt": 0,
        "content": {
            "name": "说话", "args": {"text": "保密正文向量甲乙丙"},
            "result": {"modelText": "成功结果私密丁戊己"},
        },
    }
    task = (await queryRows(db, "SELECT * FROM tasks"))[0]
    assert task["modelCalls"] == 2
    assert task["status"] == "completed"
    raw = (await queryRows(db, "SELECT content FROM records"))[0]["content"]
    assert isinstance(raw, bytes)
    for source in path.parent.glob("contexts.db*"):
        disk = source.read_bytes()
        assert "保密正文向量甲乙丙".encode() not in disk
        assert "成功结果私密丁戊己".encode() not in disk


async def test_SharedContextBindingAcrossInstancesIsAtomic(storeEnv):
    store, db, path = storeEnv
    other = ContextStore(Database(str(path), "OtherContextStore"))
    await other.initialize()
    ids = await asyncio.gather(*[
        (store if index % 2 else other).createContext("chat", shared=True)
        for index in range(12)
    ])
    assert len(set(ids)) == 1
    independent = await store.createContext("chat")
    assert independent != ids[0]
    assert await store.createContext("chat", shared=True) == ids[0]
    assert len(await queryRows(db, "SELECT * FROM currentContexts")) == 1


async def test_ConcurrentWritersAllocateDistinctPositions(storeEnv):
    store, db, path = storeEnv
    other = ContextStore(Database(str(path), "ConcurrentContextStore"))
    await other.initialize()
    contextID, taskID = await newTask(store)
    await asyncio.gather(*[
        (store if index % 2 else other).beginOperation(contextID, taskID, index, "op", {"index": index})
        for index in range(1, 13)
    ])
    records = await store.readRecords(contextID)
    assert [row["position"] for row in records] == list(range(1, 13))
    assert {row["operationIndex"] for row in records} == set(range(1, 13))
    assert len(await queryRows(db, "SELECT * FROM records")) == 12


async def test_RestartRecoversOnceAndPreservesCompletedStates(storeEnv):
    store, db, path = storeEnv
    contextID, taskID = await newTask(store)
    for index, status in enumerate(["done", "submitted", "failed", "skipped"], 1):
        await store.beginOperation(contextID, taskID, index, "op", {})
        await store.finishOperation(contextID, taskID, index, status, {})
    await store.finishTask(taskID, "completed", 3)
    otherTaskID = str(uuid4())
    await store.createTask(contextID, otherTaskID)
    await store.beginOperation(contextID, otherTaskID, 1, "pending", {})
    restarted = ContextStore(Database(str(path), "RestartedContextStore"))
    await restarted.initialize()
    assert [row["status"] for row in await restarted.readRecords(contextID)] == [
        "done", "expired", "failed", "skipped", "uncertain",
    ]
    tasks = await queryRows(db, "SELECT status FROM tasks ORDER BY rowid")
    assert [row["status"] for row in tasks] == ["completed", "interrupted"]
    nextTask = str(uuid4())
    await restarted.createTask(contextID, nextTask)
    await restarted.beginOperation(contextID, nextTask, 1, "new", {})
    await restarted.initialize()
    assert (await restarted.readRecords(contextID))[-1]["status"] == "executing"


async def test_InterruptedTaskPreservesSubmittedAndMarksExecuting(storeEnv):
    store, db, _ = storeEnv
    contextID, taskID = await newTask(store)
    await store.beginOperation(contextID, taskID, 1, "send", {})
    await store.finishOperation(contextID, taskID, 1, "submitted", {"reviewID": 3})
    await store.beginOperation(contextID, taskID, 2, "tool", {})
    await store.beginOperation(contextID, taskID, 3, "tool", {}, status="skipped")
    await store.finishTask(taskID, "interrupted", 1)
    assert [row["status"] for row in await store.readRecords(contextID)] == [
        "submitted", "uncertain", "skipped",
    ]
    assert (await queryRows(db, "SELECT status FROM tasks"))[0]["status"] == "interrupted"


async def test_ForkSnapshotSurvivesParentChangesAndDeletion(storeEnv):
    store, db, _ = storeEnv
    contextID, taskID = await newTask(store, shared=True)
    await store.beginOperation(contextID, taskID, 1, "first", {"x": 1})
    await store.finishOperation(contextID, taskID, 1, "done", {"answer": 2})
    await store.beginOperation(contextID, taskID, 2, "second", {})
    forkID = await store.forkContext(contextID, taskID, 1)
    childRecords = await store.readRecords(forkID)
    assert len(childRecords) == 1
    assert childRecords[0]["taskID"] == taskID
    assert childRecords[0]["content"] == (await store.readRecords(contextID))[0]["content"]
    assert childRecords[0]["contextID"] == forkID
    await store.finishOperation(contextID, taskID, 2, "done", {})
    await store.finishTask(taskID, "completed", 1)
    await store.deleteContext(contextID)
    assert await store.readRecords(forkID) == childRecords
    assert await queryRows(db, "SELECT * FROM currentContexts") == []
    assert await queryRows(db, "SELECT * FROM tasks") == []
    childTask = str(uuid4())
    await store.createTask(forkID, childTask)
    await store.beginOperation(forkID, childTask, 1, "child", {})
    assert [row["position"] for row in await store.readRecords(forkID)] == [1, 2]


async def test_ForkExecutingSnapshotRemainsIndependent(storeEnv):
    store, _, _ = storeEnv
    contextID, taskID = await newTask(store)
    await store.beginOperation(contextID, taskID, 1, "tool", {})
    childID = await store.forkContext(contextID, taskID, 1)
    await store.finishTask(taskID, "interrupted", 0)
    assert (await store.readRecords(childID))[0]["status"] == "executing"
    await store.deleteContext(contextID)
    assert (await store.readRecords(childID))[0]["status"] == "executing"


async def test_ChatSyncStartsAtZeroAndAdvancesMonotonically(storeEnv):
    """接入位置默认 0（未接入）；推进单调只进不退，未知上下文拒绝推进"""
    store, _, _ = storeEnv
    contextID = await store.createContext("-100")
    assert await store.readChatSyncID(contextID) == 0

    assert await store.advanceChatSync(contextID, 5) is True
    assert await store.readChatSyncID(contextID) == 5
    # 更小的位置不回退；同值推进是幂等无害写
    assert await store.advanceChatSync(contextID, 3) is True
    assert await store.readChatSyncID(contextID) == 5
    assert await store.advanceChatSync(contextID, 5) is True
    assert await store.readChatSyncID(contextID) == 5

    assert await store.advanceChatSync("missing-context", 1) is False


@pytest.mark.parametrize("badPosition", [-1, 1.5, "3", None])
async def test_AdvanceChatSyncRejectsInvalidPositionsWithoutPausing(storeEnv, badPosition):
    store, _, _ = storeEnv
    contextID = await store.createContext("-100")
    with pytest.raises(ContextStorageError):
        await store.advanceChatSync(contextID, badPosition)
    store.requireWritable()


async def test_ForkInheritsChatSyncPosition(storeEnv):
    """分叉继承父上下文的接入位置——父任务已补入过的消息不重补"""
    store, _, _ = storeEnv
    contextID, taskID = await newTask(store)
    await store.beginOperation(contextID, taskID, 1, "first", {})
    await store.finishOperation(contextID, taskID, 1, "done", {})
    assert await store.advanceChatSync(contextID, 12) is True

    forkID = await store.forkContext(contextID, taskID, 1)
    assert await store.readChatSyncID(forkID) == 12
    # 分叉后父上下文再推进不影响子上下文
    assert await store.advanceChatSync(contextID, 30) is True
    assert await store.readChatSyncID(forkID) == 12


async def test_CreateTaskStoresRequestMetadataEncrypted(storeEnv):
    """请求记录随任务创建写入加密 metadata 列；无 metadata 时仍写空对象"""
    import json

    store, db, path = storeEnv
    contextID = await store.createContext("-100")
    await store.createTask(contextID, "t-with", metadata={
        "chatID": "-100", "request": "保密请求正文甲乙丙", "at": 1769000000.0,
    })
    await store.createTask(contextID, "t-without")

    rows = {row["taskID"]: row for row in await queryRows(db, "SELECT * FROM tasks")}
    assert isinstance(rows["t-with"]["metadata"], bytes)
    assert "保密请求正文甲乙丙".encode() not in rows["t-with"]["metadata"]
    for source in path.parent.glob("contexts.db*"):
        assert "保密请求正文甲乙丙".encode() not in source.read_bytes()

    # 解密往返：请求记录可还原（当前无读取方，这里锁住写入格式）
    from utils.core.crypto import decryptText
    restored = json.loads(decryptText(rows["t-with"]["metadata"]))
    assert restored["request"] == "保密请求正文甲乙丙"
    assert json.loads(decryptText(rows["t-without"]["metadata"])) == {}


async def test_InitializeMigratesLegacyContextsWithoutChatSyncID(tmp_path, monkeypatch):
    """旧库 contexts 表没有 chatSyncID 列：初始化补列，默认 0，原行保留"""
    monkeypatch.setattr(crypto, "_fernetCache", Fernet(Fernet.generate_key()))
    monkeypatch.setattr("utils.core.database.getResourceManager", lambda: MagicMock())
    path = tmp_path / "legacy.db"
    with sqlite3.connect(path) as conn:
        conn.execute("""CREATE TABLE contexts (
            contextID TEXT PRIMARY KEY,
            chatID TEXT NOT NULL,
            parentContextID TEXT,
            parentPosition INTEGER,
            lastActivity REAL NOT NULL
        )""")
        conn.execute(
            "INSERT INTO contexts VALUES ('legacy-ctx', '-100', NULL, NULL, 100.0)",
        )
        conn.commit()

    store = ContextStore(Database(str(path), "LegacyContextStore"))
    await store.initialize()

    assert await store.readChatSyncID("legacy-ctx") == 0
    assert await store.advanceChatSync("legacy-ctx", 4) is True
    assert await store.readChatSyncID("legacy-ctx") == 4


@pytest.mark.parametrize("operationIndex", [0, -1, 1, 100, True, "1"])
async def test_ForkRejectsInvalidOrUnknownOperationWithoutPausing(storeEnv, operationIndex):
    """非法序号与不存在的操作（含空上下文）都拒绝，存储不进入暂停态"""
    store, _, _ = storeEnv
    contextID = await store.createContext("chat")
    with pytest.raises(ContextStorageError):
        await store.forkContext(contextID, "any-task", operationIndex)
    store.requireWritable()


async def test_HasOperationReportsExistence(storeEnv):
    """按任务与操作序号查存在性（审核分叉重试前预检用）；被压缩清理后返回 False"""
    store, _, _ = storeEnv
    contextID, taskID = await newTask(store)
    await store.beginOperation(contextID, taskID, 1, "first", {})
    await store.finishOperation(contextID, taskID, 1, "done", {})

    assert await store.hasOperation(contextID, taskID, 1) is True
    # 任务里没有这个序号
    assert await store.hasOperation(contextID, taskID, 2) is False
    # 别的任务的序号不算命中
    assert await store.hasOperation(contextID, str(uuid4()), 1) is False


async def _finishWithMaterial(store, contextID, taskID, index, text):
    """写入并完成一条带材料的结果：开头作预览，全文作材料。"""
    await store.beginOperation(contextID, taskID, index, "tool", {})
    await store.finishOperation(contextID, taskID, index, "done", {
        "modelText": text[:10], "display": "", "material": text, "materialChars": len(text),
    })


async def test_MaterialRoundTripsEncryptedAndReadableByIdentity(storeEnv):
    """材料随结果落盘为密文；readMaterial 按任务与序号取回全文与长度"""
    store, db, path = storeEnv
    contextID, taskID = await newTask(store)
    material = "材料私密正文" * 50
    await _finishWithMaterial(store, contextID, taskID, 1, material)

    record = (await store.readRecords(contextID))[0]
    assert record["content"]["result"]["material"] == material
    assert await store.readMaterial(contextID, taskID, 1) == {"material": material, "materialChars": len(material)}
    raw = (await queryRows(db, "SELECT content FROM records"))[0]["content"]
    assert isinstance(raw, bytes)
    for source in path.parent.glob("contexts.db*"):
        assert "材料私密正文".encode() not in source.read_bytes()


async def test_ReadMaterialDistinguishesMissingShortAndMaterialRows(storeEnv):
    """行不存在返回 None；没有材料的行返回空字典；材料相关的键原样带出"""
    store, _, _ = storeEnv
    contextID, taskID = await newTask(store)
    await store.beginOperation(contextID, taskID, 1, "short", {})
    await store.finishOperation(contextID, taskID, 1, "done", {"modelText": "ok", "display": ""})
    await _finishWithMaterial(store, contextID, taskID, 2, "x" * 20)
    await store.beginOperation(contextID, taskID, 3, "executing", {})

    assert await store.readMaterial(contextID, taskID, 1) == {}
    assert (await store.readMaterial(contextID, taskID, 2))["material"] == "x" * 20
    assert await store.readMaterial(contextID, taskID, 3) == {}, "还没写入结果的行没有材料"
    assert await store.readMaterial(contextID, taskID, 4) is None
    assert await store.readMaterial(contextID, str(uuid4()), 2) is None, "别的任务的同序号不算命中"


async def test_MaterialCapReleasesOldestFirstAndKeepsFresh(storeEnv, monkeypatch):
    """总量超上限：从最早的材料释放并留下原字数；刚写入的行不释放；已释放的不再计"""
    store, _, _ = storeEnv
    monkeypatch.setattr(storeModule, "LLM_MATERIAL_MAX_TOTAL_CHARS", 250)
    contextID, taskID = await newTask(store)
    await _finishWithMaterial(store, contextID, taskID, 1, "甲" * 100)
    await _finishWithMaterial(store, contextID, taskID, 2, "乙" * 100)
    # 第三条写入后总量 300 > 250：最早的一条被释放，剩两条共 200
    await _finishWithMaterial(store, contextID, taskID, 3, "丙" * 100)

    released = {"materialChars": 100, "materialReleased": 100}
    assert await store.readMaterial(contextID, taskID, 1) == released
    assert (await store.readMaterial(contextID, taskID, 2))["material"] == "乙" * 100
    assert (await store.readMaterial(contextID, taskID, 3))["material"] == "丙" * 100
    # 释放只动材料：预览仍可读，行里留下释放标记
    oldest = (await store.readRecords(contextID))[0]
    assert oldest["content"]["result"] == {
        "modelText": "甲" * 10, "display": "", "materialChars": 100, "materialReleased": 100,
    }
    # 第四条写入：总量 300 > 250，再释放最早的乙；甲已释放，不会被重复计
    await _finishWithMaterial(store, contextID, taskID, 4, "丁" * 100)
    assert await store.readMaterial(contextID, taskID, 1) == released
    assert await store.readMaterial(contextID, taskID, 2) == released
    assert (await store.readMaterial(contextID, taskID, 3))["material"] == "丙" * 100
    assert (await store.readMaterial(contextID, taskID, 4))["material"] == "丁" * 100


async def test_SingleOversizedMaterialIsNotReleasedOnItsOwnWrite(storeEnv, monkeypatch):
    """单条材料自身超上限：写入时不动它，下一条材料进来时它作为最早的被释放"""
    store, _, _ = storeEnv
    monkeypatch.setattr(storeModule, "LLM_MATERIAL_MAX_TOTAL_CHARS", 100)
    contextID, taskID = await newTask(store)
    await _finishWithMaterial(store, contextID, taskID, 1, "戊" * 300)
    assert (await store.readMaterial(contextID, taskID, 1))["material"] == "戊" * 300

    await _finishWithMaterial(store, contextID, taskID, 2, "己" * 80)

    assert (await store.readMaterial(contextID, taskID, 1))["materialReleased"] == 300
    assert (await store.readMaterial(contextID, taskID, 2))["material"] == "己" * 80


async def test_MaterialCapAtExactLimitReleasesNothing(storeEnv, monkeypatch):
    """总量恰好等于上限不算超出：一条都不释放"""
    store, _, _ = storeEnv
    monkeypatch.setattr(storeModule, "LLM_MATERIAL_MAX_TOTAL_CHARS", 200)
    contextID, taskID = await newTask(store)
    await _finishWithMaterial(store, contextID, taskID, 1, "甲" * 100)
    await _finishWithMaterial(store, contextID, taskID, 2, "乙" * 100)

    assert (await store.readMaterial(contextID, taskID, 1))["material"] == "甲" * 100
    assert (await store.readMaterial(contextID, taskID, 2))["material"] == "乙" * 100


async def test_MaterialCapReleasesSeveralOldestInOneWrite(storeEnv, monkeypatch):
    """一次写入超出的量不止一条：从最早连续释放，直到总量回到上限内"""
    store, _, _ = storeEnv
    monkeypatch.setattr(storeModule, "LLM_MATERIAL_MAX_TOTAL_CHARS", 100)
    contextID, taskID = await newTask(store)
    await _finishWithMaterial(store, contextID, taskID, 1, "甲" * 10)
    await _finishWithMaterial(store, contextID, taskID, 2, "乙" * 90)
    # 第三条 50 字进来后总量 150 > 100：先释放甲（剩 140，仍超）再释放乙（剩 50）
    await _finishWithMaterial(store, contextID, taskID, 3, "丙" * 50)

    released = {"materialChars": 90, "materialReleased": 90}
    assert (await store.readMaterial(contextID, taskID, 1))["materialReleased"] == 10
    assert await store.readMaterial(contextID, taskID, 2) == released
    assert (await store.readMaterial(contextID, taskID, 3))["material"] == "丙" * 50


async def test_MaterialCapSkipsRowThatCannotBeDecoded(storeEnv, monkeypatch):
    """解不开的旧行跳过：不计数、不释放，也不拖垮这次写入（同 latestPreviews 的兜底）"""
    store, db, _ = storeEnv
    monkeypatch.setattr(storeModule, "LLM_MATERIAL_MAX_TOTAL_CHARS", 100)
    contextID, taskID = await newTask(store)
    await _finishWithMaterial(store, contextID, taskID, 1, "甲" * 10)
    await db.run(lambda conn: conn.execute(
        "UPDATE records SET content=? WHERE contextID=? AND position=1",
        (b"not-a-fernet-blob", contextID),
    ))

    await _finishWithMaterial(store, contextID, taskID, 2, "乙" * 90)

    assert (await store.readMaterial(contextID, taskID, 2))["material"] == "乙" * 90


async def test_MaterialFollowsCompactAndForkLifecycle(storeEnv):
    """压缩删掉的前段行材料随之消失；分叉复制的行里材料可按原任务身份读取"""
    store, _, _ = storeEnv
    contextID, taskID = await newTask(store, shared=True)
    await _finishWithMaterial(store, contextID, taskID, 1, "一" * 30)
    await _finishWithMaterial(store, contextID, taskID, 2, "二" * 30)
    forkID = await store.forkContext(contextID, taskID, 2)
    assert (await store.readMaterial(forkID, taskID, 1))["material"] == "一" * 30

    await store.compactContext(contextID, taskID, 3, 2, "摘要")

    assert await store.readMaterial(contextID, taskID, 1) is None
    assert (await store.readMaterial(contextID, taskID, 2))["material"] == "二" * 30


async def test_DeleteRunningTaskIsRejectedWithoutPausing(storeEnv):
    store, _, _ = storeEnv
    contextID, taskID = await newTask(store)
    with pytest.raises(ContextStorageError):
        await store.deleteContext(contextID)
    store.requireWritable()
    await store.finishTask(taskID, "failed", 0)
    await store.deleteContext(contextID)
    with pytest.raises(ContextStorageError):
        await store.readRecords(contextID)


async def test_DuplicateWritesAndWrongIdentityLeaveOriginalRecords(storeEnv):
    store, _, _ = storeEnv
    contextID, taskID = await newTask(store)
    otherID = await store.createContext("other")
    with pytest.raises(ContextStorageError):
        await store.createTask(contextID, taskID)
    with pytest.raises(ContextStorageError):
        await store.beginOperation(otherID, taskID, 1, "wrong", {})
    await store.beginOperation(contextID, taskID, 1, "correct", {})
    with pytest.raises(ContextStorageError):
        await store.beginOperation(contextID, taskID, 1, "duplicate", {})
    with pytest.raises(ContextStorageError):
        await store.finishOperation(otherID, taskID, 1, "done", {})
    await store.finishOperation(contextID, taskID, 1, "done", {"answer": 1})
    with pytest.raises(ContextStorageError):
        await store.finishOperation(contextID, taskID, 1, "failed", {"answer": 2})
    await store.finishTask(taskID, "completed", 1)
    with pytest.raises(ContextStorageError):
        await store.finishTask(taskID, "failed", 9)
    with pytest.raises(ContextStorageError):
        await store.beginOperation(contextID, taskID, 2, "late", {})
    store.requireWritable()
    assert (await store.readRecords(contextID))[0]["content"]["result"] == {"answer": 1}


@pytest.mark.parametrize("badContent", [b"broken token", "wrong type", None])
async def test_CorruptCiphertextRaisesExplicitError(storeEnv, badContent):
    store, db, _ = storeEnv
    contextID, taskID = await newTask(store)
    await store.beginOperation(contextID, taskID, 1, "tool", {})
    if badContent is None:
        badContent = crypto.encryptText(json.dumps(["not an object"]))
    await db.run(lambda conn: conn.execute("UPDATE records SET content=?", (badContent,)))
    with pytest.raises(ContextStorageError):
        await store.readRecords(contextID)
    with pytest.raises(ContextStorageError):
        await store.forkContext(contextID, taskID, 1)
    assert len(await queryRows(db, "SELECT * FROM contexts")) == 1


async def test_MissingContextWithOrphanRecordsRaises(storeEnv):
    store, db, _ = storeEnv
    contextID, taskID = await newTask(store)
    await store.beginOperation(contextID, taskID, 1, "tool", {})
    # 模拟历史损坏库：直接连接默认关闭外键，留下无所属上下文的记录。
    await db.run(lambda conn: conn.execute("DELETE FROM contexts WHERE contextID=?", (contextID,)))
    with pytest.raises(ContextStorageError):
        await store.readRecords(contextID)
    assert await queryRows(db, "SELECT * FROM records")


async def test_WriteFailurePausesNewWorkButAcceptsInflightResults(storeEnv, monkeypatch):
    store, db, _ = storeEnv
    contextID, taskID = await newTask(store)
    await store.beginOperation(contextID, taskID, 1, "tool", {})
    originalRun = db.run

    async def failRun(callback):
        raise sqlite3.OperationalError("disk full")

    monkeypatch.setattr(db, "run", failRun)
    with pytest.raises(ContextStorageError):
        await store.beginOperation(contextID, taskID, 2, "tool", {})
    with pytest.raises(ContextStorageError):
        store.requireWritable()
    with pytest.raises(ContextStorageError):
        await store.checkWritable()
    monkeypatch.setattr(db, "run", originalRun)
    with pytest.raises(ContextStorageError):
        await store.createTask(contextID, str(uuid4()))
    with pytest.raises(ContextStorageError):
        await store.beginOperation(contextID, taskID, 2, "tool", {})
    await store.finishOperation(contextID, taskID, 1, "done", {"realResult": "done"})
    await store.finishTask(taskID, "completed", 1)
    with pytest.raises(ContextStorageError):
        store.requireWritable()
    await store.checkWritable()
    store.requireWritable()
    assert (await queryRows(db, "SELECT probe FROM storageHealth"))[0]["probe"] == 1
    assert (await store.readRecords(contextID))[0]["status"] == "done"


async def test_FailedResultWriteRemainsExecutingAfterHealthProbe(storeEnv, monkeypatch):
    store, db, _ = storeEnv
    contextID, taskID = await newTask(store)
    await store.beginOperation(contextID, taskID, 1, "tool", {})
    originalRun = db.run
    monkeypatch.setattr(db, "run", AsyncMock(side_effect=sqlite3.OperationalError("failure")))
    with pytest.raises(ContextStorageError):
        await store.finishOperation(contextID, taskID, 1, "done", {"sent": True})
    monkeypatch.setattr(db, "run", originalRun)
    await store.checkWritable()
    assert (await store.readRecords(contextID))[0]["status"] == "executing"


async def test_TransactionRollsBackPartialMutation(storeEnv, monkeypatch):
    store, db, _ = storeEnv
    contextID, taskID = await newTask(store)

    def failTouch(conn, contextID):
        raise sqlite3.OperationalError("transaction fault")

    monkeypatch.setattr(store, "_touch", failTouch)
    with pytest.raises(ContextStorageError):
        await store.beginOperation(contextID, taskID, 1, "tool", {})
    assert await queryRows(db, "SELECT * FROM records") == []


@pytest.mark.parametrize("failAfterRelease", [False, True])
async def test_CancelledWriteWaitsForThreadBeforeReleasingLock(storeEnv, monkeypatch, failAfterRelease):
    store, db, _ = storeEnv
    contextID, taskID = await newTask(store)
    started = asyncio.Event()
    release = threading.Event()
    eventLoop = asyncio.get_running_loop()
    originalRun = db.run

    async def delayedRun(callback):
        def delayed(conn):
            eventLoop.call_soon_threadsafe(started.set)
            if not release.wait(5):
                raise RuntimeError("test release timed out")
            result = callback(conn)
            if failAfterRelease:
                raise sqlite3.OperationalError("late failure")
            return result

        return await originalRun(delayed)

    monkeypatch.setattr(db, "run", delayedRun)
    pending = asyncio.create_task(store.beginOperation(contextID, taskID, 1, "tool", {}))
    try:
        await asyncio.wait_for(started.wait(), 2)
        pending.cancel()
        await asyncio.sleep(0)
        pending.cancel()
        await asyncio.sleep(0)
        assert not pending.done()
        assert store._lock.locked()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(pending, 2)
    assert not store._lock.locked()
    monkeypatch.setattr(db, "run", originalRun)
    records = await store.readRecords(contextID)
    if failAfterRelease:
        assert records == []
        with pytest.raises(ContextStorageError):
            store.requireWritable()
    else:
        assert records[0]["status"] == "executing"
        store.requireWritable()


async def test_InitializeFailureIsExplicitAndRetryRecovers(storeEnv, monkeypatch):
    _, db, _ = storeEnv
    fresh = ContextStore(db)
    originalRun = db.run
    monkeypatch.setattr(db, "run", AsyncMock(side_effect=sqlite3.OperationalError("unavailable")))
    with pytest.raises(ContextStorageError):
        await fresh.initialize()
    with pytest.raises(ContextStorageError):
        fresh.requireWritable()
    with pytest.raises(ContextStorageError):
        await fresh.createContext("chat")
    monkeypatch.setattr(db, "run", originalRun)
    await fresh.initialize()
    fresh.requireWritable()


@pytest.mark.parametrize("status", ["unknown", "done", "running"])
async def test_InvalidTaskStatusIsRejectedWithoutPausing(storeEnv, status):
    store, _, _ = storeEnv
    _, taskID = await newTask(store)
    with pytest.raises(ContextStorageError):
        await store.finishTask(taskID, status, 0)
    store.requireWritable()


async def test_ForkResolvesIdentityAsQueryKey(storeEnv):
    """分叉点按操作身份解析：身份不存在时拒绝，同一身份可重复分叉出不同子上下文。"""
    store, _, _ = storeEnv
    contextID, taskID = await newTask(store)
    await store.beginOperation(contextID, taskID, 1, "first", {})

    # 任务里没有这个序号；别的任务的身份也不算命中
    with pytest.raises(ContextStorageError):
        await store.forkContext(contextID, taskID, 2)
    with pytest.raises(ContextStorageError):
        await store.forkContext(contextID, str(uuid4()), 1)
    store.requireWritable()

    childID = await store.forkContext(contextID, taskID, 1)
    assert len(await store.readRecords(childID)) == 1
    assert await store.forkContext(contextID, taskID, 1) != childID


async def test_CompactReplacesPrefixWithCompactRow(storeEnv):
    store, db, path = storeEnv
    contextID, taskID = await newTask(store)
    for index in (1, 2, 3):
        await store.beginOperation(contextID, taskID, index, "op", {"n": index})
        await store.finishOperation(contextID, taskID, index, "done", {"answer": index})
    before = await store.readRecords(contextID)

    await store.compactContext(contextID, taskID, 4, 2, "摘要保密正文")

    records = await store.readRecords(contextID)
    assert [row["position"] for row in records] == [1, 2, 3]
    compactRow = records[0]
    assert compactRow["taskID"] == taskID
    assert compactRow["operationIndex"] == 4
    assert compactRow["kind"] == "operation"
    assert compactRow["status"] == "done"
    assert compactRow["content"] == {
        "name": "compact", "args": {},
        "result": {"modelText": "摘要保密正文", "display": ""},
    }
    # 保留行 operationIndex 不重排，加密 blob 直接复制（内容与压缩前逐字节一致）
    assert [(row["operationIndex"], row["content"]) for row in records[1:]] == [
        (2, before[1]["content"]),
        (3, before[2]["content"]),
    ]
    # 被压缩掉的操作不再能定位（分叉重试预检时返回 False）；压缩操作
    # 可按身份定位，与普通操作一致
    assert await store.hasOperation(contextID, taskID, 1) is False
    assert await store.hasOperation(contextID, taskID, 2) is True
    assert await store.hasOperation(contextID, taskID, 4) is True
    # 分叉照常可用：从压缩行之后分叉，子上下文继承压缩行
    forkID = await store.forkContext(contextID, taskID, 2)
    assert [row["position"] for row in await store.readRecords(forkID)] == [1, 2]
    # 新操作接续压缩行序号之后（压缩行与普通行共用唯一键空间）
    await store.beginOperation(contextID, taskID, 5, "next", {})
    assert [row["position"] for row in await store.readRecords(contextID)] == [1, 2, 3, 4]
    # 二次压缩：前段只剩压缩行仍算有前段，新序号不与已占序号冲突
    await store.compactContext(contextID, taskID, 6, 2, "二次摘要")
    assert len(await store.readRecords(contextID)) == 4
    # 摘要正文落盘为密文
    for source in path.parent.glob("contexts.db*"):
        assert "摘要保密正文".encode() not in source.read_bytes()


@pytest.mark.parametrize("taskOverride, operationIndex, keepFrom, summaryText", [
    ("", 9, 1, "x"),          # 没有前段
    ("", 9, 2, "x"),          # 没有尾部（唯一一条被划进前段）
    ("", 9, 100, "x"),        # 保留位置越界
    ("", 9, "2", "x"),        # 保留位置类型错
    ("", 9, True, "x"),       # bool 不算整数
    ("", 9, 2, ""),           # 摘要正文为空
    ("", 9, 2, None),         # 摘要正文类型错
    ("", 0, 2, "x"),          # 操作序号非正整数
    ("", "9", 2, "x"),        # 操作序号类型错
    ("", 1, 2, "x"),          # 操作序号已被同任务操作占用
    ("other-task", 9, 2, "x"),   # 任务不属于本上下文
])
async def test_CompactRejectsInvalidInputsWithoutPausing(
    storeEnv, taskOverride, operationIndex, keepFrom, summaryText,
):
    store, _, _ = storeEnv
    contextID, taskID = await newTask(store)
    await store.beginOperation(contextID, taskID, 1, "only", {})
    with pytest.raises(ContextStorageError):
        await store.compactContext(
            contextID, taskOverride or taskID, operationIndex, keepFrom, summaryText,
        )
    store.requireWritable()
    assert len(await store.readRecords(contextID)) == 1


async def test_CompactRejectsFinishedTaskWithoutPausing(storeEnv):
    """压缩要求任务仍在运行：已结束的任务不接收压缩。"""
    store, _, _ = storeEnv
    contextID, taskID = await newTask(store)
    await store.beginOperation(contextID, taskID, 1, "only", {})
    await store.finishTask(taskID, "completed", 1)

    with pytest.raises(ContextStorageError):
        await store.compactContext(contextID, taskID, 9, 2, "x")
    store.requireWritable()
    assert len(await store.readRecords(contextID)) == 1


async def test_ListContextsReturnsAggregatesAndCurrentMark(storeEnv):
    """列表带当前指向标记与记录 / 任务计数（含运行中），独立上下文无标记。"""
    store, _, _ = storeEnv
    assert await store.listContexts() == []

    contextID, taskID = await newTask(store)
    otherID = await store.createContext("-200", shared=True)
    await store.beginOperation(contextID, taskID, 1, "message", {"text": "a"})
    await store.beginOperation(contextID, taskID, 2, "message", {"text": "b"})
    secondTask = str(uuid4())
    await store.createTask(contextID, secondTask)

    rows = {row["chatID"]: row for row in await store.listContexts()}
    assert rows["-100"]["isCurrent"] == 0
    assert rows["-100"]["recordCount"] == 2
    assert rows["-100"]["taskCount"] == 2
    assert rows["-100"]["runningCount"] == 2
    assert rows["-200"]["isCurrent"] == 1
    assert rows["-200"]["recordCount"] == 0
    assert rows["-200"]["runningCount"] == 0
    assert rows["-200"]["contextID"] == otherID


async def test_ContextInfoListsTasksAndReportsMissing(storeEnv):
    """详情返回上下文元信息与按创建排序的任务；不存在的上下文明确报告。"""
    store, _, _ = storeEnv
    contextID, taskID = await newTask(store)
    await store.finishTask(taskID, "completed", 5)

    info = await store.contextInfo(contextID)
    assert info["context"]["chatID"] == "-100"
    assert info["context"]["contextID"] == contextID
    assert [task["status"] for task in info["tasks"]] == ["completed"]
    assert info["tasks"][0]["modelCalls"] == 5
    assert "metadata" not in info["tasks"][0]

    with pytest.raises(ContextStorageError):
        await store.contextInfo("missing")


async def test_LatestPreviewsReturnsLastRecordPerContext(storeEnv):
    """预览批量取每个上下文最后一条记录；没有记录的上下文不出现。"""
    store, db, _ = storeEnv
    contextID, taskID = await newTask(store)
    emptyID = await store.createContext("-300")

    await store.beginOperation(contextID, taskID, 1, "message", {"text": "第一条"})
    await store.finishOperation(contextID, taskID, 1, "done", {"modelText": "一结果"})
    await store.beginOperation(contextID, taskID, 2, "message", {"text": "第二条"})

    previews = await store.latestPreviews([contextID, emptyID, "missing"])
    assert list(previews) == [contextID]
    assert previews[contextID]["name"] == "message"
    assert previews[contextID]["args"] == {"text": "第二条"}
    assert "result" not in previews[contextID]


async def test_LatestPreviewsSkipsCorruptedRow(storeEnv):
    """个别内容损坏的行被跳过，不拖垮整次预览。"""
    store, db, _ = storeEnv
    contextID, taskID = await newTask(store)
    await store.beginOperation(contextID, taskID, 1, "message", {"text": "正文"})

    await db.run(lambda conn: conn.execute(
        "UPDATE records SET content=? WHERE contextID=? AND position=1",
        (b"not-a-fernet-blob", contextID),
    ))

    assert await store.latestPreviews([contextID]) == {}


async def test_DeleteStaleContextsRemovesIdleAndKeepsActiveOrRunning(storeEnv):
    """闲置超期的上下文连同当前指向删除；活跃与运行中的保留（同事务比对期限）。"""
    store, db, _ = storeEnv
    stale = time.time() - 30 * 86400
    idleID, idleTask = await newTask(store)
    await store.finishTask(idleTask, "completed", 1)
    sharedID = await store.createContext("-100", shared=True)
    runningID, _ = await newTask(store)
    for contextID in (idleID, sharedID, runningID):
        await db.run(lambda conn, cid=contextID: conn.execute(
            "UPDATE contexts SET lastActivity=? WHERE contextID=?", (stale, cid),
        ))

    removed = await store.deleteStaleContexts(21 * 86400)

    assert set(removed) == {idleID, sharedID}
    assert {row["contextID"] for row in await store.listContexts()} == {runningID}
    assert await queryRows(db, "SELECT chatID FROM currentContexts") == []


async def test_DeleteStaleContextsKeepsRecentWithoutRunningProtection(storeEnv):
    """lastActivity 在期限内的上下文即使没有任务也保留——保留依据是活跃而非任务。"""
    store, _, _ = storeEnv
    freshID = await store.createContext("-100")

    assert await store.deleteStaleContexts(21 * 86400) == []
    assert [row["contextID"] for row in await store.listContexts()] == [freshID]


async def test_DeleteContextsByChatRemovesAllAndRejectsRunning(storeEnv):
    """按聊天清理走删除路径清掉该聊天全部上下文；该聊天有运行中任务时拒绝。"""
    store, db, _ = storeEnv
    firstID, firstTask = await newTask(store)
    await store.finishTask(firstTask, "completed", 1)
    sharedID = await store.createContext("-100", shared=True)
    otherID = await store.createContext("-999")

    removed = await store.deleteContextsByChat("-100")

    assert set(removed) == {firstID, sharedID}
    assert [row["contextID"] for row in await store.listContexts()] == [otherID]

    runningID, _ = await newTask(store)
    with pytest.raises(ContextStorageError):
        await store.deleteContextsByChat("-100")
    assert {row["contextID"] for row in await store.listContexts()} == {otherID, runningID}


async def test_AppendReceiptAttachesFactWithoutTouchingStatus(storeEnv):
    """回执作为追加事实写进记录内容；送审状态不被改写。"""
    store, _, _ = storeEnv
    contextID, taskID = await newTask(store)
    await store.beginOperation(contextID, taskID, 1, "message", {"text": "初稿"})
    await store.finishOperation(contextID, taskID, 1, "submitted", {"modelText": "", "display": ""})

    assert await store.appendReceipt(
        contextID, taskID, 1, {"outcome": "sent", "text": "实际正文", "at": 1.0},
    ) is True

    records = await store.readRecords(contextID)
    assert records[0]["content"]["receipt"]["text"] == "实际正文"
    assert records[0]["status"] == "submitted"


async def test_AppendReceiptReportsMissingRecord(storeEnv):
    """目标记录不存在（已清理或压缩）时返回 False，不抛异常。"""
    store, _, _ = storeEnv
    contextID, taskID = await newTask(store)

    assert await store.appendReceipt(contextID, taskID, 1, {"outcome": "cancelled"}) is False
