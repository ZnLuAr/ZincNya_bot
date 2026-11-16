"""basis 任务登记（utils/llm/context/basis.py）：登记与取用、共享记录列表、同 ID 覆盖、TTL 与容量淘汰。"""

import time

from config import LLM_REVIEW_TTL_SECONDS

from utils.llm.client import ModelInput
from utils.llm.context import basis as basisModule
from utils.llm.context.basis import registerTaskBasis, takeTaskBasis
from utils.llm.operation.types import (
    Operation,
    OperationRecord,
    OperationResult,
    OperationStatus,
)




def _modelInput() -> ModelInput:
    return ModelInput(
        systemMessages=["系统指令"], userContent="原始问题",
        model="test-model", maxTokens=1024, temperature=0.7,
    )


def _record(index: int) -> OperationRecord:
    return OperationRecord(
        operation=Operation(index=index, name="message", args={}, modelCall=1),
        result=OperationResult(status=OperationStatus.DONE),
    )




# ===========================================================================
# 登记与获取
# ===========================================================================

async def test_registerAndTakeRoundTrip():
    records = [_record(1)]
    registerTaskBasis("t1", "ctx-1", _modelInput(), records)

    entry = takeTaskBasis("t1")

    assert entry.contextID == "ctx-1"
    assert entry.modelInput == _modelInput()
    assert entry.records == records


async def test_unknownTaskReturnsNone():
    assert takeTaskBasis("no-such-task") is None


async def test_recordsIsSharedListNotCopied():
    """records 与任务循环共享：注册后列表继续增长，取用方即时可见"""
    records = []
    registerTaskBasis("t1", "ctx-1", _modelInput(), records)

    records.append(_record(1))

    entry = takeTaskBasis("t1")
    assert entry.records is records
    assert len(entry.records) == 1


async def test_reregisterSameTaskOverwrites():
    """同 ID 重复登记按最新一次覆盖（切片修正后的视图立即生效）"""
    registerTaskBasis("t1", "ctx-1", _modelInput(), [_record(1)])
    registerTaskBasis("t1", "ctx-2", _modelInput(), [_record(1), _record(2)])

    entry = takeTaskBasis("t1")

    assert entry.contextID == "ctx-2"
    assert len(entry.records) == 2




# ===========================================================================
# 淘汰
# ===========================================================================

async def test_expiredEntryIsEvictedOnTake():
    """超过审核窗口的依据失效：待审卡已过期，分叉依据一并释放"""
    registerTaskBasis("t1", "ctx-1", _modelInput(), [])
    basisModule._taskBases["t1"].createdAt = time.time() - LLM_REVIEW_TTL_SECONDS - 1

    assert takeTaskBasis("t1") is None
    assert "t1" not in basisModule._taskBases


async def test_capacityEvictsOldestEntry():
    """条目数到上限后再登记：释放最旧的依据，最新的保留"""
    total = basisModule._TASK_BASIS_MAX_TASKS
    now = time.time()
    for i in range(total):
        registerTaskBasis(f"t{i}", "ctx", _modelInput(), [])
        # 有序但都未过期：t0 最旧（比现在早 total 秒，远在 TTL 窗口内），
        # 确保后续逐出走的是容量路径而非过期清理
        basisModule._taskBases[f"t{i}"].createdAt = now - (total - i)

    registerTaskBasis("t-new", "ctx", _modelInput(), [])

    assert takeTaskBasis("t0") is None
    assert takeTaskBasis("t1") is not None
    assert takeTaskBasis("t-new") is not None
    assert len(basisModule._taskBases) == total
