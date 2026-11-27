"""
tests/utils/llm/context/test_compaction.py

工作上下文压缩器（utils/llm/context/compaction.py）：阈值估算、一次机会、摘要成功后的
落盘与保留尾部。接入任务循环的压缩（继承记录折进摘要、失败降级）见 tests/utils/llm/test_task.py。
"""

from utils.llm.client import ModelInput
from utils.llm.context.compaction import makeCompactor
from utils.llm.operation.types import Operation, OperationRecord, OperationResult, OperationStatus


def _modelInput(userContent="b" * 100) -> ModelInput:
    return ModelInput(
        systemMessages=["a" * 100], userContent=userContent,
        model="test-model", maxTokens=16, temperature=0,
    )


def _neverCallModel(*args, **kwargs):
    raise AssertionError("这些路径不应发起摘要调用")


async def test_compactorThresholdAndOneShot(contextStore):
    """阈值按 system + 指令 + 附录的字符合计判断；一次压缩机会用掉后不再触发"""
    contextID = await contextStore.createContext("100")
    compactor = makeCompactor(contextStore, contextID, "t1", _modelInput(), capacity=1000, requestModel=_neverCallModel)

    # baseLen=200，threshold=1000*0.8=800：合计 799 不触发，800 触发
    assert compactor.shouldCompact("c" * 599, "") is False
    assert compactor.shouldCompact("c" * 600, "") is True

    # 没有可压的前段（继承记录为空）时摘要不产出，一次机会随之耗尽
    result = await compactor.compact(Operation(index=1, name="compact", args={}), ())
    assert result.summary is None
    assert result.kept == ()
    assert compactor.shouldCompact("c" * 600, "") is False


async def test_compactorIgnoresImagePayloads(contextStore):
    """带图输入只按文本估长：base64 载荷不占文本容量，不把任务推向压缩阈值"""
    contextID = await contextStore.createContext("100")
    modelInput = _modelInput(userContent=[
        {"type": "image_base64", "data": "9" * 900, "mimeType": "image/jpeg"},
        {"type": "text", "text": "b" * 100},
    ])
    compactor = makeCompactor(contextStore, contextID, "t1", modelInput, capacity=1000, requestModel=_neverCallModel)

    # 图片 900 字符不计，baseLen=200 与纯文本输入相同；若误把 base64 计入
    # （len(str(list))），同样的附录长度就会越过阈值提前触发压缩
    assert compactor.shouldCompact("c" * 599, "") is False
    assert compactor.shouldCompact("c" * 600, "") is True


async def test_compactorSummarizesHeadRowsAndKeepsTail(contextStore):
    """摘要成功：前段落成压缩行，返回的记录以摘要打头、尾部保留原文；一次机会随之用掉"""
    contextID = await contextStore.createContext("100")
    await contextStore.createTask(contextID, "t1")
    for index in (1, 2, 3, 4):
        await contextStore.beginOperation(contextID, "t1", index, "probe", {"step": index})
        await contextStore.finishOperation(contextID, "t1", index, "done", {"modelText": f"结果{index}"})
    records = tuple(
        OperationRecord(
            operation=Operation(index=index, name="probe", args={"step": index}),
            result=OperationResult(status=OperationStatus.DONE, modelText=f"结果{index}"),
        )
        for index in (1, 2, 3, 4)
    )
    requests = []

    async def requestModel(modelInput, *, instructions, appendix=""):
        requests.append((modelInput, instructions))
        return "  用户请求查天气；前三步已完成。  "

    compactor = makeCompactor(contextStore, contextID, "t1", _modelInput(), capacity=1000, requestModel=requestModel)

    result = await compactor.compact(Operation(index=5, name="compact", args={}), records)

    assert result.summary.operation.index == 5
    assert result.summary.taskID == "t1"
    assert result.summary.result.status == OperationStatus.DONE
    assert result.summary.result.modelText == "用户请求查天气；前三步已完成。"
    # 尾部按比例保留 ceil(4 × 0.25) = 1 条原文
    assert [record.operation.index for record in result.kept] == [4]
    # 摘要材料是前段的持久行渲染，不进操作解析
    [(summaryInput, instructions)] = requests
    assert instructions == []
    assert "#1 probe" in summaryInput.userContent
    assert "#3 probe" in summaryInput.userContent
    assert "#4 probe" not in summaryInput.userContent
    # 持久层同步：压缩行 + 保留的尾部行
    rows = await contextStore.readRecords(contextID)
    assert [row["operationIndex"] for row in rows] == [5, 4]
    assert rows[0]["content"]["name"] == "compact"
    assert compactor.shouldCompact("c" * 600, "") is False
