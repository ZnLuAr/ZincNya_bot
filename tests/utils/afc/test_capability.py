"""
tests/utils/afc/test_capability.py

测试 AFC 向 LLM 操作循环登记的 tool 能力
"""

from unittest.mock import patch, AsyncMock

import pytest

from utils.llm.operation import capabilities
from utils.llm.operation.capabilities import listCapabilities
from utils.llm.operation.types import Operation, OperationResult, OperationStatus, TaskInfo

import utils.afc.toolManager as toolManager
from utils.afc.capability import (
    TOOL_CAPABILITY_NAME,
    registerToolCapability,
    _describe,
    _validate,
    _handle,
    _presubmit,
)
from utils.llm.review.approval import (
    DECISION_APPROVED,
    DECISION_CANCELLED,
    DECISION_EXPIRED,
    DELIVERY_FAILED,
)




_TASK = TaskInfo(taskID="task-1", chatID="chat-1")




@pytest.fixture
def isolatedCapabilities(monkeypatch):
    """换上一份空的能力表，用例里的登记不留在全局；结束后还原。"""
    monkeypatch.setattr(capabilities, "_capabilities", {})


@pytest.fixture
def toolSwitches(monkeypatch):
    """启用状态只查内存，不读真实 data/；返回的函数用来写入开关。"""
    monkeypatch.setattr(toolManager, "_afcToolsConfigCache", {})
    monkeypatch.setattr(toolManager, "_builtinDefaultsCache", {})

    def _setSwitches(switches: dict):
        monkeypatch.setattr(
            toolManager,
            "_afcToolsConfigCache",
            {name: {"enabled": enabled} for name, enabled in switches.items()},
        )

    return _setSwitches


def _operation(args: dict) -> Operation:
    return Operation(index=1, name=TOOL_CAPABILITY_NAME, args=args)


def _record(index: int):
    """basis.records 里的操作记录替身（_presubmit 只读 operation.index）。"""
    from types import SimpleNamespace
    return SimpleNamespace(operation=Operation(index=index, name="message", args={}, modelCall=1))




class TestRegisterToolCapability:
    """测试 registerToolCapability 的登记结果"""

    def test_capability_name(self):
        assert TOOL_CAPABILITY_NAME == "tool"

    def test_registers_tool_capability(self, isolatedCapabilities):
        assert listCapabilities() == []

        registerToolCapability()

        registered = listCapabilities()
        assert [capability.name for capability in registered] == ["tool"]
        assert registered[0].describe is _describe
        assert registered[0].validate is _validate
        assert registered[0].handle is _handle
        assert registered[0].presubmit is _presubmit

    def test_register_twice_keeps_single_entry(self, isolatedCapabilities):
        registerToolCapability()
        registerToolCapability()
        assert [capability.name for capability in listCapabilities()] == ["tool"]




class TestDescribe:
    """测试 _describe：说明里只有已启用的工具"""

    def test_lists_enabled_tools(self, toolSwitches):
        text = _describe(_TASK)
        assert '{"op": "tool"' in text
        assert "- calc.calculate(expression: string)" in text
        assert "- datetime.getFutureDate(days: integer, fmt?: string)" in text
        assert "- weather.getWeather(city: string, date?: string)" in text

    def test_omits_disabled_tool(self, toolSwitches):
        toolSwitches({"datetime": False})
        text = _describe(_TASK)
        assert "- calc.calculate(" in text
        assert "datetime." not in text

    def test_all_disabled_returns_empty(self, toolSwitches):
        """没有任何启用的工具时返回空串，本任务不提供 tool 能力"""
        toolSwitches({"calc": False, "datetime": False, "weather": False, "web": False})
        assert _describe(_TASK) == ""

    def test_passes_enabled_schema_to_builder(self):
        schemas = [{"tool": "x", "functions": []}]
        with patch("utils.afc.capability.getEnabledToolsSchema", return_value=schemas), \
             patch("utils.afc.capability.buildToolsDescription", return_value="说明") as mockBuild:
            assert _describe(_TASK) == "说明"
        mockBuild.assert_called_once_with(schemas)




