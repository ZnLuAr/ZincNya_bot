"""
tests/utils/afc/test_toolApproval.py

测试人工审批的声明与判定（toolManager 的 isApprovalRequired / setApprovalRequired，
及 getAllAfcTools 的审批展示字段）。

判定契约：manifest 声明 OR ops 收紧，只能收紧不能放宽。
"""

import json

import pytest

import utils.afc.toolManager as toolManager
from utils.afc.toolManager import (
    getAllAfcTools,
    isApprovalRequired,
    loadAfcToolsConfig,
    saveAfcToolsConfig,
    saveBuiltinAfcTools,
    saveCustomAfcTools,
    setApprovalRequired,
    invalidateAfcToolsCache,
    _manifestRequiresApproval,
)


@pytest.fixture
def isolatedState(tmp_path, monkeypatch):
    """状态文件路径重定向到临时目录 + 重置模块级缓存，与 test_toolManager 同款。"""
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


class TestManifestRequiresApproval:
    """测试 _manifestRequiresApproval：manifest 声明的解析"""

    def test_missing_key_defaults_false(self):
        assert _manifestRequiresApproval({"id": "web"}) is False

    def test_explicit_true(self):
        assert _manifestRequiresApproval({"requiresApproval": True}) is True

    def test_explicit_false(self):
        assert _manifestRequiresApproval({"requiresApproval": False}) is False

    @pytest.mark.parametrize("value", [None, 0, "", "true", "yes", [], {}])
    def test_only_literal_true_declares(self, value):
        """只有 JSON 的 true 才算声明审批；其他写法（含 1、null、"true"）都按免审"""
        assert _manifestRequiresApproval({"requiresApproval": value}) is False

    @pytest.mark.parametrize("manifest", [None, "web", ["web"], 1, True])
    def test_non_dict_manifest_defaults_false(self, manifest):
        assert _manifestRequiresApproval(manifest) is False


class TestIsApprovalRequired:
    """测试 isApprovalRequired 判定矩阵：声明×收紧"""

    def test_default_free_when_nothing_declared(self, isolatedState):
        """无声明、无收紧：免审"""
        saveBuiltinAfcTools({"calc": {"id": "calc"}})
        assert isApprovalRequired("calc") is False

    def test_builtin_manifest_declares(self, isolatedState):
        """内置 manifest 声明：需审批"""
        saveBuiltinAfcTools({"web": {"id": "web", "requiresApproval": True}})
        assert isApprovalRequired("web") is True

    def test_ops_force_without_declaration(self, isolatedState):
        """未声明 + ops 收紧：需审批"""
        assert setApprovalRequired("calc", True) is True
        assert isApprovalRequired("calc") is True

    def test_declared_and_forced(self, isolatedState):
        """声明 + 收紧：需审批"""
        saveBuiltinAfcTools({"web": {"id": "web", "requiresApproval": True}})
        setApprovalRequired("web", True)
        assert isApprovalRequired("web") is True

    def test_unforce_cannot_relax_declaration(self, isolatedState):
        """unforce 只撤收紧，不能放宽 manifest 声明"""
        saveBuiltinAfcTools({"web": {"id": "web", "requiresApproval": True}})
        setApprovalRequired("web", False)
        assert isApprovalRequired("web") is True

    def test_custom_manifest_declares(self, isolatedState):
        """第三方 manifest 声明走 customData["manifest"]"""
        saveCustomAfcTools({
            "timezone": {
                "enabled": True,
                "manifest": {"id": "timezone", "requiresApproval": True},
                "source": "github:x",
            }
        })
        assert isApprovalRequired("timezone") is True

    def test_unknown_tool_free_by_default(self, isolatedState):
        """不在任何 manifest 里的工具（local-draft / 误删条目）：默认免审"""
        assert isApprovalRequired("mydraft") is False

    def test_force_invalid_value_ignored(self, isolatedState):
        """requireApproval 不是 JSON 的 true 时不算收紧"""
        saveAfcToolsConfig({"calc": {"requireApproval": "true"}})
        assert isApprovalRequired("calc") is False


