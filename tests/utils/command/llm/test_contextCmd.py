"""
tests/utils/command/llm/test_contextCmd.py

llm context 控制台子命令：列表渲染、定位解析、详情展示与 _dispatch 分发。
"""

import asyncio

from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet

from utils.core import crypto
from utils.core.database import Database
from utils.command.llm._dispatch import execute
from utils.command.llm.contextCmd import handleContextCommand, _resolveContextID
from utils.llm.context.store import ContextStore
from utils.llm.operation.types import COMPACT_OPERATION_NAME




@pytest.fixture
async def contextCmdStore(tmp_path, monkeypatch):
    """本目录不在 tests/utils/llm/ 的 conftest 覆盖内，就地建临时存储。"""
    monkeypatch.setattr(crypto, "_fernetCache", Fernet(Fernet.generate_key()))
    monkeypatch.setattr("utils.core.database.getResourceManager", lambda: MagicMock())
    monkeypatch.setattr("utils.llm.context.store.logSystemEvent", AsyncMock())
    store = ContextStore(Database(str(tmp_path / "context.db"), "ContextCmdTest"))
    await store.initialize()
    monkeypatch.setattr("utils.command.llm.contextCmd.getContextStore", lambda: store)
    return store


async def _seedChatContext(store, chatID="-100"):
    """造一个聊天当前指向的上下文：1 个已完成任务 + 1 条完成记录。"""
    contextID = await store.createContext(chatID, shared=True)
    taskID = str(uuid4())
    await store.createTask(contextID, taskID)
    await store.beginOperation(contextID, taskID, 1, "message", {"text": "你好"})
    await store.finishOperation(contextID, taskID, 1, "done", {"modelText": "回复正文"})
    await store.finishTask(taskID, "completed", 3)
    return contextID, taskID




async def test_emptyListPrintsHint(contextCmdStore, capsys):
    await handleContextCommand([], app=None)

    assert "没有任何工作上下文" in capsys.readouterr().out


async def test_listMarksCurrentContextAndCounts(contextCmdStore, capsys):
    contextID, _ = await _seedChatContext(contextCmdStore)
    standaloneID = await contextCmdStore.createContext("-200")

    await handleContextCommand([], app=None)

    out = capsys.readouterr().out
    assert f"* {contextID[:8]}" in out
    assert "chat -100" in out
    assert "记录 1" in out
    assert "任务 1" in out
    assert f"  {standaloneID[:8]}  chat -200" in out  # 独立上下文行首无 *


async def test_listShowsPreviewFromLastRecord(contextCmdStore, capsys):
    """预览行取最后一条记录：message 显示参数正文，无记录的上下文给占位。"""
    contextID, _ = await _seedChatContext(contextCmdStore)
    standaloneID = await contextCmdStore.createContext("-200")

    await handleContextCommand([], app=None)

    out = capsys.readouterr().out
    assert "      你好" in out
    assert f"{standaloneID[:8]}  chat -200" in out
    assert "（无记录）" in out


async def test_listPaginatesWithPageFlag(contextCmdStore, capsys, monkeypatch):
    from utils.command.llm import contextCmd

    monkeypatch.setattr(contextCmd, "_PAGE_SIZE", 2)
    first, _ = await _seedChatContext(contextCmdStore, chatID="-100")
    await asyncio.sleep(0.01)
    second, _ = await _seedChatContext(contextCmdStore, chatID="-200")
    await asyncio.sleep(0.01)
    third, _ = await _seedChatContext(contextCmdStore, chatID="-300")

    # 活跃时间倒序：第 1 页是 third 与 second，第 2 页只剩 first
    await handleContextCommand([], app=None)
    firstPage = capsys.readouterr().out
    assert third[:8] in firstPage and second[:8] in firstPage
    assert first[:8] not in firstPage
    assert "第 1/2 页" in firstPage

    await handleContextCommand(["--page", "2"], app=None)
    secondPage = capsys.readouterr().out
    assert first[:8] in secondPage
    assert third[:8] not in secondPage
    assert "共 3 个上下文，第 2/2 页" in secondPage


async def test_pageFlagOutOfRangeClampsToLastPage(contextCmdStore, capsys, monkeypatch):
    from utils.command.llm import contextCmd

    monkeypatch.setattr(contextCmd, "_PAGE_SIZE", 2)
    first, _ = await _seedChatContext(contextCmdStore, chatID="-100")
    await asyncio.sleep(0.01)
    second, _ = await _seedChatContext(contextCmdStore, chatID="-200")

    await handleContextCommand(["--page", "99"], app=None)

    out = capsys.readouterr().out
    assert first[:8] in out and second[:8] in out  # 越界收到唯一的一页
    assert "翻页" not in out  # 单页时不显示页脚


