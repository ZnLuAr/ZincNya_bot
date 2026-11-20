"""
tests/utils/llm/test_config.py

测试 utils/llm/config.py：配置缓存行为（命中不重读文件、外部修改经文件版本
检测可见、解析失败回退默认值、保存成功即发布 / 失败不发布）与各 setter 的校验。
"""

import os
import json
from unittest.mock import patch, mock_open

import pytest

from utils.core.fileCache import CachedFile
from utils.llm import config as configModule
from utils.llm.config import (
    getMemorySelectorSettings,
    loadLLMConfig,
    saveLLMConfig,
    _DEFAULT_CONFIG,
    _normalizeGroupTriggerKeyword,
    setAutoMode,
    setGroupTriggerKeywords,
    addGroupTriggerKeyword,
    removeGroupTriggerKeyword,
    setKnowledgeMaxResults,
    setKnowledgeMinScore,
    setLLMEnabled,
)


@pytest.fixture
def configEnv(tmp_path, monkeypatch):
    """把模块级配置缓存指到临时文件，隔离项目真实的 llmConfig.json。

    缓存实例在模块加载时绑定了路径，patch LLM_CONFIG_PATH 不生效，
    必须整体替换缓存实例。
    """
    monkeypatch.setattr("utils.core.stateManager.safePrint", lambda *_: None)
    path = str(tmp_path / "llmConfig.json")
    monkeypatch.setattr(
        configModule, "_configCache",
        CachedFile(path, configModule._loadConfigFile, configModule._saveConfigFile),
    )
    return path


def _writeConfig(path: str, payload: dict) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)


@pytest.mark.parametrize("key,value", [
    ("memoryHybridSelector", "typo"), ("memorySelectorModel", ""),
    ("memorySelectorProtocol", "message"), ("memorySelectorProtocol", "MESSAGES"),
    ("memorySelectorProtocol", None), ("memorySelectorProtocol", True),
    ("memorySelectorEffort", "invalid"), ("memorySelectorTimeoutSeconds", float("nan")),
    ("memorySelectorTimeoutSeconds", float("inf")), ("memorySelectorTimeoutSeconds", 31),
    ("memorySelectorTimeoutSeconds", 0), ("memorySelectorTimeoutSeconds", True),
    ("memorySelectorTimeoutSeconds", None),
])
def test_memorySelectorRejectsInvalidSettings(key, value):
    """非法配置必须在发送前失败，不能悄悄扩大选择期限。"""
    with pytest.raises(ValueError, match="^selectorConfig$"):
        getMemorySelectorSettings({key: value})


def test_memorySelectorDefaultsStayDisabledAndThirtySeconds():
    """默认 local，显式 llm 才能使用已批准的独立远程预算。"""
    from utils.llm.config import _DEFAULT_CONFIG
    assert _DEFAULT_CONFIG["memoryRetrievalMode"] == "legacy"
    assert _DEFAULT_CONFIG["memoryEnabled"] is False
    assert getMemorySelectorSettings({}) == {
        "backend": "local", "protocol": "responses", "model": "gpt-5.6-terra",
        "effort": "high", "timeoutSeconds": 30.0,
    }
    supplied = {"memoryHybridSelector": "llm", "memorySelectorTimeoutSeconds": "15"}
    assert getMemorySelectorSettings(supplied)["timeoutSeconds"] == 15
    assert supplied["memorySelectorTimeoutSeconds"] == "15"


def test_memorySelectorMessagesRequiresExplicitProtocolWithoutChangingModelDefault():
    """协议显式选择，配置读取不替用户换模型或修改原始快照。"""
    supplied = {"memoryHybridSelector": "llm", "memorySelectorProtocol": "messages",
                "memorySelectorModel": " claude-test ", "memorySelectorEffort": "medium"}
    result = getMemorySelectorSettings(supplied)
    assert result == {"backend": "llm", "protocol": "messages", "model": "claude-test",
                      "effort": "medium", "timeoutSeconds": 30.0}
    assert supplied["memorySelectorModel"] == " claude-test "
    assert getMemorySelectorSettings({"memorySelectorProtocol": "messages"})["model"] == "gpt-5.6-terra"