class TestValidate:
    """测试 _validate：先拦多余字段，再转给 validateCall"""

    async def test_rejects_unknown_key(self):
        with patch("utils.afc.capability.validateCall") as mockValidate:
            reason = await _validate({"name": "calc.calculate", "parameters": {}, "function": "x"}, _TASK)

        assert reason == "tool 操作只接受 name 和 parameters 两个字段，多出了：function"
        mockValidate.assert_not_called()

    async def test_rejects_multiple_unknown_keys_sorted(self):
        """多出的字段名按字典序列出"""
        with patch("utils.afc.capability.validateCall") as mockValidate:
            reason = await _validate({"name": "calc.calculate", "tool": "calc", "arguments": {}}, _TASK)

        assert reason == "tool 操作只接受 name 和 parameters 两个字段，多出了：arguments、tool"
        mockValidate.assert_not_called()

    async def test_forwards_to_validate_call(self):
        parameters = {"expression": "1 + 1"}
        with patch("utils.afc.capability.validateCall", return_value=None) as mockValidate:
            reason = await _validate({"name": "calc.calculate", "parameters": parameters}, _TASK)

        assert reason is None
        mockValidate.assert_called_once_with("calc.calculate", parameters)

    async def test_returns_validate_call_reason(self):
        with patch("utils.afc.capability.validateCall", return_value="未知工具：ghost"):
            reason = await _validate({"name": "ghost.run", "parameters": {}}, _TASK)

        assert reason == "未知工具：ghost"

    async def test_missing_fields_forwarded_as_none(self):
        """缺 name / parameters 时以 None 转交，由 validateCall 判断"""
        with patch("utils.afc.capability.validateCall", return_value="原因") as mockValidate:
            reason = await _validate({}, _TASK)

        assert reason == "原因"
        mockValidate.assert_called_once_with(None, None)

    async def test_missing_name_rejected_by_real_validate_call(self):
        assert await _validate({"parameters": {}}, _TASK) == "name 必须写成「工具名.函数名」"

    async def test_real_call_passes(self, toolSwitches):
        args = {"name": "calc.calculate", "parameters": {"expression": "1 + 1"}}
        assert await _validate(args, _TASK) is None

    async def test_real_call_to_disabled_tool(self, toolSwitches):
        toolSwitches({"calc": False})
        args = {"name": "calc.calculate", "parameters": {"expression": "1 + 1"}}
        assert await _validate(args, _TASK) == "工具 calc 当前未启用"




class TestHandle:
    """测试 _handle：转给 runTool 并交回它的结果"""

    async def test_forwards_to_run_tool(self):
        expected = OperationResult(status=OperationStatus.DONE, modelText="2")
        parameters = {"expression": "1 + 1"}

        with patch("utils.afc.capability.runTool", new=AsyncMock(return_value=expected)) as mockRun:
            result = await _handle(_operation({"name": "calc.calculate", "parameters": parameters}), _TASK)

        assert result is expected
        mockRun.assert_awaited_once_with("calc.calculate", parameters)

    async def test_missing_parameters_forwarded_as_none(self):
        expected = OperationResult(status=OperationStatus.DONE, modelText="now")

        with patch("utils.afc.capability.runTool", new=AsyncMock(return_value=expected)) as mockRun:
            result = await _handle(_operation({"name": "datetime.getCurrentTime"}), _TASK)

        assert result is expected
        mockRun.assert_awaited_once_with("datetime.getCurrentTime", None)

    async def test_failed_result_passed_through(self):
        expected = OperationResult(status=OperationStatus.FAILED, modelText="除数不能为零")

        with patch("utils.afc.capability.runTool", new=AsyncMock(return_value=expected)):
            result = await _handle(_operation({"name": "calc.calculate", "parameters": {}}), _TASK)

        assert result is expected