async def test_pageFlagRejectsInvalidValues(contextCmdStore, capsys):
    await handleContextCommand(["--page"], app=None)
    await handleContextCommand(["--page", "x"], app=None)

    assert capsys.readouterr().out.count("--page 需要一个正整数页码") == 2


async def test_detailByPrefixShowsTasksAndRecords(contextCmdStore, capsys):
    contextID, taskID = await _seedChatContext(contextCmdStore)

    await handleContextCommand(["show", contextID[:8]], app=None)

    out = capsys.readouterr().out
    assert contextID in out
    assert taskID[:8] in out
    assert "已完成" in out
    assert "模型调用 3" in out
    assert "#1 message → 已完成" in out
    assert '{"text": "你好"}' in out
    assert "回复正文" in out


async def test_detailByChatIDResolvesCurrentContext(contextCmdStore, capsys):
    await _seedChatContext(contextCmdStore)

    await handleContextCommand(["show", "-100"], app=None)

    assert "#1 message" in capsys.readouterr().out


async def test_detailWithoutMatchPrintsError(contextCmdStore, capsys):
    await handleContextCommand(["show", "deadbeef"], app=None)

    assert "没有匹配" in capsys.readouterr().out


async def test_showWithoutTokenPrintsSubcommandTable(contextCmdStore, capsys):
    await handleContextCommand(["show"], app=None)

    out = capsys.readouterr().out
    assert "可用的子命令有" in out
    assert "show <id|chatID>" in out


async def test_unknownSubcommandPrintsSubcommandTable(contextCmdStore, capsys):
    await handleContextCommand(["foo"], app=None)

    out = capsys.readouterr().out
    assert "可用的子命令有" in out


async def test_uninitializedStorePrintsHint(capsys, monkeypatch):
    """存储尚未初始化（还没跑过任务）时给可读提示，不向上层抛异常。"""
    from utils.llm.context.store import StorageNotInitialized

    def raiseUninitialized():
        raise StorageNotInitialized("工作上下文存储尚未初始化")

    monkeypatch.setattr("utils.command.llm.contextCmd.getContextStore", raiseUninitialized)

    await handleContextCommand([], app=None)
    await handleContextCommand(["show", "-100"], app=None)

    out = capsys.readouterr().out
    assert out.count("还没有任何工作上下文") == 2


async def test_storageReadFailurePrintsErrorNotHint(capsys, monkeypatch):
    """真正的读写故障显示读取失败，不被误报成「尚未初始化」的空态。"""
    from utils.llm.context.store import ContextStorageError

    def raiseReadFailure():
        raise ContextStorageError("工作上下文读取失败")

    monkeypatch.setattr("utils.command.llm.contextCmd.getContextStore", raiseReadFailure)

    await handleContextCommand([], app=None)
    await handleContextCommand(["show", "-100"], app=None)

    out = capsys.readouterr().out
    assert out.count("❌ 读取失败：") == 2
    assert "还没有任何工作上下文" not in out


async def test_compactRecordRendersSummary(contextCmdStore, capsys):
    contextID, _ = await _seedChatContext(contextCmdStore)
    taskID = str(uuid4())
    await contextCmdStore.createTask(contextID, taskID)
    await contextCmdStore.beginOperation(contextID, taskID, 1, "message", {"text": "旧账"})
    await contextCmdStore.beginOperation(contextID, taskID, 2, "message", {"text": "保留"})
    # 压缩 operationIndex 用任务内全新序号 3；keepFromPosition=3 只保留最后一条
    await contextCmdStore.compactContext(contextID, taskID, 3, 3, "压缩摘要正文")

    await handleContextCommand(["show", contextID[:8]], app=None)

    out = capsys.readouterr().out
    assert f"#1 {COMPACT_OPERATION_NAME}" in out
    assert "摘要：压缩摘要正文" in out
    assert "旧账" not in out
    assert '{"text": "保留"}' in out


def test_resolveAmbiguousPrefixRaises():
    rows = [
        {"chatID": "-1", "contextID": "abcdef12-1", "isCurrent": 0},
        {"chatID": "-2", "contextID": "abcdef12-2", "isCurrent": 0},
    ]
    with pytest.raises(ValueError, match="2 个上下文"):
        _resolveContextID(rows, "abcdef12")