# ============================================================================
# 配置缓存（loadLLMConfig / saveLLMConfig）测试
# ============================================================================

def test_missingFileFallsBackToDefaults(configEnv):
    """配置文件不存在时返回默认值"""
    assert loadLLMConfig() == _DEFAULT_CONFIG


def test_fileMergesOverDefaults(configEnv):
    """文件里的值覆盖同名默认值，其余键由默认值补齐"""
    _writeConfig(configEnv, {"enabled": False})

    loaded = loadLLMConfig()

    assert loaded["enabled"] is False
    assert loaded == _DEFAULT_CONFIG | {"enabled": False}


def test_cacheHitKeepsStaleValueUntilVersionChanges(configEnv):
    """TTL 内且版本未变时命中缓存：同长度改写并把时间戳压回，读到的仍是旧值。"""
    _writeConfig(configEnv, {"model": "aaa"})
    assert loadLLMConfig()["model"] == "aaa"

    fixed = os.stat(configEnv).st_mtime
    _writeConfig(configEnv, {"model": "bbb"})
    os.utime(configEnv, (fixed, fixed))

    assert loadLLMConfig()["model"] == "aaa"


def test_externalEditBecomesVisible(configEnv):
    _writeConfig(configEnv, {"model": "m1"})
    assert loadLLMConfig()["model"] == "m1"

    # 用不同长度的值确保版本（mtime/size）必然变化：同长度改写若落在同一
    # 时间戳粒度内是设计允许的 TTL 内盲区，不在此断言
    _writeConfig(configEnv, {"model": "model-two"})

    assert loadLLMConfig()["model"] == "model-two"


def test_corruptFileFallsBackAndRecovers(configEnv):
    """坏 JSON 期间回退默认值；文件修复后经版本变化重新加载，不被一次失败掩盖。"""
    with open(configEnv, "w", encoding="utf-8") as f:
        f.write("{oops")
    assert loadLLMConfig() == _DEFAULT_CONFIG

    _writeConfig(configEnv, {"model": "fixed"})

    assert loadLLMConfig()["model"] == "fixed"


def test_savePublishesImmediately(configEnv):
    _writeConfig(configEnv, {"model": "old"})
    assert loadLLMConfig()["model"] == "old"

    assert saveLLMConfig({**_DEFAULT_CONFIG, "model": "new"}) is True
    # 保存成功即发布：无需文件版本变化，下一次读取就是新值
    assert loadLLMConfig()["model"] == "new"
    # tmpfile + replace 原子写：临时文件不残留，落盘内容与传入一致
    assert not os.path.exists(configEnv + ".tmp")
    with open(configEnv, "r", encoding="utf-8") as f:
        assert json.load(f)["model"] == "new"


def test_saveFailureKeepsOldValueAndCleansTmp(configEnv, monkeypatch):
    _writeConfig(configEnv, {"model": "old"})
    assert loadLLMConfig()["model"] == "old"

    def _replaceFails(*args, **kwargs):
        raise OSError("target locked")

    monkeypatch.setattr("utils.llm.config.os.replace", _replaceFails)

    assert saveLLMConfig({**_DEFAULT_CONFIG, "model": "broken"}) is False
    # 写盘失败不发布：缓存保持旧值，调用方也没有被告知成功
    assert loadLLMConfig()["model"] == "old"
    assert not os.path.exists(configEnv + ".tmp")


def test_setConfigRoundTripThroughCache(configEnv):
    setLLMEnabled(False)

    assert loadLLMConfig()["enabled"] is False
    # 落盘内容与缓存一致（读回走文件，验证真实写入）
    with open(configEnv, "r", encoding="utf-8") as f:
        assert json.load(f)["enabled"] is False


# ============================================================================
# _normalizeGroupTriggerKeyword() 测试
# ============================================================================

def test_normalize_group_trigger_keyword_basic():
    """基本关键词规范化"""
    assert _normalizeGroupTriggerKeyword("  Hello  ") == "hello"


