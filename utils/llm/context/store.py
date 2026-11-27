"""保存工作上下文、任务与操作记录，并在启动时标记上次未完成的工作。"""

import asyncio
import json
import time
from uuid import uuid4

from config import LLM_MATERIAL_MAX_TOTAL_CHARS

from utils.core.crypto import encryptText, decryptText
from utils.core.database import Database
from utils.core.logger import logSystemEvent, LogLevel
from utils.core.schema import loadSchema

from utils.llm.operation.types import COMPACT_OPERATION_NAME




_TASK_FINAL_STATUSES = frozenset({
    "completed", "limitReached", "stopped", "failed", "interrupted",
})
_OPERATION_FINAL_STATUSES = frozenset({
    "done", "submitted", "failed", "uncertain", "skipped",
})




class ContextStorageError(RuntimeError):
    """工作上下文的存储失败、数据损坏或状态转换被拒绝。"""


class StorageNotInitialized(ContextStorageError):
    """存储尚未建表（还没跑过第一个 LLM 任务），区别于读写故障。"""


class _StateConflict(ContextStorageError):
    """业务状态冲突；原事务回滚，存储仍可接收后续工作。"""




class ContextStore:
    """以实例锁和 SQLite 事务串行保存记录，实例由应用状态管理器持有。"""

    def __init__(self, db: Database):
        self._db = db
        self._lock = asyncio.Lock()
        self._initialized = False
        self._paused = False


    def requireWritable(self) -> None:
        """同步检查初始化和暂停状态，供模型调用前确认存储可用。"""
        if not self._initialized:
            raise StorageNotInitialized("工作上下文存储尚未初始化")
        if self._paused:
            raise ContextStorageError("工作上下文存储已暂停，需要健康试写恢复")


    async def _run(self, callback, *, write=False, allowPaused=False):
        async with self._lock:
            if not self._initialized:
                raise StorageNotInitialized("工作上下文存储尚未初始化")
            if write and not allowPaused:
                self.requireWritable()
            return await self._waitForWrite(self._guard(callback, write=write))


    async def _guard(self, callback, *, write):
        try:
            return await callback()
        except _StateConflict:
            raise
        except Exception as error:
            if write:
                self._paused = True
                # 异常类型足以定位故障层，正文和参数留在加密记录中。
                try:
                    await logSystemEvent(
                        "工作上下文存储写入失败", type(error).__name__, LogLevel.ERROR,
                    )
                except Exception:
                    pass
            raise ContextStorageError("工作上下文存储写入失败" if write else "工作上下文读取失败") from error


    async def _waitForWrite(self, awaitable):
        """取消调用时等候后台事务完成，使锁覆盖提交、回滚和暂停状态更新。"""
        worker = asyncio.create_task(awaitable)
        cancelled = False
        while True:
            try:
                result = await asyncio.shield(worker)
                break
            except asyncio.CancelledError:
                cancelled = True
                if worker.done():
                    # 取走后台异常，调用者仍收到原来的取消信号。
                    if not worker.cancelled():
                        worker.exception()
                    raise
            except Exception:
                if cancelled:
                    raise asyncio.CancelledError() from None
                raise
        if cancelled:
            raise asyncio.CancelledError()
        return result


    def _transaction(self, conn):
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("BEGIN IMMEDIATE")


    def _context(self, conn, contextID):
        row = conn.execute("SELECT * FROM contexts WHERE contextID=?", (contextID,)).fetchone()
        if row is None:
            raise _StateConflict("工作上下文不存在")
        return row


    def _task(self, conn, contextID, taskID):
        self._context(conn, contextID)
        row = conn.execute("SELECT * FROM tasks WHERE taskID=?", (taskID,)).fetchone()
        if row is None or row["contextID"] != contextID:
            raise _StateConflict("任务与工作上下文不匹配")
        if row["status"] != "running":
            raise _StateConflict("任务已经结束")
        return row


    def _encode(self, content):
        if not isinstance(content, dict):
            raise _StateConflict("工作上下文内容必须是对象")
        return encryptText(json.dumps(content, ensure_ascii=False, allow_nan=False))


    def _decode(self, content):
        decoded = json.loads(decryptText(content))
        if not isinstance(decoded, dict):
            raise ContextStorageError("工作上下文内容损坏")
        return decoded


    def _touch(self, conn, contextID):
        conn.execute("UPDATE contexts SET lastActivity=? WHERE contextID=?", (time.time(), contextID))


    def _enforceMaterialCap(self, conn, contextID, taskID, operationIndex):
        """
        上下文里保存的材料总量超过上限时，从最早的材料开始释放。

        释放即删掉 result.material、留下 materialReleased（原字数）——读取时能明确
        告知原文已释放而不是查无此物。刚写入的行不释放：它正是这次要留下的内容；
        单条材料自身就超上限时总量会暂时超出，下一条材料写入时它成为最早的被释放。
        """
        holders = []
        total = 0
        rows = conn.execute(
            "SELECT position, taskID, operationIndex, content FROM records WHERE contextID=? ORDER BY position",
            (contextID,),
        ).fetchall()
        for row in rows:
            # 与 latestPreviews 同款兜底：解不开的旧行跳过——它释放不了，也不该拖垮这次写入
            # （代价是它占的材料不计入总量）
            try:
                content = self._decode(row["content"])
            except Exception:
                continue
            result = content.get("result")
            if isinstance(result, dict) and result.get("material"):
                holders.append((row, content))
                total += len(result["material"])
        for row, content in holders:
            if total <= LLM_MATERIAL_MAX_TOTAL_CHARS:
                break
            if row["taskID"] == taskID and row["operationIndex"] == operationIndex:
                continue
            result = content["result"]
            released = len(result["material"])
            del result["material"]
            result["materialReleased"] = result.get("materialChars") or released
            conn.execute(
                "UPDATE records SET content=? WHERE contextID=? AND position=?",
                (self._encode(content), contextID, row["position"]),
            )
            total -= released




    async def initialize(self) -> None:
        """初始化表结构，每个实例启动时恢复一次上次未完成的状态。"""
        async with self._lock:
            if self._initialized:
                return

            async def initializeStore():
                schema = loadSchema("llmContext")

                def initSchema(conn):
                    conn.executescript(schema)
                    # executescript 不会给已有表补列；旧库在此迁移 chatSyncID
                    columns = {row[1] for row in conn.execute("PRAGMA table_info(contexts)")}
                    if columns and "chatSyncID" not in columns:
                        conn.execute("ALTER TABLE contexts ADD COLUMN chatSyncID INTEGER NOT NULL DEFAULT 0")

                await asyncio.to_thread(self._db.initSchema, initSchema)

                def recover(conn):
                    self._transaction(conn)
                    conn.execute("UPDATE tasks SET status='interrupted' WHERE status='running'")
                    conn.execute("UPDATE records SET status='uncertain' WHERE status='executing'")
                    conn.execute("UPDATE records SET status='expired' WHERE status='submitted'")

                await self._db.run(recover)
                self._initialized = True
                self._paused = False

            await self._waitForWrite(self._guard(initializeStore, write=True))


    async def checkWritable(self) -> None:
        """暂停时提交独立健康试写，成功后恢复新任务和新操作。"""
        async def probe():
            if not self._paused:
                return

            def writeProbe(conn):
                self._transaction(conn)
                cursor = conn.execute("UPDATE storageHealth SET probe=1-probe WHERE id=1")
                if cursor.rowcount != 1:
                    raise ContextStorageError("工作上下文健康记录缺失")

            await self._db.run(writeProbe)
            self._paused = False

        await self._run(probe, write=True, allowPaused=True)




    async def createContext(self, chatID, *, shared=False) -> str:
        """创建独立上下文；shared 模式原子获取或创建聊天的当前上下文。"""
        def create(conn):
            self._transaction(conn)
            if shared:
                current = conn.execute(
                    "SELECT contextID FROM currentContexts WHERE chatID=?", (str(chatID),),
                ).fetchone()
                if current is not None:
                    self._context(conn, current["contextID"])
                    return current["contextID"]
            contextID = str(uuid4())
            conn.execute(
                "INSERT INTO contexts(contextID, chatID, lastActivity) VALUES (?, ?, ?)",
                (contextID, str(chatID), time.time()),
            )
            if shared:
                conn.execute(
                    "INSERT INTO currentContexts(chatID, contextID) VALUES (?, ?)",
                    (str(chatID), contextID),
                )
            return contextID

        return await self._run(lambda: self._db.run(create), write=True)


    async def readChatSyncID(self, contextID) -> int:
        """读取聊天接入位置；上下文不存在或未接入返回 0。"""
        def read(conn):
            conn.execute("BEGIN")
            row = conn.execute(
                "SELECT chatSyncID FROM contexts WHERE contextID=?", (contextID,),
            ).fetchone()
            return row["chatSyncID"] if row is not None else 0

        return await self._db.run(read)


    async def advanceChatSync(self, contextID, chatSyncID: int) -> bool:
        """
        推进聊天接入位置（单调，只前进不后退），供补新流程在读取窗口后调用。

        上下文不存在返回 False；写入故障照常抛 ContextStorageError，调用方降级
        记 WARNING（位置未推进，下轮会重复读取同一窗口——多呈现一次已见消息，
        不是正确性故障）。
        """
        if type(chatSyncID) is not int or chatSyncID < 0:
            raise _StateConflict("接入位置必须是非负整数")

        def advance(conn):
            self._transaction(conn)
            if conn.execute("SELECT 1 FROM contexts WHERE contextID=?", (contextID,)).fetchone() is None:
                return False
            conn.execute(
                "UPDATE contexts SET chatSyncID=? WHERE contextID=? AND chatSyncID<?",
                (chatSyncID, contextID, chatSyncID),
            )
            return True

        return await self._run(lambda: self._db.run(advance), write=True)


    async def createTask(self, contextID, taskID, metadata: dict | None = None) -> None:
        """绑定任务到上下文，并保存 running 初始状态与请求摘要（metadata）。"""
        def create(conn):
            self._transaction(conn)
            self._context(conn, contextID)
            if not isinstance(taskID, str) or not taskID:
                raise _StateConflict("任务 ID 必须是非空字符串")
            if conn.execute("SELECT 1 FROM tasks WHERE taskID=?", (taskID,)).fetchone():
                raise _StateConflict("任务已经存在")
            conn.execute(
                "INSERT INTO tasks(taskID, contextID, status, metadata) VALUES (?, ?, 'running', ?)",
                (taskID, contextID, self._encode(metadata or {})),
            )
            self._touch(conn, contextID)

        await self._run(lambda: self._db.run(create), write=True)


    async def beginOperation(self, contextID, taskID, operationIndex, name, args, *, status="executing") -> None:
        """在副作用之前提交操作参数；skipped 用于记录同批尚未派发的操作。"""
        def begin(conn):
            self._transaction(conn)
            self._task(conn, contextID, taskID)
            if status not in {"executing", "skipped"}:
                raise _StateConflict("无效的操作开始状态")
            if type(operationIndex) is not int or operationIndex < 1:
                raise _StateConflict("操作序号必须是正整数")
            if not isinstance(name, str) or not name or not isinstance(args, dict):
                raise _StateConflict("操作名称或参数无效")
            if conn.execute(
                "SELECT 1 FROM records WHERE contextID=? AND taskID=? AND operationIndex=?",
                (contextID, taskID, operationIndex),
            ).fetchone():
                raise _StateConflict("操作已经存在")
            position = conn.execute(
                "SELECT COALESCE(MAX(position), 0)+1 FROM records WHERE contextID=?", (contextID,),
            ).fetchone()[0]
            conn.execute(
                "INSERT INTO records VALUES (?, ?, ?, ?, 'operation', ?, ?, ?)",
                (contextID, position, taskID, operationIndex, status,
                 self._encode({"name": name, "args": args}), time.time()),
            )
            self._touch(conn, contextID)

        await self._run(lambda: self._db.run(begin), write=True)


    async def finishOperation(self, contextID, taskID, operationIndex, status, content: dict) -> None:
        """把执行中的记录更新为实际结果；暂停期间仍接收在途结果。"""
        def finish(conn):
            self._transaction(conn)
            self._task(conn, contextID, taskID)
            if status not in _OPERATION_FINAL_STATUSES or not isinstance(content, dict):
                raise _StateConflict("无效的操作结果")
            row = conn.execute(
                "SELECT * FROM records WHERE contextID=? AND taskID=? AND operationIndex=?",
                (contextID, taskID, operationIndex),
            ).fetchone()
            if row is None or row["status"] != "executing":
                raise _StateConflict("操作不存在或已经完成")
            savedContent = self._decode(row["content"])
            savedContent["result"] = content
            conn.execute(
                "UPDATE records SET status=?, content=? WHERE contextID=? AND taskID=? AND operationIndex=?",
                (status, self._encode(savedContent), contextID, taskID, operationIndex),
            )
            self._touch(conn, contextID)
            # 材料总量上限与结果写入同一事务：保存成功即已按上限腾过位置
            if content.get("material"):
                self._enforceMaterialCap(conn, contextID, taskID, operationIndex)

        await self._run(lambda: self._db.run(finish), write=True, allowPaused=True)


    async def finishTask(self, taskID, status, modelCalls) -> None:
        """保存任务终态；中断任务的在途操作标为 uncertain，已送审记录保留。"""
        def finish(conn):
            self._transaction(conn)
            if status not in _TASK_FINAL_STATUSES or type(modelCalls) is not int or modelCalls < 0:
                raise _StateConflict("无效的任务结束状态或模型调用次数")
            task = conn.execute("SELECT * FROM tasks WHERE taskID=?", (taskID,)).fetchone()
            if task is None:
                raise _StateConflict("任务不存在")
            self._task(conn, task["contextID"], taskID)
            conn.execute("UPDATE tasks SET status=?, modelCalls=? WHERE taskID=?", (status, modelCalls, taskID))
            if status == "interrupted":
                conn.execute(
                    "UPDATE records SET status='uncertain' WHERE contextID=? AND taskID=? AND status='executing'",
                    (task["contextID"], taskID),
                )
            self._touch(conn, task["contextID"])

        await self._run(lambda: self._db.run(finish), write=True, allowPaused=True)


    async def appendReceipt(self, contextID, taskID, operationIndex, receipt: dict) -> bool:
        """
        给已持久化的操作记录追加审核回执（送审之后的人工处理事实）。

        回执不改记录状态：状态是送审时点的快照，回执是此后追加的结局。
        目标记录不存在（已被清理或压缩）时返回 False，由调用方降级记录。
        """
        def append(conn):
            self._transaction(conn)
            row = conn.execute(
                "SELECT content FROM records WHERE contextID=? AND taskID=? AND operationIndex=?",
                (contextID, taskID, operationIndex),
            ).fetchone()
            if row is None:
                return False
            content = self._decode(row["content"])
            content["receipt"] = receipt
            conn.execute(
                "UPDATE records SET content=? WHERE contextID=? AND taskID=? AND operationIndex=?",
                (self._encode(content), contextID, taskID, operationIndex),
            )
            return True

        return await self._run(lambda: self._db.run(append), write=True, allowPaused=True)




    async def listContexts(self) -> list[dict]:
        """列出全部上下文的摘要（当前指向与任务计数），按活跃时间倒序；纯元数据不解密。"""
        def listAll(conn):
            conn.execute("BEGIN")
            return [
                dict(row) for row in conn.execute(
                    "SELECT c.contextID, c.chatID, c.parentContextID, c.parentPosition, c.lastActivity,"
                    " (cc.chatID IS NOT NULL) AS isCurrent,"
                    " (SELECT COUNT(*) FROM records r WHERE r.contextID=c.contextID) AS recordCount,"
                    " (SELECT COUNT(*) FROM tasks t WHERE t.contextID=c.contextID) AS taskCount,"
                    " (SELECT COUNT(*) FROM tasks t WHERE t.contextID=c.contextID AND t.status='running')"
                    " AS runningCount"
                    " FROM contexts c LEFT JOIN currentContexts cc ON cc.contextID=c.contextID"
                    " ORDER BY c.lastActivity DESC"
                )
            ]

        return await self._run(lambda: self._db.run(listAll))


    async def contextInfo(self, contextID) -> dict:
        """读取单个上下文的元信息与任务列表（不含加密 metadata）；不存在时明确报告。"""
        def info(conn):
            conn.execute("BEGIN")
            context = dict(self._context(conn, contextID))
            tasks = [
                dict(row) for row in conn.execute(
                    "SELECT taskID, status, modelCalls FROM tasks WHERE contextID=? ORDER BY rowid",
                    (contextID,),
                )
            ]
            return {"context": context, "tasks": tasks}

        return await self._run(lambda: self._db.run(info))


    async def latestPreviews(self, contextIDs) -> dict:
        """批量取一组上下文最后一条记录的解密内容，供列表预览。

        个别行的内容损坏时跳过该行，不拖垮整次列表；没有记录的上下文不出现
        在返回值里。
        """
        def latest(conn):
            conn.execute("BEGIN")
            previews = {}
            for contextID in contextIDs:
                row = conn.execute(
                    "SELECT content FROM records WHERE contextID=? ORDER BY position DESC LIMIT 1",
                    (contextID,),
                ).fetchone()
                if row is None:
                    continue
                try:
                    previews[contextID] = self._decode(row["content"])
                except Exception:
                    continue
            return previews

        return await self._run(lambda: self._db.run(latest))


    async def readRecords(self, contextID) -> list[dict]:
        """按位置读取记录并解密内容，缺失上下文和损坏内容明确报告。"""
        def read(conn):
            conn.execute("BEGIN")
            self._context(conn, contextID)
            records = []
            for row in conn.execute("SELECT * FROM records WHERE contextID=? ORDER BY position", (contextID,)):
                record = dict(row)
                record["content"] = self._decode(row["content"])
                records.append(record)
            return records

        return await self._run(lambda: self._db.run(read))


    async def hasOperation(self, contextID, taskID, operationIndex) -> bool:
        """查一个操作是否仍在上下文中（被压缩清理后返回 False）；供分叉重试前预检。"""
        def find(conn):
            conn.execute("BEGIN")
            self._context(conn, contextID)
            return conn.execute(
                "SELECT 1 FROM records WHERE contextID=? AND taskID=? AND operationIndex=?",
                (contextID, taskID, operationIndex),
            ).fetchone() is not None

        return await self._run(lambda: self._db.run(find))


    async def readMaterial(self, contextID, taskID, operationIndex) -> dict | None:
        """
        取一条操作记录保存的材料状态，按 (taskID, operationIndex) 定位。

        行不存在返回 None；存在则只带材料相关的键：material（全文）、
        materialReleased（已释放时的原字数）、materialChars（全文长度，旧结果没有）。
        """
        def read(conn):
            conn.execute("BEGIN")
            self._context(conn, contextID)
            row = conn.execute(
                "SELECT content FROM records WHERE contextID=? AND taskID=? AND operationIndex=?",
                (contextID, taskID, operationIndex),
            ).fetchone()
            if row is None:
                return None
            result = self._decode(row["content"]).get("result")
            if not isinstance(result, dict):
                return {}
            return {key: result[key] for key in ("material", "materialReleased", "materialChars") if key in result}

        return await self._run(lambda: self._db.run(read))


    async def forkContext(self, contextID, sourceTaskID, sourceOperationIndex) -> str:
        """
        以目标操作为分叉点创建子上下文：复制该操作及之前的完整记录。

        分叉点按 (sourceTaskID, sourceOperationIndex) 在事务内解析成行位置再复制，
        解析与复制之间不存在可被压缩重排插入的窗口。目标操作不存在（含已被
        压缩清理）时抛 _StateConflict。
        """
        def fork(conn):
            self._transaction(conn)
            parent = self._context(conn, contextID)
            if type(sourceOperationIndex) is not int or sourceOperationIndex < 1:
                raise _StateConflict("分叉操作序号必须是正整数")
            row = conn.execute(
                "SELECT position FROM records WHERE contextID=? AND taskID=? AND operationIndex=?",
                (contextID, sourceTaskID, sourceOperationIndex),
            ).fetchone()
            if row is None:
                raise _StateConflict("分叉操作不存在（可能已被压缩清理）")
            position = row["position"]
            rows = conn.execute(
                "SELECT * FROM records WHERE contextID=? AND position<=? ORDER BY position",
                (contextID, position),
            ).fetchall()
            if len(rows) != position:
                raise ContextStorageError("工作上下文记录位置不连续")
            # 逐行解密校验内容，数据损坏时回滚整个分叉。
            for row in rows:
                self._decode(row["content"])
            childID = str(uuid4())
            # 分叉继承父上下文的聊天接入位置——已补入过的消息不重补。
            conn.execute(
                "INSERT INTO contexts(contextID, chatID, parentContextID, parentPosition, chatSyncID, lastActivity)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (childID, parent["chatID"], contextID, position, parent["chatSyncID"], time.time()),
            )
            conn.execute(
                "INSERT INTO records SELECT ?, position, taskID, operationIndex, kind, status, content, createdAt "
                "FROM records WHERE contextID=? AND position<=?",
                (childID, contextID, position),
            )
            return childID

        return await self._run(lambda: self._db.run(fork), write=True)


    async def deleteContext(self, contextID) -> None:
        """删除上下文、所属任务和记录，并清理聊天当前指向。"""
        def delete(conn):
            self._transaction(conn)
            self._context(conn, contextID)
            if conn.execute(
                "SELECT 1 FROM tasks WHERE contextID=? AND status='running'", (contextID,),
            ).fetchone():
                raise _StateConflict("上下文仍有运行中的任务")
            conn.execute("DELETE FROM contexts WHERE contextID=?", (contextID,))

        await self._run(lambda: self._db.run(delete), write=True)


    async def deleteContextsByChat(self, chatID) -> list[str]:
        """删除一个聊天的全部工作上下文（清空聊天记录时的联动清理路径）。"""
        def purge(conn):
            self._transaction(conn)
            rows = conn.execute(
                "SELECT contextID FROM contexts WHERE chatID=?", (str(chatID),),
            ).fetchall()
            if not rows:
                return []
            if conn.execute(
                "SELECT 1 FROM tasks t JOIN contexts c ON c.contextID=t.contextID"
                " WHERE c.chatID=? AND t.status='running'",
                (str(chatID),),
            ).fetchone():
                raise _StateConflict("该聊天仍有运行中的任务")
            for row in rows:
                conn.execute("DELETE FROM contexts WHERE contextID=?", (row["contextID"],))
            return [row["contextID"] for row in rows]

        return await self._run(lambda: self._db.run(purge), write=True)


    async def deleteStaleContexts(self, maxIdleSeconds: float) -> list[str]:
        """
        删除连续闲置超过期限且没有运行中任务的上下文，返回删除的 contextID。

        期限比对与删除在同一事务内完成，清理与新活动之间没有竞态窗口；
        当前指向随级联约束一并清除，此后该聊天的下一条接入消息建立新上下文。
        """
        def cleanup(conn):
            self._transaction(conn)
            cutoff = time.time() - maxIdleSeconds
            rows = conn.execute(
                "SELECT contextID FROM contexts WHERE lastActivity<? AND contextID NOT IN"
                " (SELECT DISTINCT contextID FROM tasks WHERE status='running')",
                (cutoff,),
            ).fetchall()
            for row in rows:
                conn.execute("DELETE FROM contexts WHERE contextID=?", (row["contextID"],))
            return [row["contextID"] for row in rows]

        return await self._run(lambda: self._db.run(cleanup), write=True)


    async def compactContext(self, contextID, taskID, operationIndex, keepFromPosition, summaryText: str) -> None:
        """
        删除保留位置之前的记录，插入压缩操作记录并把保留记录重排为连续位置。

        压缩是一条真实操作记录：归属 taskID 的运行中任务、operationIndex 为该
        任务内的全新序号，content 结构与普通操作行一致（name=COMPACT_OPERATION_NAME，
        摘要正文即操作结果）。单事务内先取全部保留行再整体替换：content 沿用
        原加密 blob 直接复制，不重新加解密。运行中任务已提交的记录同样被压缩
        （本任务此后的操作以新 operationIndex 追加，position 接续重排后的尾部）。
        """
        def compact(conn):
            self._transaction(conn)
            self._context(conn, contextID)
            self._task(conn, contextID, taskID)
            if type(operationIndex) is not int or operationIndex < 1:
                raise _StateConflict("操作序号必须是正整数")
            if conn.execute(
                "SELECT 1 FROM records WHERE contextID=? AND taskID=? AND operationIndex=?",
                (contextID, taskID, operationIndex),
            ).fetchone():
                raise _StateConflict("操作已经存在")
            if type(keepFromPosition) is not int or keepFromPosition < 1:
                raise _StateConflict("压缩保留位置必须是正整数")
            if not conn.execute(
                "SELECT 1 FROM records WHERE contextID=? AND position<?", (contextID, keepFromPosition),
            ).fetchone():
                raise _StateConflict("没有可压缩的前段记录")
            keptRows = conn.execute(
                "SELECT position, taskID, operationIndex, kind, status, content, createdAt "
                "FROM records WHERE contextID=? AND position>=? ORDER BY position",
                (contextID, keepFromPosition),
            ).fetchall()
            if not keptRows:
                raise _StateConflict("压缩保留位置之后没有记录")
            if not isinstance(summaryText, str) or not summaryText:
                raise _StateConflict("压缩摘要正文无效")
            encodedSummary = self._encode({
                "name": COMPACT_OPERATION_NAME,
                "args": {},
                "result": {"modelText": summaryText, "display": ""},
            })
            conn.execute("DELETE FROM records WHERE contextID=?", (contextID,))
            conn.execute(
                "INSERT INTO records VALUES (?, ?, ?, ?, 'operation', 'done', ?, ?)",
                (contextID, 1, taskID, operationIndex, encodedSummary, time.time()),
            )
            for position, row in enumerate(keptRows, start=2):
                conn.execute(
                    "INSERT INTO records VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (contextID, position, row["taskID"], row["operationIndex"],
                     row["kind"], row["status"], row["content"], row["createdAt"]),
                )
            self._touch(conn, contextID)

        await self._run(lambda: self._db.run(compact), write=True)