def test_resolvePrefersChatIDMatchOverPrefix():
    rows = [{"chatID": "-100", "contextID": "aaaabbbb-1", "isCurrent": 1}]
    assert _resolveContextID(rows, "-100") == "aaaabbbb-1"


async def test_dispatchRoutesContext(monkeypatch, capsys):
    routed = []

    async def fakeHandler(rest, app):
        routed.append(rest)

    monkeypatch.setattr("utils.command.llm._dispatch.handleContextCommand", fakeHandler)
    await execute(None, ["context"])
    await execute(None, ["context", "show", "-100"])

    assert routed == [[], ["show", "-100"]]
    assert capsys.readouterr().out == ""


async def test_deleteRemovesContext(contextCmdStore, capsys):
    contextID, _ = await _seedChatContext(contextCmdStore)

    await handleContextCommand(["delete", contextID[:8]], app=None)

    out = capsys.readouterr().out
    assert f"已删除工作上下文 {contextID}" in out
    assert await contextCmdStore.listContexts() == []


async def test_deleteByChatIDRemovesCurrentContext(contextCmdStore, capsys):
    contextID, _ = await _seedChatContext(contextCmdStore)

    await handleContextCommand(["delete", "-100"], app=None)

    assert "已删除" in capsys.readouterr().out
    assert await contextCmdStore.listContexts() == []


async def test_deleteRejectsRunningTask(contextCmdStore, capsys):
    contextID, _ = await _seedChatContext(contextCmdStore)
    await contextCmdStore.createTask(contextID, str(uuid4()))

    await handleContextCommand(["delete", "-100"], app=None)

    assert "运行中的任务" in capsys.readouterr().out
    assert len(await contextCmdStore.listContexts()) == 1


async def test_deleteWithoutMatchPrintsError(contextCmdStore, capsys):
    await handleContextCommand(["delete", "deadbeef"], app=None)

    assert "没有匹配" in capsys.readouterr().out


async def test_deleteWithoutTokenPrintsSubcommandTable(contextCmdStore, capsys):
    await handleContextCommand(["delete"], app=None)

    out = capsys.readouterr().out
    assert "可用的子命令有" in out
    assert "delete <id|chatID>" in out


async def test_receiptRendersInDetail(contextCmdStore, capsys):
    contextID, _ = await _seedChatContext(contextCmdStore)
    taskID = str(uuid4())
    await contextCmdStore.createTask(contextID, taskID)
    await contextCmdStore.beginOperation(contextID, taskID, 1, "message", {"text": "初稿"})
    await contextCmdStore.finishOperation(contextID, taskID, 1, "submitted", {"modelText": "", "display": ""})
    await contextCmdStore.appendReceipt(
        contextID, taskID, 1, {"outcome": "sent", "text": "编辑后的正文", "at": 1737000000.0},
    )

    await handleContextCommand(["show", contextID[:8]], app=None)

    out = capsys.readouterr().out
    assert "回执：已发送" in out
    assert "正文：编辑后的正文" in out


async def test_materialStateRendersInDetail(contextCmdStore, capsys):
    """结果过长的记录：控制台只显示开头，并标明全文已保存 / 已释放，不展开全文"""
    contextID, _ = await _seedChatContext(contextCmdStore)
    savedTask, releasedTask = str(uuid4()), str(uuid4())
    for taskID, index, result in (
        (savedTask, 1, {"modelText": "开头" * 10, "display": "", "material": "全" * 5000, "materialChars": 5000}),
        (releasedTask, 1, {"modelText": "开头" * 10, "display": "", "materialChars": 4000, "materialReleased": 4000}),
    ):
        await contextCmdStore.createTask(contextID, taskID)
        await contextCmdStore.beginOperation(contextID, taskID, index, "tool", {})
        await contextCmdStore.finishOperation(contextID, taskID, index, "done", result)
        await contextCmdStore.finishTask(taskID, "completed", 1)

    await handleContextCommand(["show", contextID[:8]], app=None)

    out = capsys.readouterr().out
    assert "材料：完整内容 5000 字，已保存" in out
    assert "材料：完整内容 4000 字，已释放" in out
    assert "全" not in out  # 控制台不展开全文（结果截断上限 2048 字，整段断言防不住）
