"""
tests/utils/llm/test_task.py

测试任务入口（utils/llm/task.py）与任务请求（utils/llm/models.py）：
    - TaskRequest：批次消息渲染为提示词与审核展示（displayPairs / displayBlocks）
    - runRequest：反馈处理、任务身份、模型输入准备与复用、外部能力追加
    - collectOutput：发言与记忆操作只收集不送出

模型输入准备和模型请求在 utils.llm.task 内被替换；假的模型输出是完整的
<OPERATIONS> 块，解析、校验和循环走真实代码。
"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from config import LLM_COMPACT_DEFAULT_CAPACITY_CHARS, LLM_RESULT_HEAD_RATIO, LLM_TASK_MAX_MODEL_CALLS

from utils.core.logger import LogLevel
from utils.llm import task as taskModule
from utils.llm.capability.material import _PAGE_OVERHEAD_CHARS
from utils.llm.client import ModelInput
from utils.llm.memory.action import MemoryAction
from utils.llm.memory.types import MemoryTurn
from utils.llm.models import DisplayBlocks, MessageInput, MessageOrigin, TaskRequest
from utils.llm.operation import (
    Capability,
    Operation,
    OperationRecord,
    OperationResult,
    OperationStatus,
    TaskStatus,
)
from utils.llm.task import ForkStart, collectOutput, runRequest




# 默认容量折算的开头上限；长结果用例的数值由它推导，比例或默认容量调整时不改用例
_DEFAULT_HEAD_MAX = int(LLM_COMPACT_DEFAULT_CAPACITY_CHARS * LLM_RESULT_HEAD_RATIO)




def _request(includeContext=False, *, chatID="100", memoryTurn=True, images=True):
    return TaskRequest(
        messages=(MessageInput(
            origin=MessageOrigin(chatID=chatID, userID=42, messageID=7, sender="alice"),
            text="当前问题",
            replyText="引用原文 https://example.com",
            replySender="bob",
            images=({"data": "image-data", "mimeType": "image/jpeg"},) if images else (),
            imageNotes=("[图片下载失败]",),
            extraBlocks=((1, "扩展", "扩展内容"),),
            memoryTurn=MemoryTurn(currentText="当前问题", replyText="引用原文") if memoryTurn else None,
        ),),
        includeContext=includeContext,
    )


def _batch(*operations, end=True) -> str:
    """一次合法的模型输出。"""
    payload = json.dumps({"operations": list(operations), "end": end}, ensure_ascii=False)
    return f"<OPERATIONS>\n{payload}\n</OPERATIONS>"


def _message(text: str) -> dict:
    return {"op": "message", "text": text}


def _memoryAdd(content: str, **fields) -> dict:
    return {
        "op": "memory_action",
        "action": "add",
        "scope_type": "global",
        "scope_id": "global",
        "content": content,
        **fields,
    }


def _probeCapability(name: str, handled: list) -> Capability:
    """一种测试用能力：任何参数都合法，处理时记下操作和任务信息。"""

    async def _validate(args, task):
        return None

    async def _handle(operation, task):
        handled.append((operation, task))
        return OperationResult(status=OperationStatus.DONE, modelText="ok")

    return Capability(
        name=name,
        describe=lambda task: f"【{name}】测试能力",
        validate=_validate,
        handle=_handle,
    )


@pytest.fixture
def modelEnv(monkeypatch, contextStore):
    """
    替换 task 模块里的模型输入准备与模型请求。

    env.outputs 是按调用顺序给出的模型输出；用到最后一项后一直重复它。
    默认只有一项：不做任何操作、直接结束。
    项是异常实例时，该次请求抛出它。env.requests 记录每次请求收到的参数。
    """
    env = SimpleNamespace()
    # 真实 ModelInput：压缩器构造时要读它的字段估算输入体量（短内容不会触发压缩）
    env.modelInput = ModelInput(
        systemMessages=["系统指令"], userContent="用户输入",
        model="test-model", maxTokens=1024, temperature=0.7,
    )
    env.prepare = AsyncMock(return_value=env.modelInput)
    env.outputs = [_batch()]
    env.requests = []
    env.log = AsyncMock()

    async def _requestModelOutput(modelInput, *, instructions, appendix=""):
        env.requests.append(SimpleNamespace(
            modelInput=modelInput, instructions=instructions, appendix=appendix,
        ))
        output = env.outputs.pop(0) if len(env.outputs) > 1 else env.outputs[0]
        if isinstance(output, Exception):
            raise output
        return output

    monkeypatch.setattr(taskModule, "prepareModelInput", env.prepare)
    monkeypatch.setattr(taskModule, "requestModelOutput", _requestModelOutput)
    monkeypatch.setattr(taskModule, "listCapabilities", lambda: [])
    monkeypatch.setattr(taskModule, "logSystemEvent", env.log)
    # 聊天补入读取隔离为「无积压」：不碰真聊天库；补入行为由专门用例覆写此 mock
    env.syncFetch = AsyncMock(return_value=([], 0, 0))
    monkeypatch.setattr(taskModule, "loadMessagesSince", env.syncFetch)
    monkeypatch.setattr("utils.llm.operation.loop.logSystemEvent", AsyncMock())
    return env




# ============================================================================
# TaskRequest
# ============================================================================

@pytest.mark.parametrize("replySender, expected", [
    ("bob", "<@bob>"), ("张三", "<@张三>"), ("未知用户", "<未知用户>"),
])
def test_request_renders_reply_without_losing_original(replySender, expected):
    message = MessageInput(
        origin=MessageOrigin(chatID="100", userID=42, messageID=7, sender="alice"), text="当前",
        replyText="原文" * 400, replySender=replySender,
    )
    request = TaskRequest(messages=(message,))
    truncated = "原文" * 400
    truncated = truncated[:300] + "……"
    assert f"[引用的消息]\n{expected} {truncated}" in request.userMessage
    assert "[当前用户消息]\n<@alice> 当前" in request.userMessage
    assert "原文" * 151 not in request.userMessage
    assert message.replyText == "原文" * 400
    assert request.displayPairs == [{"replyLine": f"{expected} {truncated}", "currentText": "当前"}]


def test_request_keeps_message_pairs_in_order():
    request = TaskRequest(messages=(
        MessageInput(
            origin=MessageOrigin(chatID="100", userID=42, messageID=7, sender="alice"),
            text="看看 https://current.example", replyText="帮我总结 https://reply.example", replySender="bob",
            imageNotes=("[图片下载失败]",),
        ),
        MessageInput(origin=MessageOrigin(chatID="100", userID=42, messageID=8, sender="alice"), text="再问一句"),
    ))
    assert request.displayPairs == [
        {"replyLine": "<@bob> 帮我总结 https://reply.example", "currentText": "[图片下载失败]\n看看 https://current.example"},
        {"replyLine": "", "currentText": "再问一句"},
    ]
    assert request.userMessage.endswith("再问一句")
    assert request.origin is request.messages[-1].origin
    assert request.triggerMessageID == 8


def test_request_display_heading_and_images():
    request = TaskRequest(messages=(MessageInput(
        origin=MessageOrigin(chatID="100", userID=42, messageID=7, sender="alice"), text="文本",
        images=({"data": "x"},),
    ),))
    assert request.displayOriginalMsg == "@alice：[附带 1 张图片]\n文本"


def test_request_display_blocks_prefix_counts_images_of_whole_batch():
    """前缀只放图片标注，张数按整批消息合计；下载失败的说明留在各自的正文里"""
    request = TaskRequest(messages=(
        MessageInput(
            origin=MessageOrigin(chatID="100", userID=42, messageID=7, sender="alice"),
            text="看图", replyText="原文", replySender="bob",
            images=({"data": "x"}, {"data": "y"}),
            imageNotes=("[图片下载失败]",),
        ),
        MessageInput(
            origin=MessageOrigin(chatID="100", userID=42, messageID=8, sender="alice"),
            text="再问一句",
            images=({"data": "z"},),
        ),
    ))

    blocks = request.displayBlocks

    assert isinstance(blocks, DisplayBlocks)
    assert blocks.prefix == "[附带 3 张图片]"
    assert blocks.pairs == [
        {"replyLine": "<@bob> 原文", "currentText": "[图片下载失败]\n看图"},
        {"replyLine": "", "currentText": "再问一句"},
    ]
    assert blocks.pairs == request.displayPairs


def test_request_display_blocks_without_images_has_empty_prefix():
    """没有下载到图片时前缀为空，即使消息带着图片下载失败的说明"""
    request = TaskRequest(messages=(MessageInput(
        origin=MessageOrigin(chatID="100", userID=42, messageID=7, sender="alice"),
        text="文本", replyText="原文", replySender="bob",
        imageNotes=("[图片下载失败]",),
    ),))

    blocks = request.displayBlocks

    assert blocks.prefix == ""
    assert blocks.pairs == [{"replyLine": "<@bob> 原文", "currentText": "[图片下载失败]\n文本"}]
    assert blocks.pairs == request.displayPairs




# ============================================================================
# runRequest
# ============================================================================

async def test_run_task_prepares_model_input_from_request(modelEnv):
    """没有反馈时，请求里的消息、身份、图片、记忆查询和扩展块原样用于准备模型输入"""
    request = _request(includeContext=True)

    outcome = await runRequest(request, capabilities=[])

    assert outcome.status == TaskStatus.COMPLETED
    modelEnv.prepare.assert_awaited_once_with(
        request.userMessage,
        "100",
        includeContext=True,
        userID=42,
        images=[{"data": "image-data", "mimeType": "image/jpeg"}],
        memoryQuery=request.memoryQuery,
        extraBlocks=[(1, "扩展", "扩展内容")],
        feedback="",
    )


async def test_run_task_passes_none_when_request_has_no_images_or_memory_turn(modelEnv):
    request = _request(memoryTurn=False, images=False)

    await runRequest(request, capabilities=[], feedback="补充条件")

    kwargs = modelEnv.prepare.await_args.kwargs
    assert kwargs["images"] is None
    assert kwargs["memoryQuery"] is None


async def test_run_task_passes_feedback_to_input_preparation(modelEnv):
    """反馈原样交给输入准备层（拼接由准备层负责）；保存的请求不变"""
    request = _request(includeContext=True)
    originalMessage = request.userMessage

    await runRequest(request, capabilities=[], feedback="  补充条件  ")

    args, kwargs = modelEnv.prepare.await_args
    assert args[0] == originalMessage
    assert kwargs["feedback"] == "  补充条件  "
    assert kwargs["memoryQuery"] == request.memoryQuery
    assert kwargs["memoryQuery"].feedbackText == ""
    assert request.userMessage == originalMessage
    assert request.memoryQuery.feedbackText == ""


async def test_run_task_identity_comes_from_request(modelEnv):
    """能力拿到的 chatID / userID / 触发消息 ID 来自请求，chatID 统一为字符串"""
    handled = []
    modelEnv.outputs = [_batch({"op": "probe", "chat_id": "999", "user_id": "999"})]
    request = _request(includeContext=True, chatID=-100123)

    outcome = await runRequest(request, capabilities=[_probeCapability("probe", handled)])

    assert outcome.status == TaskStatus.COMPLETED
    [(operation, task)] = handled
    assert operation.args == {"chat_id": "999", "user_id": "999"}
    assert task.chatID == "-100123"
    assert task.userID == 42
    assert task.triggerMessageID == 7
    assert task.includeContext is True
    assert str(UUID(task.taskID)) == task.taskID
    assert outcome.taskID == task.taskID
    assert str(UUID(outcome.contextID)) == outcome.contextID


async def test_run_request_bot_reaches_task_info(modelEnv):
    """runRequest 的 bot 参数进入任务信息：能力（如工具审批投卡）主动发消息要用"""
    handled = []
    modelEnv.outputs = [_batch({"op": "probe"})]
    bot = SimpleNamespace(send_message=AsyncMock())

    outcome = await runRequest(
        _request(), capabilities=[_probeCapability("probe", handled)], bot=bot,
    )

    assert outcome.status == TaskStatus.COMPLETED
    [(_, task)] = handled
    assert task.bot is bot


async def test_run_task_prepare_failure_is_reported_in_outcome(modelEnv):
    """准备模型输入抛异常时不向外抛：任务失败，error 是原异常，没有请求过模型"""
    error = RuntimeError("context unavailable")
    modelEnv.prepare.side_effect = error

    outcome = await runRequest(_request(), capabilities=[])

    assert outcome.status == TaskStatus.FAILED
    assert outcome.error is error
    assert outcome.detail == "准备模型输入失败：RuntimeError"
    assert outcome.records == ()
    assert outcome.modelCalls == 0
    assert modelEnv.requests == []


async def test_run_task_model_request_failure_is_reported_in_outcome(modelEnv):
    error = TimeoutError("provider timeout")
    modelEnv.outputs = [error]

    outcome = await runRequest(_request(), capabilities=[])

    assert outcome.status == TaskStatus.FAILED
    assert outcome.error is error
    assert outcome.modelCalls == 1


async def test_run_task_appends_registered_capabilities(modelEnv, monkeypatch):
    """登记的外部能力追加在调用方能力之后，模型可以直接使用"""
    handled = []
    callerCapability = _probeCapability("caller", handled)
    externalCapability = _probeCapability("external", handled)
    monkeypatch.setattr(taskModule, "listCapabilities", lambda: [externalCapability])
    modelEnv.outputs = [_batch({"op": "external", "query": "x"}, {"op": "caller"})]

    outcome = await runRequest(_request(), capabilities=[callerCapability])

    assert outcome.status == TaskStatus.COMPLETED
    assert [operation.name for operation, _ in handled] == ["external", "caller"]
    instructionText = "\n".join(modelEnv.requests[0].instructions)
    assert instructionText.index("【caller】测试能力") < instructionText.index("【external】测试能力")


def _longTextCapability(name: str, text: str) -> Capability:
    """任何参数都合法、交回固定长文字的能力（模拟返回超长结果的工具）。"""
    async def _validate(args, task):
        return None

    async def _handle(operation, task):
        return OperationResult(status=OperationStatus.DONE, modelText=text)

    return Capability(name=name, describe=lambda task: f"【{name}】长结果能力", validate=_validate, handle=_handle)


@pytest.mark.parametrize("capacity, effectiveCapacity", [
    (0, LLM_COMPACT_DEFAULT_CAPACITY_CHARS), (40000, 40000), (3000, 3000),
])
def test_resultHeadMaxCharsDerivesFromCapacity(monkeypatch, capacity, effectiveCapacity):
    """开头上限 = 输入容量 × 比例；未配置容量（0）时按默认容量算，容量放宽时跟着放宽"""
    monkeypatch.setattr(taskModule, "getContextInputCapacityChars", lambda: capacity)

    assert taskModule._resultHeadMaxChars() == int(effectiveCapacity * LLM_RESULT_HEAD_RATIO)


async def test_runTaskOffersReadCapabilityWithPageLimitFromCapacity(modelEnv, monkeypatch):
    """read 能力总是提供给模型，页长按容量推出；读取不存在的序号得到明确失败并交还模型"""
    monkeypatch.setattr(taskModule, "getContextInputCapacityChars", lambda: 40000)
    pageLimit = int(40000 * LLM_RESULT_HEAD_RATIO) - _PAGE_OVERHEAD_CHARS
    modelEnv.outputs = [_batch({"op": "read", "operation": 1}), _batch()]

    outcome = await runRequest(_request(), capabilities=[])

    assert outcome.status == TaskStatus.COMPLETED
    instructionText = "\n".join(modelEnv.requests[0].instructions)
    assert "【read】" in instructionText
    assert f"默认及最大 {pageLimit}" in instructionText
    [record] = outcome.records
    assert record.operation.name == "read"
    assert record.result.status == OperationStatus.FAILED
    assert "还不存在" in record.result.modelText
    assert "还不存在" in modelEnv.requests[1].appendix


async def test_runRequestSplitsLongResultAndKeepsMaterialInStore(modelEnv, contextStore):
    """端到端：超过开头上限的结果只把开头交给模型，全文进存储（密文落盘由 test_store 覆盖），内存记录剥离全文"""
    text = "材" * (_DEFAULT_HEAD_MAX + 5000)
    modelEnv.outputs = [_batch({"op": "long"})]

    outcome = await runRequest(_request(), capabilities=[_longTextCapability("long", text)])

    assert outcome.status == TaskStatus.COMPLETED
    [record] = outcome.records
    assert record.result.modelText == "材" * _DEFAULT_HEAD_MAX
    assert record.result.material == ""
    assert record.result.materialChars == len(text)
    assert await contextStore.readMaterial(outcome.contextID, outcome.taskID, 1) == {
        "material": text, "materialChars": len(text),
    }


async def test_runRequestLongResultIsReadableThroughReadOperation(modelEnv):
    """流程：长结果 → 记录附读取提示 → 模型按提示 read → 读回原文切片，任务正常结束"""
    headMax = _DEFAULT_HEAD_MAX
    text = "".join(str(i % 10) for i in range(headMax + 5000))
    # read 所在批次带结束信号：读成功即任务完成，第三轮不会发生
    modelEnv.outputs = [
        _batch({"op": "long"}, end=False), _batch({"op": "read", "operation": 1, "offset": headMax}),
    ]

    outcome = await runRequest(_request(), capabilities=[_longTextCapability("long", text)])

    assert outcome.status == TaskStatus.COMPLETED
    assert outcome.modelCalls == 2
    hint = json.dumps({"op": "read", "operation": 1, "offset": headMax}, ensure_ascii=False)
    assert (
        f"  [结果过长：以上是前 {headMax} 字，完整内容共 {len(text)} 字已保存；继续读取：{hint}]"
        in modelEnv.requests[1].appendix
    )
    first, second = outcome.records
    assert first.result.material == ""
    assert second.operation.name == "read"
    assert second.result.status == OperationStatus.DONE
    last = len(text) - 1
    assert second.result.modelText == (
        f"[#1 的第 {headMax}–{last} 字（从 0 计；材料共 {len(text)} 字）]\n{text[headMax:]}\n[已到材料末尾]"
    )


async def test_runRequestReadsMaterialSavedByEarlierTask(modelEnv):
    """跨任务：共享上下文的后续任务按历史块里的读取提示，读回前一个任务保存的材料"""
    headMax = _DEFAULT_HEAD_MAX
    text = "".join(str(i % 10) for i in range(headMax + 500))
    modelEnv.outputs = [_batch({"op": "long"})]
    first = await runRequest(_request(includeContext=True), capabilities=[_longTextCapability("long", text)])
    assert first.status == TaskStatus.COMPLETED

    modelEnv.outputs = [_batch({"op": "read", "operation": 1, "task": first.taskID, "offset": headMax})]
    second = await runRequest(_request(includeContext=True), capabilities=[])

    assert second.status == TaskStatus.COMPLETED
    # 历史块里的读取提示带任务 ID，后续任务照抄即可
    [historyText] = [
        block[2] for block in modelEnv.prepare.await_args.kwargs["extraBlocks"]
        if block[2].startswith("<WORK_CONTEXT_HISTORY>")
    ]
    hint = json.dumps({"op": "read", "task": first.taskID, "operation": 1}, ensure_ascii=False)
    assert hint in historyText
    [record] = second.records
    assert record.result.status == OperationStatus.DONE
    assert record.result.modelText.split("\n")[1] == text[headMax:]


async def test_run_task_reads_registered_capabilities_per_task(modelEnv, monkeypatch):
    """外部能力在每个任务开始时读取，而不是模块加载时固定下来"""
    handled = []
    registered = []
    monkeypatch.setattr(taskModule, "listCapabilities", lambda: list(registered))
    modelEnv.outputs = [_batch({"op": "external"}), _batch()]

    first = await runRequest(_request(), capabilities=[])
    registered.append(_probeCapability("external", handled))
    modelEnv.outputs = [_batch({"op": "external"})]
    second = await runRequest(_request(), capabilities=[])

    assert first.status == TaskStatus.COMPLETED
    assert first.modelCalls == 2
    assert second.status == TaskStatus.COMPLETED
    assert second.modelCalls == 1
    assert len(handled) == 1


async def test_run_task_prepares_model_input_once_and_reuses_it(modelEnv):
    """多轮任务只准备一次模型输入；后续请求复用它，只有操作记录在变"""
    handled = []
    modelEnv.outputs = [
        _batch({"op": "probe", "step": 1}, end=False),
        _batch({"op": "probe", "step": 2}, end=False),
        _batch(),
    ]

    outcome = await runRequest(_request(), capabilities=[_probeCapability("probe", handled)])

    assert outcome.status == TaskStatus.COMPLETED
    assert outcome.modelCalls == 3
    assert modelEnv.prepare.await_count == 1
    assert all(request.modelInput is modelEnv.modelInput for request in modelEnv.requests)
    assert modelEnv.requests[0].appendix == ""
    assert "<OPERATION_LOG>" in modelEnv.requests[1].appendix
    assert '"step": 1' in modelEnv.requests[1].appendix
    assert '"step": 2' in modelEnv.requests[2].appendix
    assert modelEnv.requests[0].instructions == modelEnv.requests[2].instructions




async def test_runRequestPersistsResultsAndFinalState(modelEnv, contextStore):
    handled = []
    modelEnv.outputs = [_batch({"op": "probe", "value": "参数"})]

    outcome = await runRequest(_request(), capabilities=[_probeCapability("probe", handled)])

    records = await contextStore.readRecords(outcome.contextID)
    assert records[0]["status"] == "done"
    assert records[0]["content"]["args"] == {"value": "参数"}
    rows = await contextStore._db.run(lambda conn: [dict(row) for row in conn.execute("SELECT * FROM tasks")])
    assert [(row["taskID"], row["status"], row["modelCalls"]) for row in rows] == [
        (outcome.taskID, "completed", 1),
    ]


@pytest.mark.parametrize("stage", ["initialize", "createContext", "createTask"])
async def test_runRequestStorageFailureBlocksModel(modelEnv, contextStore, monkeypatch, stage):
    error = OSError("storage unavailable")
    monkeypatch.setattr(contextStore, stage, AsyncMock(side_effect=error))

    outcome = await runRequest(_request(), capabilities=[])

    assert outcome.status == TaskStatus.FAILED
    assert outcome.error is error
    modelEnv.prepare.assert_not_awaited()
    assert modelEnv.requests == []


async def test_runRequestFinalWriteFailurePreservesExecutedResult(modelEnv, contextStore, monkeypatch):
    handled = []
    modelEnv.outputs = [_batch({"op": "probe"})]
    monkeypatch.setattr(contextStore, "finishTask", AsyncMock(side_effect=OSError("disk full")))

    outcome = await runRequest(_request(), capabilities=[_probeCapability("probe", handled)])

    assert outcome.status == TaskStatus.FAILED
    assert len(handled) == 1
    assert outcome.records[0].result.status == OperationStatus.DONE
    assert (await contextStore.readRecords(outcome.contextID))[0]["status"] == "done"


@pytest.mark.parametrize("stage", ["createTask", "prepare", "operation", "finishTask"])
async def test_runRequestCancellationFinishesStoredTask(modelEnv, contextStore, monkeypatch, stage):
    """在创建、准备、执行和结束写入处取消，任务终态与实际模型调用次数保持一致。"""
    entered = asyncio.Event()
    release = asyncio.Event()
    handled = []
    capability = _probeCapability("probe", handled)

    if stage in {"createTask", "finishTask"}:
        original = getattr(contextStore, stage)

        async def delayed(*args, **kwargs):
            entered.set()
            await release.wait()
            return await original(*args, **kwargs)

        monkeypatch.setattr(contextStore, stage, delayed)
    elif stage == "prepare":
        async def prepare(*args, **kwargs):
            entered.set()
            await release.wait()
        modelEnv.prepare.side_effect = prepare
    else:
        async def handle(operation, task):
            entered.set()
            await release.wait()
            return OperationResult(status=OperationStatus.DONE)
        capability = Capability(name="probe", describe=capability.describe, validate=capability.validate, handle=handle)
        modelEnv.outputs = [_batch({"op": "probe"})]

    pending = asyncio.create_task(runRequest(_request(), capabilities=[capability]))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        pending.cancel()
        await asyncio.sleep(0)
        pending.cancel()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(pending, 2)

    rows = await contextStore._db.run(lambda conn: [dict(row) for row in conn.execute("SELECT * FROM tasks")])
    assert len(rows) == 1
    assert rows[0]["status"] == ("completed" if stage == "finishTask" else "interrupted")
    assert rows[0]["modelCalls"] == (1 if stage in {"operation", "finishTask"} else 0)
    if stage == "operation":
        assert (await contextStore.readRecords(rows[0]["contextID"]))[0]["status"] == "uncertain"


async def test_runRequestUsesGivenTaskIDAndGeneratesWithout(modelEnv, contextStore):
    """入口预生成的 taskID 直接用于本次执行；审核重试不传参数，自动拿到新 ID。"""
    first = await runRequest(_request(), capabilities=[], taskID="preset-task-id")
    second = await runRequest(_request(), capabilities=[])

    assert first.taskID == "preset-task-id"
    assert second.taskID and second.taskID != "preset-task-id"


async def test_runRequestSharedContextReusedForIncludeContext(modelEnv, contextStore):
    """includeContext=True 的请求共享聊天的当前上下文；False 的请求各自新建。"""
    sharedFirst = await runRequest(_request(includeContext=True), capabilities=[])
    sharedSecond = await runRequest(_request(includeContext=True), capabilities=[])
    alone = await runRequest(_request(includeContext=False), capabilities=[])

    assert sharedFirst.contextID == sharedSecond.contextID
    assert alone.contextID != sharedFirst.contextID
    rows = await contextStore._db.run(lambda conn: [dict(row) for row in conn.execute("SELECT * FROM currentContexts")])
    assert [row["chatID"] for row in rows] == ["100"]
    assert rows[0]["contextID"] == sharedFirst.contextID

    # 独立上下文不建执行门，只有共享上下文留下门条目
    from utils.llm.context import runtime
    assert set(runtime._contextGates) == {sharedFirst.contextID}

    # 每个任务开始时记一条 INFO，标明共享还是独立上下文
    starts = [logged.args[1] for logged in modelEnv.log.await_args_list if logged.args[0] == "LLM 任务开始"]
    assert len(starts) == 3
    assert sum("共享上下文" in line for line in starts) == 2
    assert sum("独立上下文" in line for line in starts) == 1


async def test_runRequestSerializesSharedContext(modelEnv, contextStore):
    """同一上下文的任务串行：第二个任务的输入准备在第一个任务结束写入之后才开始。"""
    events = []
    entered = asyncio.Event()
    release = asyncio.Event()

    async def handle(operation, task):
        events.append("first-handle")
        entered.set()
        await release.wait()
        return OperationResult(status=OperationStatus.DONE)

    capability = Capability(
        name="probe", describe=lambda task: "【probe】测试能力",
        validate=_probeCapability("probe", []).validate, handle=handle,
    )
    modelEnv.outputs = [_batch({"op": "probe"})]

    # 直接返回模型输入而不是回敲原 mock：给 side_effect 设包装会让原 mock 再触发包装，无限递归
    async def secondPrepare(*args, **kwargs):
        events.append("second-prepare")
        return modelEnv.modelInput

    first = asyncio.create_task(runRequest(_request(includeContext=True), capabilities=[capability]))
    await asyncio.wait_for(entered.wait(), 2)
    # 第一个任务的模型输出已消费（卡在处理中）；排队的第二个任务改用直接结束的输出
    modelEnv.outputs = [_batch()]
    modelEnv.prepare.side_effect = secondPrepare
    second = asyncio.create_task(runRequest(_request(includeContext=True), capabilities=[]))

    await asyncio.sleep(0.05)
    assert events == ["first-handle"], "第一个任务未结束时，排队任务不应开始准备输入"

    release.set()
    firstOutcome, secondOutcome = await asyncio.gather(first, second)
    assert firstOutcome.status == TaskStatus.COMPLETED
    assert secondOutcome.status == TaskStatus.COMPLETED
    assert events == ["first-handle", "second-prepare"]


async def test_runRequestStopInvalidatesQueuedRequest(modelEnv, contextStore):
    """停止运行中的任务时，同上下文排队未开始的请求作废：返回 STOPPED 且不留任务记录。"""
    from utils.llm.context.runtime import listRunningTasks, stopTask

    entered = asyncio.Event()
    release = asyncio.Event()

    async def handle(operation, task):
        entered.set()
        await release.wait()
        return OperationResult(status=OperationStatus.DONE)

    capability = Capability(
        name="probe", describe=lambda task: "【probe】测试能力",
        validate=_probeCapability("probe", []).validate, handle=handle,
    )
    # end=False：操作在停止信号到来时进行中（不打断），返回后续跑在循环顶部停下
    modelEnv.outputs = [_batch({"op": "probe"}, end=False)]

    first = asyncio.create_task(runRequest(_request(includeContext=True), capabilities=[capability]))
    await asyncio.wait_for(entered.wait(), 2)
    second = asyncio.create_task(runRequest(_request(includeContext=True), capabilities=[]))
    await asyncio.sleep(0.05)

    stoppedID = stopTask(listRunningTasks()[0]["taskID"])
    release.set()
    firstOutcome, secondOutcome = await asyncio.gather(first, second)

    assert stoppedID == firstOutcome.taskID
    assert firstOutcome.status == TaskStatus.STOPPED
    assert secondOutcome.status == TaskStatus.STOPPED
    assert "排队" in secondOutcome.detail
    modelEnv.prepare.assert_awaited_once(), "排队的请求作废后不应准备模型输入"

    rows = await contextStore._db.run(lambda conn: [dict(row) for row in conn.execute("SELECT * FROM tasks")])
    assert [row["taskID"] for row in rows] == [firstOutcome.taskID]
    assert rows[0]["status"] == "stopped"


async def test_runRequestInjectsPersistedHistoryIntoModelInput(modelEnv, contextStore):
    """共享上下文的后续任务把前序任务的操作记录作为扩展块注入模型输入。"""
    from utils.llm.config import ContextTier

    handled = []
    modelEnv.outputs = [_batch({"op": "probe", "value": "第一次"})]
    firstOutcome = await runRequest(
        _request(includeContext=True), capabilities=[_probeCapability("probe", handled)],
    )
    assert firstOutcome.status == TaskStatus.COMPLETED

    modelEnv.prepare.reset_mock()
    modelEnv.outputs = [_batch()]
    await runRequest(_request(includeContext=True), capabilities=[])

    kwargs = modelEnv.prepare.await_args.kwargs
    assert kwargs["extraBlocks"][0] == (1, "扩展", "扩展内容")
    tier, source, text = kwargs["extraBlocks"][1]
    assert (tier, source) == (ContextTier.LOW_TRUST, "工作上下文")
    assert "<WORK_CONTEXT_HISTORY>" in text
    assert "#1 probe → 已完成" in text
    assert "第一次" in text


async def test_runRequestHistoryReadFailureDegradesToNoBlock(modelEnv, contextStore, monkeypatch):
    """历史读取失败不阻断任务：按无历史继续，扩展块保持请求原样并记 WARNING。"""
    from utils.llm import task as taskModule

    historyLog = AsyncMock()
    monkeypatch.setattr(taskModule, "logSystemEvent", historyLog)
    monkeypatch.setattr(contextStore, "readRecords", AsyncMock(side_effect=OSError("unreadable")))

    outcome = await runRequest(_request(includeContext=True), capabilities=[])

    assert outcome.status == TaskStatus.COMPLETED
    assert modelEnv.prepare.await_args.kwargs["extraBlocks"] == [(1, "扩展", "扩展内容")]
    # task 命名空间还会记「任务开始」等正常日志；这里只认降级 WARNING 恰好一条
    degradations = [
        call for call in historyLog.await_args_list
        if "历史读取失败" in call.args[0]
    ]
    assert len(degradations) == 1


# --- 原聊天按位置补新 ---

def _chatSyncMessage(content):
    from datetime import datetime
    return {
        "id": 9, "telegramMessageID": 77, "direction": "incoming",
        "sender": "alice", "content": content,
        "timestamp": datetime(2026, 10, 25, 12, 0, 0),
    }


async def test_runRequestFetchesChatSyncWindowIntoAppendix(modelEnv, contextStore):
    """首补：新上下文从 0 取最近窗口，触发消息按 tgID 排除，取后推进位置"""
    modelEnv.syncFetch.side_effect = None
    modelEnv.syncFetch.return_value = ([_chatSyncMessage("中途插话")], 0, 9)

    outcome = await runRequest(_request(includeContext=True), capabilities=[])

    assert outcome.status == TaskStatus.COMPLETED
    modelEnv.syncFetch.assert_awaited_once_with(
        "100", 0, 30,
        excludeTelegramIDs=(7,), excludeRowIDs=[],
    )
    assert "<RECENT_CHAT_HISTORY>" in modelEnv.requests[0].appendix
    assert "中途插话" in modelEnv.requests[0].appendix
    assert await contextStore.readChatSyncID(outcome.contextID) == 9


async def test_runRequestSkipsChatSyncWhenNoBacklog(modelEnv):
    """无积压：不追加补入块，位置保持不动"""
    modelEnv.syncFetch.return_value = ([], 0, 0)

    outcome = await runRequest(_request(includeContext=True), capabilities=[])

    assert outcome.status == TaskStatus.COMPLETED
    assert "<RECENT_CHAT_HISTORY>" not in modelEnv.requests[0].appendix


async def test_runRequestAdvancesChatSyncBetweenModelCalls(modelEnv, contextStore):
    """续补：两次调用各补一段，第二次从第一次覆盖的位置起读"""
    modelEnv.outputs = [
        _batch({"op": "probe", "value": "一"}, end=False),
        _batch(),
    ]
    modelEnv.syncFetch.side_effect = [
        ([_chatSyncMessage("第一段")], 0, 3),
        ([_chatSyncMessage("第二段")], 0, 5),
    ]
    handled = []

    outcome = await runRequest(
        _request(includeContext=True), capabilities=[_probeCapability("probe", handled)],
    )

    assert outcome.status == TaskStatus.COMPLETED
    assert modelEnv.syncFetch.await_args_list[0].args[1] == 0
    assert modelEnv.syncFetch.await_args_list[1].args[1] == 3
    assert "第一段" in modelEnv.requests[0].appendix
    assert "第二段" in modelEnv.requests[1].appendix
    assert await contextStore.readChatSyncID(outcome.contextID) == 5


async def test_runRequestExcludesLiveSentMessageFromChatSync(modelEnv):
    """任务运行中已发送的发言按记录 ID 排除，下轮补入不再重复呈现"""
    async def _validate(args, task):
        return None

    async def _handle(operation, task):
        return OperationResult(status=OperationStatus.DONE, modelText="已发送", chatRowID=5)

    sentCapability = Capability(
        name="probe", describe=lambda task: "【probe】", validate=_validate, handle=_handle,
    )
    modelEnv.outputs = [
        _batch({"op": "probe", "value": "一"}, end=False),
        _batch(),
    ]

    outcome = await runRequest(_request(includeContext=True), capabilities=[sentCapability])

    assert outcome.status == TaskStatus.COMPLETED
    assert modelEnv.syncFetch.await_args_list[0].kwargs["excludeRowIDs"] == []
    assert modelEnv.syncFetch.await_args_list[1].kwargs["excludeRowIDs"] == [5]


async def test_runRequestDropsSyncBlockWhenPositionCannotAdvance(modelEnv, contextStore, monkeypatch):
    """位置推进失败丢弃本块：本轮不补，下轮从原位置重读（宁晚勿重）"""
    modelEnv.syncFetch.return_value = ([_chatSyncMessage("插话")], 0, 9)
    monkeypatch.setattr(contextStore, "advanceChatSync", AsyncMock(return_value=False))

    outcome = await runRequest(_request(includeContext=True), capabilities=[])

    assert outcome.status == TaskStatus.COMPLETED
    assert "<RECENT_CHAT_HISTORY>" not in modelEnv.requests[0].appendix
    assert await contextStore.readChatSyncID(outcome.contextID) == 0


async def test_runRequestChatSyncFailureDegradesToEmptyBlock(modelEnv, monkeypatch):
    """补入读取故障降级为空块并记 WARNING，不阻断模型调用"""
    modelEnv.syncFetch.side_effect = OSError("chat history unreadable")

    outcome = await runRequest(_request(includeContext=True), capabilities=[])

    assert outcome.status == TaskStatus.COMPLETED
    assert "<RECENT_CHAT_HISTORY>" not in modelEnv.requests[0].appendix
    degradations = [
        call for call in modelEnv.log.await_args_list
        if "补入失败" in call.args[0]
    ]
    assert len(degradations) == 1


async def test_runRequestSkipsChatSyncForIndependentContext(modelEnv):
    """独立上下文（includeContext=False）不接补入"""
    outcome = await runRequest(_request(includeContext=False), capabilities=[])

    assert outcome.status == TaskStatus.COMPLETED
    modelEnv.syncFetch.assert_not_awaited()


async def test_runRequestForkKeepsInheritedChatSyncPosition(modelEnv, contextStore):
    """分叉继承父上下文的接入位置：父任务补过的消息不重补"""
    handled = []
    modelEnv.outputs = [
        _batch({"op": "probe", "value": "一"}, end=False),
        _batch(),
    ]
    modelEnv.syncFetch.side_effect = [([_chatSyncMessage("父任务期间")], 0, 9)]
    parent = await runRequest(
        _request(includeContext=True), capabilities=[_probeCapability("probe", handled)],
    )
    assert parent.status == TaskStatus.COMPLETED
    assert await contextStore.readChatSyncID(parent.contextID) == 9

    modelEnv.syncFetch.reset_mock()
    modelEnv.syncFetch.side_effect = [([], 0, 9)]
    outcome = await runRequest(
        _request(includeContext=True), capabilities=[],
        fork=_forkStart(parent.contextID, sourceTaskID=parent.taskID),
    )

    assert outcome.status == TaskStatus.COMPLETED
    assert modelEnv.syncFetch.await_args_list[0].args[1] == 9    # 从继承位置续读
    assert await contextStore.readChatSyncID(outcome.contextID) == 9


async def test_runRequestStoresRequestMetadataEncrypted(modelEnv, contextStore):
    """请求记录随任务创建写入加密 metadata 列，可解密还原触发请求"""
    import json
    from utils.core.crypto import decryptText

    outcome = await runRequest(_request(includeContext=True), capabilities=[])

    row = await contextStore._db.run(lambda conn: conn.execute(
        "SELECT metadata FROM tasks WHERE taskID=?", (outcome.taskID,),
    ).fetchone())
    assert isinstance(row[0], bytes)
    metadata = json.loads(decryptText(row[0]))
    assert metadata["chatID"] == "100"
    assert metadata["userID"] == 42
    assert metadata["triggerMessageID"] == 7
    assert "当前问题" in metadata["request"]
    assert metadata["includeContext"] is True


# --- 分叉重试（fork 模式） ---

def _forkStart(parentContextID: str, **overrides) -> "ForkStart":
    fields = {
        "parentContextID": parentContextID,
        "sourceTaskID": "parent-task",
        "sourceOperationIndex": 1,
        "modelInput": ModelInput(
            systemMessages=["系统指令"], userContent="原始问题",
            model="test-model", maxTokens=1024, temperature=0.7,
        ),
        "retryNote": "[管理员重试指示]\n重做这条发言",
    }
    fields.update(overrides)
    return ForkStart(**fields)


async def _seedParentRecord(store, contextID: str) -> None:
    await store.createTask(contextID, "parent-task")
    await store.beginOperation(contextID, "parent-task", 1, "message", {"text": "旧发言"})
    await store.finishOperation(contextID, "parent-task", 1, "done", {"modelText": "已发送"})


async def test_runRequestForkReusesSnapshotWithoutPrepare(modelEnv, contextStore):
    """fork 模式不重新准备输入：复用产生目标操作那次的输入、意图块接在 user 内容尾部、子上下文复制父记录"""
    parentContext = await contextStore.createContext("100", shared=False)
    await _seedParentRecord(contextStore, parentContext)
    fork = _forkStart(parentContext)
    modelEnv.outputs = [_batch()]

    outcome = await runRequest(_request(), capabilities=[], fork=fork)

    assert outcome.status == TaskStatus.COMPLETED
    modelEnv.prepare.assert_not_awaited()
    usedInput = modelEnv.requests[0].modelInput
    assert usedInput is not fork.modelInput  # dataclasses.replace 产出新对象，不改动登记的原输入
    assert usedInput.userContent == "原始问题\n\n[管理员重试指示]\n重做这条发言"
    assert usedInput.systemMessages == ["系统指令"]

    # 子上下文复制父上下文到分叉位置为止，不是聊天当前上下文
    assert outcome.contextID != parentContext
    copied = await contextStore.readRecords(outcome.contextID)
    assert [row["position"] for row in copied] == [1]
    assert copied[0]["taskID"] == "parent-task"


async def test_runRequestForkDoesNotQueueOnSharedSerial(modelEnv, contextStore, monkeypatch):
    """分叉得到的子上下文一次性使用：即使请求进共享上下文，也不建门排队"""
    from contextlib import asynccontextmanager

    parentContext = await contextStore.createContext("100", shared=True)
    await _seedParentRecord(contextStore, parentContext)
    realSlot = taskModule.executionSlot
    gatedFlags = []

    @asynccontextmanager
    async def spySlot(contextID, gated=True):
        gatedFlags.append(gated)
        async with realSlot(contextID, gated=gated) as valid:
            yield valid

    monkeypatch.setattr(taskModule, "executionSlot", spySlot)
    modelEnv.outputs = [_batch()]

    outcome = await runRequest(
        _request(includeContext=True), capabilities=[], fork=_forkStart(parentContext),
    )

    assert outcome.status == TaskStatus.COMPLETED
    assert gatedFlags == [False]


async def test_runRequestForkCarriesSourceIdentityAndInheritedPrefix(modelEnv, contextStore):
    """能力收到的任务带来源定位；分叉继承的记录进入首次调用附录供模型接续"""
    from utils.llm.operation.types import Operation, OperationRecord

    parentContext = await contextStore.createContext("100", shared=False)
    await _seedParentRecord(contextStore, parentContext)
    inherited = (OperationRecord(
        operation=Operation(index=1, name="message", args={"text": "旧发言"}, modelCall=1),
        result=OperationResult(status=OperationStatus.DONE, modelText="已发送"),
    ),)
    handled = []
    modelEnv.outputs = [_batch({"op": "probe", "value": "新发言"})]

    outcome = await runRequest(
        _request(),
        capabilities=[_probeCapability("probe", handled)],
        fork=_forkStart(parentContext, inheritedRecords=inherited, sourceTaskID="parent-task",
                        sourceOperationIndex=1),
    )

    assert outcome.status == TaskStatus.COMPLETED
    _, task = handled[0]
    assert task.sourceTaskID == "parent-task"
    assert task.sourceOperationIndex == 1
    assert "旧发言" in modelEnv.requests[0].appendix


# --- 工作上下文压缩（compact） ---

async def test_makeCompactorThresholdAndOneShot(contextStore, monkeypatch):
    """阈值按 system + 指令 + 附录的字符合计判断；一次压缩机会用掉后不再触发"""
    monkeypatch.setattr(taskModule, "getContextInputCapacityChars", lambda: 1000)
    contextID = await contextStore.createContext("100")
    modelInput = ModelInput(
        systemMessages=["a" * 100], userContent="b" * 100,
        model="test-model", maxTokens=16, temperature=0,
    )
    compactor = taskModule._makeCompactor(contextStore, contextID, "t1", modelInput)

    # baseLen=200，threshold=1000*0.8=800：合计 799 不触发，800 触发
    assert compactor.shouldCompact("c" * 599, "") is False
    assert compactor.shouldCompact("c" * 600, "") is True

    # 没有可压的前段（继承记录为空）时摘要不产出，一次机会随之耗尽
    result = await compactor.compact(Operation(index=1, name="compact", args={}), ())
    assert result.summary is None
    assert result.kept == ()
    assert compactor.shouldCompact("c" * 600, "") is False


async def test_makeCompactorIgnoresImagePayloads(contextStore, monkeypatch):
    """带图输入只按文本估长：base64 载荷不占文本容量，不把任务推向压缩阈值"""
    monkeypatch.setattr(taskModule, "getContextInputCapacityChars", lambda: 1000)
    contextID = await contextStore.createContext("100")
    modelInput = ModelInput(
        systemMessages=["a" * 100],
        userContent=[
            {"type": "image_base64", "data": "9" * 900, "mimeType": "image/jpeg"},
            {"type": "text", "text": "b" * 100},
        ],
        model="test-model", maxTokens=16, temperature=0,
    )
    compactor = taskModule._makeCompactor(contextStore, contextID, "t1", modelInput)

    # 图片 900 字符不计，baseLen=200 与纯文本输入相同；若误把 base64 计入
    # （len(str(list))），同样的附录长度就会越过阈值提前触发压缩
    assert compactor.shouldCompact("c" * 599, "") is False
    assert compactor.shouldCompact("c" * 600, "") is True


async def _compactFork(contextStore) -> "ForkStart":
    """父上下文两条记录 + 继承两条记录的分叉布局；小容量下首轮生成调用前就会压缩。"""
    parentContext = await contextStore.createContext("100")
    await contextStore.createTask(parentContext, "parent-task")
    for index in (1, 2):
        await contextStore.beginOperation(parentContext, "parent-task", index, "probe", {"step": index})
        await contextStore.finishOperation(
            parentContext, "parent-task", index, "done", {"modelText": f"结果{index}"},
        )
    inherited = tuple(
        OperationRecord(
            operation=Operation(index=index, name="probe", args={"step": index}),
            result=OperationResult(status=OperationStatus.DONE, modelText=f"结果{index}"),
        )
        for index in (1, 2)
    )
    return _forkStart(
        parentContext, inheritedRecords=inherited,
        sourceTaskID="parent-task", sourceOperationIndex=2,
    )


async def test_runRequestCompactSummarizesInheritedRecords(modelEnv, contextStore, monkeypatch):
    """输入超容量时压缩继承记录：发起摘要调用、操作记录换成摘要加尾部、持久层同步重排"""
    monkeypatch.setattr(taskModule, "getContextInputCapacityChars", lambda: 1)
    fork = await _compactFork(contextStore)
    modelEnv.outputs = ["用户请求查天气；第一步已完成。", _batch()]

    outcome = await runRequest(_request(), capabilities=[], fork=fork)

    assert outcome.status == TaskStatus.COMPLETED
    assert outcome.modelCalls == 2    # 摘要 1 次 + 生成 1 次
    summaryRequest, generateRequest = modelEnv.requests
    assert summaryRequest.modelInput.systemMessages == taskModule._COMPACT_SYSTEM_MESSAGES
    assert summaryRequest.instructions == []
    assert "#1 probe" in summaryRequest.modelInput.userContent
    assert "[前情摘要]" in generateRequest.appendix
    assert "用户请求查天气" in generateRequest.appendix
    assert "#1 probe" not in generateRequest.appendix    # 前段已折进摘要
    assert "#2 probe" in generateRequest.appendix        # 尾部保留原文
    # 压缩是真实操作记录：任务记录恰一条，序号接在继承序号之后
    [compactRecord] = outcome.records
    assert compactRecord.operation.name == "compact"
    assert compactRecord.operation.index == 3
    assert compactRecord.result.status == OperationStatus.DONE
    assert compactRecord.result.modelText == "用户请求查天气；第一步已完成。"
    # 持久层同步：子上下文 = 压缩操作行 + 保留的尾部行
    rows = await contextStore.readRecords(outcome.contextID)
    assert rows[0]["taskID"] == outcome.taskID
    assert rows[0]["operationIndex"] == 3
    assert rows[0]["status"] == "done"
    assert rows[0]["content"] == {
        "name": "compact", "args": {},
        "result": {"modelText": "用户请求查天气；第一步已完成。", "display": ""},
    }
    assert [row["operationIndex"] for row in rows[1:]] == [2]


async def test_runRequestCompactSummaryFailureContinuesUncompacted(modelEnv, contextStore, monkeypatch):
    """摘要调用失败不阻断任务：记 WARNING 后按原样继续，本任务不再尝试压缩"""
    monkeypatch.setattr(taskModule, "getContextInputCapacityChars", lambda: 1)
    fork = await _compactFork(contextStore)
    modelEnv.outputs = [RuntimeError("provider down"), _batch()]

    outcome = await runRequest(_request(), capabilities=[], fork=fork)

    assert outcome.status == TaskStatus.COMPLETED
    assert outcome.modelCalls == 2    # 摘要失败也计一次
    summaryRequest, generateRequest = modelEnv.requests
    assert "#1 probe" in summaryRequest.modelInput.userContent
    assert "#1 probe" in generateRequest.appendix    # 未压缩，附录仍是完整继承记录
    warnings = [
        call for call in modelEnv.log.await_args_list
        if call.args[0] == "LLM 工作上下文压缩摘要失败"
    ]
    assert len(warnings) == 1
    assert warnings[0].args[2] == LogLevel.WARNING
    # 持久层没有动过
    rows = await contextStore.readRecords(outcome.contextID)
    assert [row["operationIndex"] for row in rows] == [1, 2]


async def test_runRequestCompactStorageFailureFailsTask(modelEnv, contextStore, monkeypatch):
    """持久层压缩失败：任务失败并把原异常带回，生成调用没有发生"""
    monkeypatch.setattr(taskModule, "getContextInputCapacityChars", lambda: 1)
    fork = await _compactFork(contextStore)
    monkeypatch.setattr(contextStore, "compactContext", AsyncMock(side_effect=OSError("disk full")))
    modelEnv.outputs = ["摘要正文", _batch()]

    outcome = await runRequest(_request(), capabilities=[], fork=fork)

    assert outcome.status == TaskStatus.FAILED
    assert outcome.detail == "操作记录压缩失败"
    assert isinstance(outcome.error, OSError)
    assert len(modelEnv.requests) == 1    # 只有摘要调用，没有生成调用




# ============================================================================
# collectOutput
# ============================================================================

async def test_collect_output_collects_messages_and_memory_actions(modelEnv):
    """发言合并为一条回复，记忆操作作为 MemoryAction 交回；两者都没有被送出或执行"""
    modelEnv.outputs = [_batch(
        _message("  第一句  "),
        _memoryAdd("记住这件事", priority=2),
        _message("第二句"),
    )]

    result = await collectOutput(_request(includeContext=True))

    assert result.reply == "第一句\n\n第二句"
    assert len(result.memoryActions) == 1
    action = result.memoryActions[0]
    assert isinstance(action, MemoryAction)
    assert (action.action, action.scopeType, action.content, action.priority) == (
        "add", "global", "记住这件事", 2,
    )
    # 正常路径只允许「任务开始」这类 INFO 日志，不允许出现异常事件
    assert all(call.args[2] == LogLevel.INFO for call in modelEnv.log.await_args_list)


async def test_collect_output_reports_collected_operations_as_submitted(modelEnv):
    """收集到的发言在操作记录里是「已送审」，模型续跑时不会当作已经送达"""
    modelEnv.outputs = [_batch(_message("先说一句"), end=False), _batch()]

    result = await collectOutput(_request())

    assert result.reply == "先说一句"
    assert "#1 message → 已送审" in modelEnv.requests[1].appendix
    assert "已交给管理员审核" in modelEnv.requests[1].appendix


async def test_collect_output_collects_across_rounds(modelEnv):
    modelEnv.outputs = [
        _batch(_message("第一轮"), end=False),
        _batch(_memoryAdd("第二轮的记忆"), _message("第二轮")),
    ]

    result = await collectOutput(_request(includeContext=True))

    assert result.reply == "第一轮\n\n第二轮"
    assert [action.content for action in result.memoryActions] == ["第二轮的记忆"]


async def test_collect_output_without_message_returns_empty_reply(modelEnv):
    modelEnv.outputs = [_batch()]

    result = await collectOutput(_request(includeContext=True))

    assert result.reply == ""
    assert result.memoryActions == []


async def test_collect_output_context_off_offers_no_memory_capability(modelEnv):
    """不进聊天上下文的任务没有记忆操作能力：带记忆操作的整批不执行，也收集不到记忆操作"""
    modelEnv.outputs = [
        _batch(_message("不该被收集"), _memoryAdd("不该出现")),
        _batch(_message("回复")),
    ]

    result = await collectOutput(_request(includeContext=False))

    assert result.reply == "回复"
    assert result.memoryActions == []
    assert "memory_action" not in "\n".join(modelEnv.requests[0].instructions)
    assert "第 2 个操作（memory_action）：没有这个能力" in modelEnv.requests[1].appendix


async def test_collect_output_invalid_memory_action_rejects_whole_batch(modelEnv):
    """同批里有不合法的记忆操作时，这一批的发言也不收集；模型重新输出后才生效"""
    modelEnv.outputs = [
        _batch(_message("不该被收集"), _memoryAdd("伪造归属", scope_type="user", scope_id="999")),
        _batch(_message("回复"), _memoryAdd("用户事实", scope_type="user", scope_id="42")),
    ]

    result = await collectOutput(_request(includeContext=True))

    assert result.reply == "回复"
    assert [(action.scopeType, action.scopeID) for action in result.memoryActions] == [("user", "42")]
    assert "不属于当前请求" in modelEnv.requests[1].appendix


async def test_collect_output_passes_feedback_to_the_task(modelEnv):
    modelEnv.outputs = [_batch(_message("回复"))]
    request = _request(includeContext=True)

    result = await collectOutput(request, feedback="补充条件")

    assert result.reply == "回复"
    kwargs = modelEnv.prepare.await_args.kwargs
    assert kwargs["feedback"] == "补充条件"


async def test_collect_output_raises_original_error_when_prepare_fails(modelEnv):
    error = RuntimeError("context unavailable")
    modelEnv.prepare.side_effect = error

    with pytest.raises(RuntimeError) as excInfo:
        await collectOutput(_request())

    assert excInfo.value is error


async def test_collect_output_raises_original_error_when_model_request_fails(modelEnv):
    """请求模型失败时抛出原异常，之前轮次收集到的内容不交回"""
    error = TimeoutError("provider timeout")
    modelEnv.outputs = [_batch(_message("第一轮"), end=False), error]

    with pytest.raises(TimeoutError) as excInfo:
        await collectOutput(_request())

    assert excInfo.value is error


async def test_collect_output_returns_collected_content_when_limit_reached(modelEnv):
    """模型一直不给出结束信号：到调用上限后交回已收集的内容，并记一条 WARNING"""
    modelEnv.outputs = [
        _batch(_message("先说一句"), _memoryAdd("记住这件事"), end=False),
        "这段文字没有操作块",
    ]

    result = await collectOutput(_request(includeContext=True), logLabel="feedback retry")

    assert result.reply == "先说一句"
    assert [action.content for action in result.memoryActions] == ["记住这件事"]
    assert len(modelEnv.requests) == LLM_TASK_MAX_MODEL_CALLS
    unfinishedLogs = [
        call for call in modelEnv.log.await_args_list
        if call.args[0].endswith("未正常完成")
    ]
    assert len(unfinishedLogs) == 1
    event, detail, level = unfinishedLogs[0].args
    assert event == "LLM feedback retry 任务未正常完成"
    assert "chatID=100" in detail
    assert "status=limitReached" in detail
    assert f"已调用模型 {LLM_TASK_MAX_MODEL_CALLS} 次" in detail
    assert level == LogLevel.WARNING
