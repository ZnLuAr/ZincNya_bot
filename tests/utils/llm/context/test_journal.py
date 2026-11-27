"""验证操作日志的持久化内容、记忆正文过滤和跳过状态转换（utils/llm/context/journal.py）。"""

import pytest

from utils.llm.operation.types import Operation, OperationRecord, OperationResult, OperationStatus




@pytest.mark.parametrize("action", ["add", "update", "delete"])
async def test_memoryBodyIsFilteredBeforeFirstSave(journalEnv, action):
    """首次提交即只留定位字段，不能等保存结果时才删除记忆正文。"""
    journal, store, db = journalEnv
    references = {"action": action, "scope_type": "user", "scope_id": "42", "memory_id": 7}
    args = {**references, "content": "私密记忆正文", "reason": "私密变更理由"}
    operation = Operation(index=1, name="memory_action", args=args)

    await journal.beforeOperation(operation)

    records = await store.readRecords(journal.contextID)
    assert len(records) == 1
    assert records[0]["status"] == "executing"
    assert records[0]["content"] == {"name": "memory_action", "args": references}
    # 过滤持久化副本，当前任务的完整参数仍可交给能力处理器。
    assert operation.args == args
    assert operation.args["content"] == "私密记忆正文"
    raw = await db.run(lambda conn: conn.execute("SELECT content FROM records").fetchone()[0])
    assert isinstance(raw, bytes)


@pytest.mark.parametrize("status", [
    OperationStatus.DONE, OperationStatus.SUBMITTED,
    OperationStatus.FAILED, OperationStatus.UNCERTAIN,
])
async def test_memoryResultDoesNotPersistBody(journalEnv, status):
    """记忆操作的模型结果和展示文字均不落盘，实际结果仍保留在内存记录。"""
    journal, store, _ = journalEnv
    operation = Operation(index=1, name="memory_action", args={"action": "add", "content": "记忆正文"})
    result = OperationResult(status=status, modelText="结果包含记忆正文", display="展示包含记忆正文")
    record = OperationRecord(operation=operation, result=result)
    await journal.beforeOperation(operation)

    await journal.afterOperation(record)

    records = await store.readRecords(journal.contextID)
    assert records[0]["status"] == status.value
    assert records[0]["content"] == {"name": "memory_action", "args": {"action": "add"}, "result": {}}
    assert record.result is result
    assert record.result.modelText == "结果包含记忆正文"
    assert record.result.display == "展示包含记忆正文"


async def test_normalOperationPersistsArgsAndResult(journalEnv):
    """普通操作完整保留参数及两种结果文本，更新时不新增记录位置。"""
    journal, store, _ = journalEnv
    operation = Operation(index=1, name="message", args={"text": "你好", "replyTo": 9})
    result = OperationResult(status=OperationStatus.DONE, modelText="已发出", display="消息发送成功")
    await journal.beforeOperation(operation)
    before = (await store.readRecords(journal.contextID))[0]

    await journal.afterOperation(OperationRecord(operation=operation, result=result))

    records = await store.readRecords(journal.contextID)
    assert len(records) == 1
    assert records[0]["position"] == before["position"]
    assert records[0]["status"] == "done"
    assert records[0]["content"] == {
        "name": "message", "args": operation.args,
        "result": {"modelText": "已发出", "display": "消息发送成功"},
    }


@pytest.mark.parametrize("name", ["message", "memory_action"])
@pytest.mark.parametrize("prewritten", [False, True])
async def test_skippedOperationPersistsWithOrWithoutPrewrite(journalEnv, name, prewritten):
    """同批跳过可直接记录；预写后停止则更新原记录，不重复插入或遗留 executing。"""
    journal, store, _ = journalEnv
    args = {"action": "add", "content": "尚未执行的正文"} if name == "memory_action" else {"text": "尚未发送"}
    operation = Operation(index=1, name=name, args=args)
    if prewritten:
        await journal.beforeOperation(operation)
    record = OperationRecord(operation=operation, result=OperationResult(status=OperationStatus.SKIPPED))

    await journal.afterOperation(record)

    records = await store.readRecords(journal.contextID)
    assert len(records) == 1
    saved = records[0]
    assert saved["position"] == 1
    assert saved["operationIndex"] == 1
    assert saved["status"] == "skipped"
    assert saved["content"]["name"] == name
    assert saved["content"]["args"] == ({"action": "add"} if name == "memory_action" else args)
    # 兼容直接插入 skipped 和从 executing 完成的内容形状，两者都没有执行结果正文。
    assert saved["content"].get("result", {}) in ({}, {"modelText": "", "display": ""})
    journal.checkReady()