def test_normalize_group_trigger_keyword_empty():
    """空关键词抛出异常"""
    with pytest.raises(ValueError, match="不能为空"):
        _normalizeGroupTriggerKeyword("")

    with pytest.raises(ValueError, match="不能为空"):
        _normalizeGroupTriggerKeyword("   ")


def test_normalize_group_trigger_keyword_with_whitespace():
    """包含空白字符抛出异常"""
    with pytest.raises(ValueError, match="不能包含空白字符"):
        _normalizeGroupTriggerKeyword("hello world")


def test_normalize_group_trigger_keyword_too_long():
    """超长关键词抛出异常"""
    long_keyword = "a" * 33
    with pytest.raises(ValueError, match="最长"):
        _normalizeGroupTriggerKeyword(long_keyword)


def test_normalize_group_trigger_keyword_max_length():
    """最大长度边界"""
    keyword = "a" * 32
    assert _normalizeGroupTriggerKeyword(keyword) == keyword


# ============================================================================
# setAutoMode() 测试
# ============================================================================

def test_set_auto_mode_valid():
    """有效的 autoMode"""
    with patch("utils.llm.config._setConfig") as mock_set:
        setAutoMode("on")
        mock_set.assert_called_once_with(autoMode="on")


def test_set_auto_mode_invalid():
    """无效的 autoMode 抛出异常"""
    with pytest.raises(ValueError, match="无效的 autoMode"):
        setAutoMode("invalid")


# ============================================================================
# Group Trigger Keywords 测试
# ============================================================================

def test_set_group_trigger_keywords_deduplication():
    """关键词去重"""
    with patch("utils.llm.config._setConfig") as mock_set:
        setGroupTriggerKeywords(["hello", "HELLO", "world"])
        # 应该去重并规范化
        call_args = mock_set.call_args[1]
        assert call_args["groupTriggerKeywords"] == ["hello", "world"]


def test_add_group_trigger_keyword():
    """添加关键词"""
    with patch("utils.llm.config.getGroupTriggerKeywords", return_value=["hello"]):
        with patch("utils.llm.config._setConfig") as mock_set:
            addGroupTriggerKeyword("world")
            call_args = mock_set.call_args[1]
            assert "world" in call_args["groupTriggerKeywords"]


def test_add_group_trigger_keyword_duplicate():
    """添加重复关键词不重复添加"""
    with patch("utils.llm.config.getGroupTriggerKeywords", return_value=["hello"]):
        with patch("utils.llm.config._setConfig") as mock_set:
            addGroupTriggerKeyword("hello")
            mock_set.assert_not_called()


def test_remove_group_trigger_keyword():
    """移除关键词"""
    with patch("utils.llm.config.getGroupTriggerKeywords", return_value=["hello", "world"]):
        with patch("utils.llm.config._setConfig") as mock_set:
            removeGroupTriggerKeyword("hello")
            call_args = mock_set.call_args[1]
            assert "hello" not in call_args["groupTriggerKeywords"]
            assert "world" in call_args["groupTriggerKeywords"]


# ============================================================================
# Knowledge 配置测试
# ============================================================================

def test_set_knowledge_max_results_valid():
    """有效的 maxResults"""
    with patch("utils.llm.config._setConfig") as mock_set:
        setKnowledgeMaxResults(5)
        mock_set.assert_called_once_with(knowledgeMaxResults=5)


def test_set_knowledge_max_results_invalid():
    """无效的 maxResults 抛出异常"""
    with pytest.raises(ValueError, match="必须在 1-10 之间"):
        setKnowledgeMaxResults(0)

    with pytest.raises(ValueError, match="必须在 1-10 之间"):
        setKnowledgeMaxResults(11)


def test_set_knowledge_min_score_valid():
    """有效的 minScore"""
    with patch("utils.llm.config._setConfig") as mock_set:
        setKnowledgeMinScore(0.5)
        mock_set.assert_called_once_with(knowledgeMinScore=0.5)


def test_set_knowledge_min_score_invalid():
    """无效的 minScore 抛出异常"""
    with pytest.raises(ValueError, match="必须是大于等于 0 的数"):
        setKnowledgeMinScore(-1)
