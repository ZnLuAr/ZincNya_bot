"""
utils/llm/context/journal.py

任务循环与存储之间的写适配。

任务运行时把执行前后的记录交给存储保存，供重启后查询实际进度；记忆操作的
持久化内容保留定位字段与状态，完整正文由本任务的内存记录和记忆库持有。
"""

from utils.llm.operation.types import Operation, OperationRecord, OperationStatus

from .store import ContextStore




_MEMORY_REFERENCE_FIELDS = ("action", "scope_type", "scope_id", "memory_id")




class ContextJournal:
    """将一个任务的操作与结果写入所属上下文，供重启后查询实际进度。"""

    def __init__(self, store: ContextStore, contextID: str, taskID: str):
        self.store = store
        self.contextID = contextID
        self.taskID = taskID
        self._pendingIndex: int | None = None


    def checkReady(self) -> None:
        """检查存储暂停状态，循环在下一次模型调用之前使用。"""
        self.store.requireWritable()


    async def beforeOperation(self, operation: Operation) -> None:
        """保存即将执行的操作；提交完成后循环才调用能力处理器。"""
        await self._begin(operation)
        self._pendingIndex = operation.index


    async def afterOperation(self, record: OperationRecord) -> None:
        """保存实际结果；跳过的操作直接记录为 skipped。"""
        if record.result.status == OperationStatus.SKIPPED and self._pendingIndex != record.operation.index:
            await self._begin(record.operation, status="skipped")
            return
        content = {}
        if record.operation.name != "memory_action":
            content = {"modelText": record.result.modelText, "display": record.result.display}
            if record.result.chatRowID is not None:
                # 供补新流程按记录 ID 排除已呈现的发言（extractSentRowIDs）
                content["chatRowID"] = record.result.chatRowID
            if record.result.material:
                # 结果过长时全文随记录落盘（密文），内存里的副本由循环在此之后剥离
                content["material"] = record.result.material
                content["materialChars"] = record.result.materialChars
        await self.store.finishOperation(
            self.contextID, self.taskID, record.operation.index,
            record.result.status.value, content,
        )
        self._pendingIndex = None


    async def _begin(self, operation: Operation, *, status="executing") -> None:
        args = operation.args
        if operation.name == "memory_action":
            args = {key: args[key] for key in _MEMORY_REFERENCE_FIELDS if key in args}
        await self.store.beginOperation(
            self.contextID, self.taskID, operation.index, operation.name, args, status=status,
        )