class TestPresubmit:
    """测试 _presubmit：需审批的工具操作建票据，免审的不建"""

    async def test_submits_ticket_for_required_tool(self):
        operation = _operation({"name": "web.read", "parameters": {"url": "https://example.com"}})

        with patch("utils.afc.capability.isApprovalRequired", return_value=True), \
             patch("utils.afc.capability.takeTaskBasis", return_value=None), \
             patch("utils.afc.capability.submitToolApproval", new=AsyncMock()) as mockSubmit:
            await _presubmit((operation,), _TASK)

        args, kwargs = mockSubmit.await_args
        assert args == (_TASK,)
        assert kwargs["operation"] is operation
        assert kwargs["toolName"] == "web.read"
        assert kwargs["anchorIndex"] == 0

    async def test_skips_free_tool(self):
        operation = _operation({"name": "calc.calculate", "parameters": {}})

        with patch("utils.afc.capability.isApprovalRequired", return_value=False), \
             patch("utils.afc.capability.submitToolApproval", new=AsyncMock()) as mockSubmit:
            await _presubmit((operation,), _TASK)

        mockSubmit.assert_not_awaited()

    async def test_approval_gate_uses_tool_name_not_call_name(self):
        """接缝：判定按纯工具名查（manifest / afcTools.json 的 key 域），而操作里
        写的是「工具名.函数名」完整调用名——曾因直接传调用名导致门控永远判免审。"""
        import utils.afc.toolManager as toolManager
        operation = _operation({"name": "web.fetch", "parameters": {}})

        with patch.object(toolManager, "loadBuiltinAfcTools", return_value={"web": {"requiresApproval": True}}), \
             patch.object(toolManager, "loadCustomAfcTools", return_value={}), \
             patch.object(toolManager, "loadAfcToolsConfig", return_value={}), \
             patch.object(toolManager, "_afcToolsConfigCache", None), \
             patch.object(toolManager, "_approvalManifestCache", None), \
             patch("utils.afc.capability.takeTaskBasis", return_value=None), \
             patch("utils.afc.capability.submitToolApproval", new=AsyncMock()) as mockSubmit:
            await _presubmit((operation,), _TASK)

        mockSubmit.assert_awaited_once()

    async def test_anchor_index_from_basis_records(self):
        """anchorIndex 取 presubmit 时点任务记录的最大操作序号。"""
        from types import SimpleNamespace
        basis = SimpleNamespace(records=[_record(1), _record(3), _record(2)])

        with patch("utils.afc.capability.isApprovalRequired", return_value=True), \
             patch("utils.afc.capability.takeTaskBasis", return_value=basis), \
             patch("utils.afc.capability.submitToolApproval", new=AsyncMock()) as mockSubmit:
            await _presubmit((_operation({"name": "web.read"}),), _TASK)

        assert mockSubmit.await_args.kwargs["anchorIndex"] == 3

    async def test_anchor_index_zero_for_empty_records(self):
        from types import SimpleNamespace
        basis = SimpleNamespace(records=[])

        with patch("utils.afc.capability.isApprovalRequired", return_value=True), \
             patch("utils.afc.capability.takeTaskBasis", return_value=basis), \
             patch("utils.afc.capability.submitToolApproval", new=AsyncMock()) as mockSubmit:
            await _presubmit((_operation({"name": "web.read"}),), _TASK)

        assert mockSubmit.await_args.kwargs["anchorIndex"] == 0

    async def test_submits_each_required_operation(self):
        """同批多个需审批操作各自建票据（整批投卡、不逐个等待）。"""
        operations = (
            _operation({"name": "web.read", "parameters": {}}),
            Operation(index=2, name=TOOL_CAPABILITY_NAME, args={"name": "web.read", "parameters": {}}),
        )

        with patch("utils.afc.capability.isApprovalRequired", return_value=True), \
             patch("utils.afc.capability.takeTaskBasis", return_value=None), \
             patch("utils.afc.capability.submitToolApproval", new=AsyncMock()) as mockSubmit:
            await _presubmit(operations, _TASK)

        assert mockSubmit.await_count == 2
        assert mockSubmit.await_args_list[0].kwargs["operation"] is operations[0]
        assert mockSubmit.await_args_list[1].kwargs["operation"] is operations[1]




