"""
tests/utils/command/llm/test_approvalCmd.py

llm approval 控制台子命令：列表渲染、force / unforce 输出、未知工具与
unforce 不放宽 manifest 声明的提示。
"""

import os
from unittest.mock import AsyncMock

import pytest

import utils.afc.toolManager as toolManager
from utils.command.llm._dispatch import execute
from utils.command.llm.approvalCmd import handleApprovalCommand
from utils.afc.toolManager import saveBuiltinAfcTools


@pytest.fixture
def isolatedAfcState(tmp_path, monkeypatch):
    """AFC 状态文件重定向到临时目录 + 重置模块级缓存（与 tests/utils/afc 同款）。"""
    monkeypatch.setattr(toolManager, "_AFCTOOLS_CONFIG_PATH", str(tmp_path / "afcTools.json"))
    monkeypatch.setattr(toolManager, "_AFCTOOLS_BUILTIN_PATH", str(tmp_path / "afcToolsBuiltin.json"))
    monkeypatch.setattr(toolManager, "_AFCTOOLS_CUSTOM_PATH", str(tmp_path / "afcToolsCustom.json"))
    monkeypatch.setattr(toolManager, "_afcToolsConfigCache", None)
    monkeypatch.setattr(toolManager, "_builtinDefaultsCache", None)
    monkeypatch.setattr(toolManager, "_approvalManifestCache", None)

    yield tmp_path

    monkeypatch.setattr(toolManager, "_afcToolsConfigCache", None)
    monkeypatch.setattr(toolManager, "_builtinDefaultsCache", None)
    monkeypatch.setattr(toolManager, "_approvalManifestCache", None)


async def test_listShowsDeclaredAndForcedColumns(capsys, isolatedAfcState):
    saveBuiltinAfcTools({
        "web": {"id": "web", "requiresApproval": True},
        "calc": {"id": "calc"},
    })

    await handleApprovalCommand([], app=None)

    out = capsys.readouterr().out
    assert "AFC 工具审批要求" in out
    assert "web" in out and "calc" in out
    assert "声明:声明" in out
    assert "需审批" in out and "免审" in out


async def test_listEmptyToolsPrintsHint(capsys, isolatedAfcState, monkeypatch):
    # 屏蔽 local-draft 目录扫描，否则真实 utils/afc/tools/ 下的工具会进列表
    monkeypatch.setattr(toolManager, "_TOOLS_DIR_REL", os.path.join("nonexistent", "tools"))

    await handleApprovalCommand([], app=None)

    assert "没有已安装" in capsys.readouterr().out


async def test_forceTakesEffectAndLogs(capsys, isolatedAfcState, monkeypatch):
    saveBuiltinAfcTools({"calc": {"id": "calc"}})
    logMock = AsyncMock()
    monkeypatch.setattr("utils.command.llm.approvalCmd.logAction", logMock)

    await handleApprovalCommand(["force", "calc"], app=None)

    out = capsys.readouterr().out
    assert "已收紧" in out and "calc" in out
    assert toolManager.isApprovalRequired("calc") is True
    logMock.assert_awaited_once()


async def test_unforceRestoresFreeTool(capsys, isolatedAfcState):
    saveBuiltinAfcTools({"calc": {"id": "calc"}})
    toolManager.setApprovalRequired("calc", True)

    await handleApprovalCommand(["unforce", "calc"], app=None)

    assert "恢复免审" in capsys.readouterr().out
    assert toolManager.isApprovalRequired("calc") is False


async def test_unforceCannotRelaxDeclaration(capsys, isolatedAfcState):
    """unforce 撤收紧后，manifest 声明的工具判定不变"""
    saveBuiltinAfcTools({"web": {"id": "web", "requiresApproval": True}})
    toolManager.setApprovalRequired("web", True)

    await handleApprovalCommand(["unforce", "web"], app=None)

    out = capsys.readouterr().out
    assert "判定不变" in out
    assert toolManager.isApprovalRequired("web") is True


async def test_forceUnknownToolPrintsError(capsys, isolatedAfcState):
    saveBuiltinAfcTools({"calc": {"id": "calc"}})

    await handleApprovalCommand(["force", "nosuchtool"], app=None)

    out = capsys.readouterr().out
    assert "❌" in out and "nosuchtool" in out
    assert toolManager.isApprovalRequired("nosuchtool") is False


async def test_badSubcommandPrintsUsage(capsys, isolatedAfcState):
    await handleApprovalCommand(["toggle", "calc"], app=None)

    assert "用法" in capsys.readouterr().out


async def test_dispatchRoutesApproval(monkeypatch, capsys, isolatedAfcState):
    routed = []

    async def fakeHandler(rest, app):
        routed.append(rest)

    monkeypatch.setattr("utils.command.llm._dispatch.handleApprovalCommand", fakeHandler)
    await execute(None, ["approval"])
    await execute(None, ["approval", "force", "calc"])

    assert routed == [[], ["force", "calc"]]
    assert capsys.readouterr().out == ""
