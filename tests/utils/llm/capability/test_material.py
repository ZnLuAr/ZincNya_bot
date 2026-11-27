"""
tests/utils/llm/capability/test_material.py

测试范围读取能力（capability/material.py）：给模型的说明、参数校验、handle 的
定位与分页，以及失败原因的区分。

存储是替身（readMaterial 按任务与序号返回预设状态），不连数据库；材料真实的
存取与释放由 context/test_store.py 覆盖。
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from utils.core.logger import LogLevel
from utils.llm.capability.material import (
    READ_CAPABILITY_NAME,
    _PAGE_OVERHEAD_CHARS,
    makeReadCapability,
)
from utils.llm.operation.loop import _splitLongResult
from utils.llm.operation.types import (
    Operation,
    OperationRecord,
    OperationResult,
    OperationStatus,
    TaskInfo,
)




_HEAD_MAX = 5000
_SMALL_HEAD_MAX = 300
_MATERIAL = "零一二三四五六七八九" * 100   # 1000 字
_SAVED = {"material": _MATERIAL, "materialChars": 1000}




def _task(contextID="ctx-1", taskID="t1") -> TaskInfo:
    return TaskInfo(taskID=taskID, chatID="100", userID=42, contextID=contextID)


def _record(index, taskID="t1") -> OperationRecord:
    """内存里的记录形态：全文已剥离，只剩开头与长度标记。"""
    return OperationRecord(
        operation=Operation(index=index, name="tool", args={}),
        result=OperationResult(status=OperationStatus.DONE, modelText="开头", materialChars=1000),
        taskID=taskID,
    )


def _capability(lookup=_SAVED, records=(), headMax=_HEAD_MAX):
    store = SimpleNamespace(readMaterial=AsyncMock(return_value=lookup))
    capability = makeReadCapability(store=store, liveRecords=list(records), headMaxChars=headMax)
    return capability, store.readMaterial


def _operation(**args) -> Operation:
    return Operation(index=2, name=READ_CAPABILITY_NAME, args=args)


def _page(modelText: str) -> str:
    """页结果的中间一行是正文。"""
    return modelText.split("\n")[1]




# ============================================================================
# 说明与校验
# ============================================================================

def test_describeNamesParametersAndPageLimit():
    capability, _ = _capability()

    text = capability.describe(_task())

    assert text.startswith("【read】")
    for name in ("operation", "task", "offset", "length"):
        assert f"{name}：" in text
    assert str(_HEAD_MAX - _PAGE_OVERHEAD_CHARS) in text


@pytest.mark.parametrize("args", [
    {"operation": 3},
    {"operation": 3, "task": "t0", "offset": 0, "length": 1},
    {"operation": 3, "offset": 15000},
    {"operation": 3, "length": _HEAD_MAX - _PAGE_OVERHEAD_CHARS},   # 恰好等于页长上限
])
async def test_validateAcceptsWellFormedReads(args):
    capability, _ = _capability()

    assert await capability.validate(args, _task()) is None


@pytest.mark.parametrize("args, field", [
    ({"operation": 3, "postion": 1}, "postion"),          # 未知字段
    ({}, "operation"),                                    # 缺序号
    ({"operation": 0}, "operation"),
    ({"operation": "3"}, "operation"),
    ({"operation": True}, "operation"),                   # bool 不算整数
    ({"operation": 1.0}, "operation"),
    ({"operation": 3, "task": ""}, "task"),
    ({"operation": 3, "task": 7}, "task"),
    ({"operation": 3, "offset": -1}, "offset"),
    ({"operation": 3, "offset": "0"}, "offset"),
    ({"operation": 3, "offset": True}, "offset"),
    ({"operation": 3, "length": 0}, "length"),
    ({"operation": 3, "length": _HEAD_MAX - _PAGE_OVERHEAD_CHARS + 1}, "length"),
    ({"operation": 3, "length": "10"}, "length"),
])
async def test_validateRejectsMalformedReads(args, field):
    capability, _ = _capability()

    reason = await capability.validate(args, _task())

    assert reason is not None
    assert field in reason


# ============================================================================
# handle：定位
# ============================================================================

async def test_handleResolvesOwnerTaskFromLiveRecords():
    """只给序号：按本任务记录找到归属任务（分叉继承的记录归属父任务），再按身份查存储"""
    capability, readMaterial = _capability(records=[_record(1, taskID="parent-task")])

    result = await capability.handle(_operation(operation=1), _task())

    assert result.status is OperationStatus.DONE
    readMaterial.assert_awaited_once_with("ctx-1", "parent-task", 1)


async def test_handleUsesExplicitTaskForPriorTaskMaterial():
    capability, readMaterial = _capability()

    result = await capability.handle(_operation(operation=7, task="earlier-task"), _task())

    assert result.status is OperationStatus.DONE
    readMaterial.assert_awaited_once_with("ctx-1", "earlier-task", 7)


async def test_handleRejectsOperationNotYetInRecords():
    """读取还没执行的操作（同批里排在后面的，或不存在的序号）：明确失败，不查存储"""
    capability, readMaterial = _capability(records=[_record(1)])

    result = await capability.handle(_operation(operation=2), _task())

    assert result.status is OperationStatus.FAILED
    assert "还不存在" in result.modelText
    readMaterial.assert_not_awaited()


async def test_handleRejectsTaskWithoutContext():
    capability, readMaterial = _capability(records=[_record(1)])

    result = await capability.handle(_operation(operation=1), _task(contextID=""))

    assert result.status is OperationStatus.FAILED
    assert "工作上下文" in result.modelText
    readMaterial.assert_not_awaited()


# ============================================================================
# handle：材料状态
# ============================================================================

@pytest.mark.parametrize("lookup, keyword", [
    (None, "找不到"),
    ({"materialChars": 1000, "materialReleased": 1000}, "已释放"),
    ({}, "没有保存完整内容"),
])
async def test_handleReportsMissingReleasedAndMateriallessRows(lookup, keyword):
    capability, _ = _capability(lookup=lookup, records=[_record(1)])

    result = await capability.handle(_operation(operation=1), _task())

    assert result.status is OperationStatus.FAILED
    assert keyword in result.modelText


async def test_handleNamesReleasedSize():
    capability, _ = _capability(lookup={"materialChars": 1000, "materialReleased": 1000}, records=[_record(1)])

    result = await capability.handle(_operation(operation=1), _task())

    assert "1000 字" in result.modelText


async def test_handleRejectsOffsetOutOfRange():
    capability, _ = _capability(records=[_record(1)])

    result = await capability.handle(_operation(operation=1, offset=1000), _task())

    assert result.status is OperationStatus.FAILED
    assert "offset 超出范围" in result.modelText
    assert "材料共 1000 字" in result.modelText


async def test_handleStorageFailureIsFailedNotUncertain(monkeypatch):
    """读取没有副作用：存储出错记失败（模型可以重试），并留一条错误日志"""
    log = AsyncMock()
    monkeypatch.setattr("utils.llm.capability.material.logSystemEvent", log)
    capability, readMaterial = _capability(records=[_record(1)])
    error = RuntimeError("库锁死")
    readMaterial.side_effect = error

    result = await capability.handle(_operation(operation=1), _task())

    assert result.status is OperationStatus.FAILED
    assert "存储出错" in result.modelText
    # 异常细节只进日志，不交给模型
    assert "库锁死" not in result.modelText
    assert log.await_args.args == ("LLM 读取材料失败", "task=t1, #1", LogLevel.ERROR)
    assert log.await_args.kwargs["exception"] is error


async def test_handlePropagatesCancellationFromStore():
    capability, readMaterial = _capability(records=[_record(1)])
    readMaterial.side_effect = asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await capability.handle(_operation(operation=1), _task())


# ============================================================================
# handle：分页
# ============================================================================

async def test_handleFirstPageEndsBeforeMaterialAndPointsToNextOffset():
    capability, _ = _capability(records=[_record(1)], headMax=_SMALL_HEAD_MAX)

    result = await capability.handle(_operation(operation=1), _task())

    assert result.status is OperationStatus.DONE
    assert result.modelText == (
        "[#1 的第 0–99 字（从 0 计；材料共 1000 字）]\n"
        f"{_MATERIAL[:100]}\n"
        "[未完：下一段从 offset=100 开始]"
    )


async def test_handleMiddlePageHonoursOffsetAndLength():
    capability, _ = _capability(records=[_record(1)], headMax=_SMALL_HEAD_MAX)

    result = await capability.handle(_operation(operation=1, offset=100, length=50), _task())

    assert _page(result.modelText) == _MATERIAL[100:150]
    assert result.modelText.startswith("[#1 的第 100–149 字")
    assert result.modelText.endswith("[未完：下一段从 offset=150 开始]")


async def test_handleLastPageIsClampedToMaterialEnd():
    capability, _ = _capability(records=[_record(1)], headMax=_SMALL_HEAD_MAX)

    result = await capability.handle(_operation(operation=1, offset=950), _task())

    assert _page(result.modelText) == _MATERIAL[950:]
    assert result.modelText.endswith("[已到材料末尾]")


async def test_handleWholeMaterialFitsOnePageByDefault():
    capability, _ = _capability(records=[_record(1)])

    result = await capability.handle(_operation(operation=1), _task())

    assert _page(result.modelText) == _MATERIAL
    assert result.modelText.endswith("[已到材料末尾]")


async def test_handlePageOfMaxLengthEndsWhereNextPageStarts():
    """length 恰好等于页长上限：整页照给，下一段从页尾接续"""
    capability, _ = _capability(records=[_record(1)], headMax=_SMALL_HEAD_MAX)
    maxPage = _SMALL_HEAD_MAX - _PAGE_OVERHEAD_CHARS

    result = await capability.handle(_operation(operation=1, length=maxPage), _task())

    assert result.status is OperationStatus.DONE
    assert _page(result.modelText) == _MATERIAL[:maxPage]
    assert result.modelText.endswith(f"[未完：下一段从 offset={maxPage} 开始]")


async def test_handleLastCharacterAloneIsAFullPage():
    """offset 恰好是最后一个字：只读到 1 个字也算读到末尾；再往后才越界"""
    capability, _ = _capability(records=[_record(1)], headMax=_SMALL_HEAD_MAX)

    result = await capability.handle(_operation(operation=1, offset=999), _task())

    assert result.status is OperationStatus.DONE
    assert result.modelText == f"[#1 的第 999–999 字（从 0 计；材料共 1000 字）]\n{_MATERIAL[999]}\n[已到材料末尾]"


async def test_pageResultIsNeverSplitByLoopAgain():
    """页长以开头上限为界：read 的整页交给循环也不会被再拆成材料"""
    capability, _ = _capability(records=[_record(1)], headMax=_SMALL_HEAD_MAX)

    result = await capability.handle(_operation(operation=1), _task())

    assert _splitLongResult(result, _SMALL_HEAD_MAX) is result