class TestHandleWithTicket:
    """测试 _handle 的审批分支：有票据先等裁决，按裁决分流"""

    async def test_free_tool_runs_directly(self):
        """免审操作无票据：直接执行，不进入裁决等待。"""
        expected = OperationResult(status=OperationStatus.DONE, modelText="2")

        with patch("utils.afc.capability.takeTaskTicket", return_value=None), \
             patch("utils.afc.capability.runTool", new=AsyncMock(return_value=expected)) as mockRun:
            result = await _handle(_operation({"name": "calc.calculate", "parameters": {}}), _TASK)

        assert result is expected
        mockRun.assert_awaited_once_with("calc.calculate", {})

    async def test_approved_runs_tool(self):
        ticket = object()
        expected = OperationResult(status=OperationStatus.DONE, modelText="ok")
        parameters = {"url": "https://example.com"}

        with patch("utils.afc.capability.takeTaskTicket", return_value=ticket), \
             patch("utils.afc.capability.awaitToolApproval", new=AsyncMock(return_value=DECISION_APPROVED)) as mockAwait, \
             patch("utils.afc.capability.runTool", new=AsyncMock(return_value=expected)) as mockRun:
            result = await _handle(_operation({"name": "web.read", "parameters": parameters}), _TASK)

        assert result is expected
        mockAwait.assert_awaited_once_with(ticket, _TASK.stopEvent)
        mockRun.assert_awaited_once_with("web.read", parameters)

    async def test_cancelled_skips(self):
        with patch("utils.afc.capability.takeTaskTicket", return_value=object()), \
             patch("utils.afc.capability.awaitToolApproval", new=AsyncMock(return_value=DECISION_CANCELLED)), \
             patch("utils.afc.capability.runTool", new=AsyncMock()) as mockRun:
            result = await _handle(_operation({"name": "web.read", "parameters": {}}), _TASK)

        assert result.status == OperationStatus.SKIPPED
        assert "取消" in result.modelText
        mockRun.assert_not_awaited()

    async def test_expired_skips(self):
        with patch("utils.afc.capability.takeTaskTicket", return_value=object()), \
             patch("utils.afc.capability.awaitToolApproval", new=AsyncMock(return_value=DECISION_EXPIRED)):
            result = await _handle(_operation({"name": "web.read", "parameters": {}}), _TASK)

        assert result.status == OperationStatus.SKIPPED
        assert "过期" in result.modelText

    async def test_stopped_skips(self):
        with patch("utils.afc.capability.takeTaskTicket", return_value=object()), \
             patch("utils.afc.capability.awaitToolApproval", new=AsyncMock(return_value="stopped")):
            result = await _handle(_operation({"name": "web.read", "parameters": {}}), _TASK)

        assert result.status == OperationStatus.SKIPPED
        assert "停止" in result.modelText

    async def test_delivery_failed_records_failure(self):
        """投递失败记 FAILED：回传模型自行换路，不是跳过。"""
        with patch("utils.afc.capability.takeTaskTicket", return_value=object()), \
             patch("utils.afc.capability.awaitToolApproval", new=AsyncMock(return_value=DELIVERY_FAILED)):
            result = await _handle(_operation({"name": "web.read", "parameters": {}}), _TASK)

        assert result.status == OperationStatus.FAILED
        assert "投递失败" in result.modelText




class TestRegisteredCapabilityEndToEnd:
    """从能力表里取出 tool 能力，按循环的用法走一遍真实工具"""

    @pytest.fixture(autouse=True)
    def silenceLogger(self):
        with patch("utils.afc.executor.logSystemEvent", new=AsyncMock()), \
             patch("utils.afc.tools.calc.calculator.logSystemEvent", new=AsyncMock()):
            yield

    def _toolCapability(self):
        registerToolCapability()
        return listCapabilities()[0]

    async def test_validate_then_handle_success(self, isolatedCapabilities, toolSwitches):
        capability = self._toolCapability()
        args = {"name": "calc.calculate", "parameters": {"expression": "2 + 3"}}

        assert "- calc.calculate(" in capability.describe(_TASK)
        assert await capability.validate(args, _TASK) is None

        result = await capability.handle(_operation(args), _TASK)
        assert result == OperationResult(status=OperationStatus.DONE, modelText="2 + 3 = 5")

    async def test_tool_failure_reaches_model(self, isolatedCapabilities, toolSwitches):
        capability = self._toolCapability()
        args = {"name": "calc.calculate", "parameters": {"expression": "1 / 0"}}

        assert await capability.validate(args, _TASK) is None

        result = await capability.handle(_operation(args), _TASK)
        assert result == OperationResult(status=OperationStatus.FAILED, modelText="除数不能为零")