class TestApprovalCache:
    """测试审批判定的缓存与失效"""

    def test_cache_reads_disk_once(self, isolatedState, monkeypatch):
        """缓存生效：多次判定只读一次盘"""
        loadCount = {"n": 0}
        realLoader = toolManager.loadAfcToolsConfig

        def countingLoader():
            loadCount["n"] += 1
            return realLoader()

        monkeypatch.setattr(toolManager, "loadAfcToolsConfig", countingLoader)

        assert isApprovalRequired("calc") is False
        assert isApprovalRequired("web") is False
        assert isApprovalRequired("calc") is False
        assert loadCount["n"] == 1

    def test_setApprovalRequired_takes_effect_immediately(self, isolatedState):
        """收紧写入后同进程即时生效（save 内部失效缓存）"""
        assert isApprovalRequired("calc") is False
        setApprovalRequired("calc", True)
        assert isApprovalRequired("calc") is True

    def test_save_clears_approval_cache(self, isolatedState):
        """saveAfcToolsConfig 同样清掉审批缓存"""
        assert isApprovalRequired("calc") is False
        saveAfcToolsConfig({"calc": {"requireApproval": True}})
        assert isApprovalRequired("calc") is True

    def test_invalidate_rereads_declaration(self, isolatedState):
        """manifest 改动后要 invalidate 才生效（直接写文件绕开 save 的自动失效）"""
        builtinPath = isolatedState / "afcToolsBuiltin.json"
        builtinPath.write_text(json.dumps({"web": {"id": "web"}}), encoding="utf-8")
        assert isApprovalRequired("web") is False

        builtinPath.write_text(json.dumps({"web": {"id": "web", "requiresApproval": True}}), encoding="utf-8")
        assert isApprovalRequired("web") is False  # 仍是缓存里的旧声明

        invalidateAfcToolsCache()
        assert isApprovalRequired("web") is True


class TestSetApprovalRequired:
    """测试 setApprovalRequired 的读改写行为"""

    def test_persists_require_approval(self, isolatedState):
        assert setApprovalRequired("calc", True) is True
        assert loadAfcToolsConfig()["calc"]["requireApproval"] is True

    def test_unforce_writes_false(self, isolatedState):
        setApprovalRequired("calc", True)
        assert setApprovalRequired("calc", False) is True
        assert loadAfcToolsConfig()["calc"]["requireApproval"] is False

    def test_keeps_other_fields(self, isolatedState):
        """收紧不动 enabled 等其余条目"""
        saveAfcToolsConfig({"web": {"enabled": True, "note": "x"}})
        setApprovalRequired("web", True)

        saved = loadAfcToolsConfig()["web"]
        assert saved["enabled"] is True
        assert saved["note"] == "x"
        assert saved["requireApproval"] is True

    def test_creates_entry_when_missing(self, isolatedState):
        """无条目时新建只含 requireApproval 的条目"""
        setApprovalRequired("calc", True)
        assert loadAfcToolsConfig() == {"calc": {"requireApproval": True}}


class TestGetAllAfcToolsApprovalFields:
    """测试 getAllAfcTools 的审批展示字段与门控判定一致"""

    def test_declared_tool_fields(self, isolatedState):
        saveBuiltinAfcTools({"web": {"id": "web", "requiresApproval": True}})
        entry = getAllAfcTools()["web"]
        assert entry["approvalDeclared"] is True
        assert entry["approvalForced"] is False
        assert entry["requiresApproval"] is True

    def test_forced_tool_fields(self, isolatedState):
        saveBuiltinAfcTools({"calc": {"id": "calc"}})
        setApprovalRequired("calc", True)
        entry = getAllAfcTools()["calc"]
        assert entry["approvalDeclared"] is False
        assert entry["approvalForced"] is True
        assert entry["requiresApproval"] is True

    def test_declared_and_forced_shows_both(self, isolatedState):
        """声明 + 收紧并存时两列各自可见（不能从 OR 结果反推）"""
        saveBuiltinAfcTools({"web": {"id": "web", "requiresApproval": True}})
        setApprovalRequired("web", True)
        entry = getAllAfcTools()["web"]
        assert entry["approvalDeclared"] is True
        assert entry["approvalForced"] is True
        assert entry["requiresApproval"] is True

    @pytest.mark.parametrize("manifest", [
        {"id": "web"},
        {"id": "web", "requiresApproval": True},
        {"id": "web", "requiresApproval": "true"},
    ])
    @pytest.mark.parametrize("switches", [
        {},
        {"web": {"requireApproval": True}},
        {"web": {"requireApproval": False}},
    ])
    def test_display_matches_isApprovalRequired(self, isolatedState, manifest, switches):
        """展示用的 requiresApproval 和实际门控 isApprovalRequired 给出同一个结果"""
        saveBuiltinAfcTools({"web": manifest})
        saveAfcToolsConfig(switches)

        assert getAllAfcTools()["web"]["requiresApproval"] is isApprovalRequired("web")

    def test_local_draft_only_forceable(self, isolatedState, tmp_path, monkeypatch):
        """local-draft 无 manifest，只能靠收紧"""
        (tmp_path / "utils" / "afc" / "tools" / "mydraft").mkdir(parents=True)
        monkeypatch.setattr(toolManager, "PROJECT_ROOT", str(tmp_path))

        entry = getAllAfcTools()["mydraft"]
        assert entry["approvalDeclared"] is False
        assert entry["approvalForced"] is False

        setApprovalRequired("mydraft", True)
        assert getAllAfcTools()["mydraft"]["requiresApproval"] is True
