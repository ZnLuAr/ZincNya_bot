"""
utils/chatHistory.py

加密聊天记录存储模块，使用 SQLite + Fernet 实现本地加密存储。

主要功能：
    - 自动生成并管理加密密钥
    - 加密存储聊天消息
    - 按 chatID 查询历史记录
    - 清空聊天记录
    - 自动清理超出限制的旧消息


================================================================================
数据存储
================================================================================

数据库文件：data/chatHistory.db
密钥文件：data/.chatKey（自动生成，请勿删除或泄露）

数据库表结构 messages：
    - id:           INTEGER PRIMARY KEY
    - chat_id:      TEXT        聊天对象 ID
    - direction:    TEXT        消息方向 ('incoming' / 'outgoing')
    - sender:       TEXT        发送者名称
    - content:      BLOB        加密后的消息内容
    - timestamp:    DATETIME    消息时间戳


================================================================================
存储限制
================================================================================

每个聊天的消息数量上限由 config.py 中的 CHAT_HISTORY_LIMIT 控制。
当某个聊天的消息数量超过此限制时，saveMessage 会先将最旧的消息归档到
data/chatBackup/，然后删除。

默认值：131072 条

归档文件：
    - 格式：archive_<chatID>_<YYYYMMDD>.db
    - 位置：data/chatBackup/
    - 特性：同一天的多次溢出会追加到同一个归档文件中
    - 内容：保持加密状态，使用相同的 SQLite 表结构

需要注意的是，归档的聊天记录为一次性建表，不纳入 Database 系统管理。


================================================================================
主要接口
================================================================================

saveMessage(chatID, direction, sender, content)
    保存一条消息到数据库（自动加密）
    当消息数量超过 CHAT_HISTORY_LIMIT 时，自动删除最旧的消息

recordBotMessage(chatID, content, telegramMessageID=None)
    把 bot 的发言记为对话历史（outgoing + BOT_DISPLAY_NAME 恒等对），
    返回新增记录 ID；重复（同 telegramMessageID 已入库）或失败返回 None。
    发送路径（sendLLMReply / sendMsg / chatScreen mainLoop）调用它而非裸
    saveMessage——「bot 何时该入库」的策略在此有主，新增发送路径 grep
    此名即得记录入口。LLM 发言带 telegramMessageID：聊天库按 (chatID,
    消息 ID) 去重，且记录 ID 可回填到发言操作，供工作上下文补新时跳过

loadMessagesSince(chatID, afterID, limit, excludeTelegramIDs=())
    从聊天库位置 afterID 之后取「最近 limit 条」消息（afterID=0 表示从头，
    即最近 limit 条），超出的旧消息不接入并报告省略条数。返回
    (messages, omittedCount, coveredMaxID)：messages 按时间升序且含 id /
    telegramMessageID；coveredMaxID 是本次窗口覆盖到的最大位置（含被
    excludeTelegramIDs 跳过的），调用方以此推进接入位置，避免重复读取

recordBotReaction(chatID, emoji)
    把 bot 加的 reaction 记为对话历史，格式与用户的 reaction 一致

loadHistory(chatID, limit=0, offset=0)
    加载指定聊天的历史记录（自动解密）

    参数：
        - chatID:   聊天对象 ID
        - limit:    返回的最大条数（0 表示不限制，加载全部）
        - offset:   跳过的条数（用于分页）

    返回 List[dict]，每个 dict 包含:
        - direction: 'incoming' / 'outgoing'
        - sender: str
        - content: str
        - timestamp: datetime

getChatList()
    获取所有有记录的 chatID 列表

clearHistory(chatID=None)
    清空指定聊天的记录，若 chatID 为 None 则清空全部

getMessageCount(chatID=None)
    获取消息数量

"""

import os
import sqlite3
from contextlib import closing
from datetime import datetime
from typing import List, Optional

from config import (
    DB_PATH,
    DB_TIMESTAMP_FORMAT,
    CHAT_BACKUP_DIR,
    CHAT_HISTORY_LIMIT,
    BOT_DISPLAY_NAME,
)

from utils.core.database import Database
from utils.core.schema import loadSchema
from utils.core.crypto import getFernet
from utils.core.logger import logSystemEvent, LogLevel


TIMESTAMP_FORMAT_DATE = "%Y%m%d"                # 归档文件名日期格式
TIMESTAMP_FORMAT_DATETIME = DB_TIMESTAMP_FORMAT  # 数据库时间戳格式（复用 config）
TIMESTAMP_FORMAT_DISPLAY = "%Y/%m/%d"           # 日期分隔符显示格式




# ============================================================================
# 数据库实例与初始化
# ============================================================================

chatHistoryDB = Database(DB_PATH, "ChatHistory")


def _initSchema(conn):
    """初始化表结构，旧库仅补充可空的消息 ID，保留原记录。"""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(messages)")}
    if columns and "telegram_message_id" not in columns:
        conn.execute("ALTER TABLE messages ADD COLUMN telegram_message_id INTEGER")
    conn.executescript(loadSchema("chatHistory"))


def initDatabase():
    """初始化聊天记录数据库（由 appLifecycle 调用）"""
    chatHistoryDB.initSchema(_initSchema)




# ============================================================================
# 消息存储与读取
# ============================================================================

async def _archiveOverflow(chatID: str, overflowCount: int) -> bool:
    """
    将即将被删除的溢出消息归档到独立的 SQLite 数据库。

    参数：
        chatID:         聊天对象 ID
        overflowCount:  需要归档的消息数量

    返回：
        成功返回 True，失败返回 False

    归档文件：
        data/chatBackup/archive_<chatID>_<YYYYMMDD>.db
        同一天的多次溢出会追加到同一个归档文件中。
    """
    try:
        def _query(conn):
            # 在归档与删除期间串行化本库写入，删除只针对本次已归档的记录。
            conn.execute("BEGIN IMMEDIATE")
            currentCount = conn.execute(
                "SELECT COUNT(*) FROM messages WHERE chat_id = ?", (str(chatID),),
            ).fetchone()[0]
            actualOverflow = max(0, currentCount - CHAT_HISTORY_LIMIT)
            dateStr = datetime.now().strftime(TIMESTAMP_FORMAT_DATE)
            archiveFilename = f"archive_{chatID}_{dateStr}.db"
            archivePath = os.path.join(CHAT_BACKUP_DIR, archiveFilename)

            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT id, chat_id, direction, sender, content, timestamp, telegram_message_id
                FROM messages
                WHERE chat_id = ?
                ORDER BY timestamp ASC, id ASC
                LIMIT ?
                """,
                (str(chatID), actualOverflow)
            )
            overflowMessages = cursor.fetchall()

            if not overflowMessages:
                return True, archiveFilename

            os.makedirs(CHAT_BACKUP_DIR, exist_ok=True)

            # 归档数据库：一次性临时文件，不纳入 Database 管理
            with closing(sqlite3.connect(archivePath)) as archiveConn:
                archiveCursor = archiveConn.cursor()

                _initSchema(archiveConn)

                archiveCursor.executemany(
                    """
                    INSERT INTO messages (chat_id, direction, sender, content, timestamp, telegram_message_id)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(chat_id, telegram_message_id) DO NOTHING
                    """,
                    [(msg[1], msg[2], msg[3], msg[4], msg[5], msg[6]) for msg in overflowMessages]
                )

                archiveConn.commit()

            cursor.executemany("DELETE FROM messages WHERE id = ?", [(msg[0],) for msg in overflowMessages])
            return True, archiveFilename

        success, archiveFilename = await chatHistoryDB.run(_query)

        await logSystemEvent(
            "聊天记录归档成功喵",
            f"Chat {chatID}: {overflowCount} 条 → {archiveFilename}",
            LogLevel.INFO
        )
        return success

    except Exception as e:
        await logSystemEvent(
            "❌ 聊天记录归档失败……",
            f"Chat {chatID}: {str(e)}",
            LogLevel.ERROR,
            exception=e
        )
        return False


async def _saveMessage(
    chatID: str, direction: str, sender: str, content: str,
    *, telegramMessageID: int | None = None, timestamp: str | None = None,
) -> int | None:
    """
    加密并提交消息，返回新增记录 ID；重复来信或保存失败返回 None。

    Telegram 消息由聊天 ID 和消息 ID 唯一定位。插入与重复判断在同一事务内完成；
    超限归档在提交后执行，归档失败时保留旧记录。
    """
    try:
        fernet = getFernet()
        encryptedContent = fernet.encrypt(content.encode("utf-8"))
        localTimestamp = timestamp or datetime.now().strftime(TIMESTAMP_FORMAT_DATETIME)

        def _insertAndCount(conn):
            cursor = conn.cursor()

            cursor.execute(
                """INSERT INTO messages
                   (chat_id, direction, sender, content, timestamp, telegram_message_id)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(chat_id, telegram_message_id) DO NOTHING""",
                (str(chatID), direction, sender, encryptedContent, localTimestamp, telegramMessageID)
            )
            if cursor.rowcount == 0:
                return None, 0
            recordID = cursor.lastrowid

            # 检查是否超出限制
            cursor.execute("SELECT COUNT(*) FROM messages WHERE chat_id = ?", (str(chatID),))
            return recordID, cursor.fetchone()[0]

        recordID, currentCount = await chatHistoryDB.run(_insertAndCount)
        if recordID is None:
            return None

        # 如果超出限制，归档并删除旧消息
        if currentCount > CHAT_HISTORY_LIMIT:
            overflowCount = currentCount - CHAT_HISTORY_LIMIT

            # 归档旧消息
            if not await _archiveOverflow(chatID, overflowCount):
                await logSystemEvent(
                    "❌ 归档失败，先保留旧消息……",
                    f"Chat {chatID}",
                    LogLevel.WARNING
                )

        return recordID

    except Exception as e:
        await logSystemEvent(
            "❌ 消息保存失败……",
            f"Chat {chatID}: {str(e)}",
            LogLevel.ERROR,
            exception=e
        )
        return None


async def saveMessage(chatID: str, direction: str, sender: str, content: str) -> bool:
    """保存本地产生的消息；自动加密、超限归档，失败返回 False。"""
    return await _saveMessage(chatID, direction, sender, content) is not None


async def recordIncomingMessage(
    chatID: str, sender: str, content: str, *, telegramMessageID: int, timestamp: str,
) -> int | None:
    """记录来信及原始时间，返回新增记录 ID；重复或失败返回 None。"""
    return await _saveMessage(
        chatID, "incoming", sender, content,
        telegramMessageID=telegramMessageID, timestamp=timestamp,
    )


async def recordBotMessage(
    chatID: str, content: str, *, telegramMessageID: int | None = None,
) -> int | None:
    """
    把 bot 的发言记为对话历史（outgoing + BOT_DISPLAY_NAME 恒等对）。

    发送路径（sendLLMReply / sendMsg / chatScreen mainLoop）调用它而非裸
    saveMessage——「bot 何时该入库」的策略在此有主，新增发送路径 grep 此名即得记录入口。
    LLM 发言传 telegramMessageID：同一条消息重复入库自然去重，返回的记录 ID
    供发言操作关联（工作上下文补新时跳过已呈现的发言）。

    返回新增记录 ID；重复（同 telegramMessageID 已入库）或保存失败返回 None。
    只关心成功与否的旧调用方按真值使用不受影响。
    """
    return await _saveMessage(
        chatID, "outgoing", BOT_DISPLAY_NAME, content,
        telegramMessageID=telegramMessageID,
    )


async def recordBotReaction(chatID: str, emoji: str) -> bool:
    """
    把 bot 加的 reaction 记为对话历史。

    direction 与 content 的写法同 handlers/reaction.py 记录的用户 reaction；
    返回同 saveMessage。
    """
    return await saveMessage(chatID, "reaction", BOT_DISPLAY_NAME, f"回应了 {emoji}")


async def loadHistory(chatID: str, limit: int = 0, offset: int = 0) -> List[dict]:
    """
    加载指定聊天的历史记录（自动解密）。

    参数：
        chatID:     聊天对象 ID
        limit:      返回的最大条数（0 表示不限制，加载全部）
        offset:     跳过的条数（用于分页）

    返回：
        消息列表，每条消息包含：
            - direction: 'incoming' / 'outgoing'
            - sender: str
            - content: str（解密后的明文）
            - timestamp: datetime
    """
    try:
        fernet = getFernet()

        def _query(conn):
            cursor = conn.cursor()

            if limit > 0:
                cursor.execute(
                    """
                    SELECT id, direction, sender, content, timestamp
                    FROM messages
                    WHERE chat_id = ?
                    ORDER BY timestamp DESC, id DESC
                    LIMIT ? OFFSET ?
                    """,
                    (str(chatID), limit, offset)
                )
            else:
                cursor.execute(
                    """
                    SELECT id, direction, sender, content, timestamp
                    FROM messages
                    WHERE chat_id = ?
                    ORDER BY timestamp DESC, id DESC
                    """,
                    (str(chatID),)
                )

            return cursor.fetchall()

        rows = await chatHistoryDB.run(_query)

        messages = []
        skippedCount = 0
        for row in rows:
            try:
                decryptedContent = fernet.decrypt(row["content"]).decode("utf-8")
                messages.append({
                    "id": row["id"],
                    "direction": row["direction"],
                    "sender": row["sender"],
                    "content": decryptedContent,
                    "timestamp": datetime.fromisoformat(row["timestamp"]) if row["timestamp"] else None
                })
            except Exception as e:
                # 解密失败的消息跳过（可能是密钥已更改）
                skippedCount += 1
                continue

        if skippedCount > 0:
            await logSystemEvent(
                "❌ 消息解密失败……",
                f"ChatID {chatID}: 有 {skippedCount} 条消息读取失败",
                LogLevel.WARNING
            )

        # 反转列表，让最旧的消息在前面
        messages.reverse()
        return messages

    except Exception as e:
        await logSystemEvent(
            "❌ 历史记录加载失败……",
            f"Chat {chatID}: {str(e)}",
            LogLevel.ERROR,
            exception=e
        )
        return []


async def loadMessagesSince(
    chatID: str,
    afterID: int,
    limit: int,
    *,
    excludeTelegramIDs: tuple[int, ...] | list[int] = (),
    excludeRowIDs: tuple[int, ...] | list[int] = (),
) -> tuple[List[dict], int, int]:
    """
    从聊天库位置 afterID 之后取最近 limit 条消息，供工作上下文按位置补新。

    afterID=0 表示没有接入位置（等同取最近 limit 条）。积压超出 limit 时接入
    最新的部分，更旧的省略（omittedCount 报条数，正文不提供）；两类排除都不算
    省略——触发消息（excludeTelegramIDs）已在当前请求块呈现，已关联发言
    （excludeRowIDs）已在操作记录呈现。

    返回 (messages, omittedCount, coveredMaxID)：messages 按时间升序，每条含
    id / telegramMessageID / direction / sender / content / timestamp；
    coveredMaxID 是窗口覆盖的最大位置（不排除任何消息，含被跳过的）——调用方
    以此推进接入位置，下轮不再重复读取。没有积压时 coveredMaxID 原样返回 afterID。

    读取或解密失败记日志并按无新增处理（空列表、位置不推进）；历史是增强，
    不因个别损坏阻断任务。
    """
    try:
        fernet = getFernet()

        def _query(conn):
            # 三条查询共用 BEGIN 固定的读快照：coveredMaxID 与窗口 rows 必须同口径，
            # 否则语句间隙提交的新消息会进 rows 却不进 coveredMaxID，调用方按
            # covered 推进位置后，下轮会把这条消息再补入一次
            conn.execute("BEGIN")
            cursor = conn.cursor()
            conditions = "chat_id = ? AND id > ?"
            params: list = [str(chatID), int(afterID)]

            def appendExclude(column: str, ids) -> None:
                nonlocal conditions
                if ids:
                    conditions += f" AND {column} NOT IN (%s)" % ",".join("?" for _ in ids)
                    params.extend(int(value) for value in ids)

            appendExclude("telegram_message_id", excludeTelegramIDs)
            appendExclude("id", excludeRowIDs)
            total = cursor.execute(
                f"SELECT COUNT(*) FROM messages WHERE {conditions}", params,
            ).fetchone()[0]
            coveredMaxID = cursor.execute(
                "SELECT MAX(id) FROM messages WHERE chat_id = ? AND id > ?",
                (str(chatID), int(afterID)),
            ).fetchone()[0]
            rows = cursor.execute(
                f"SELECT id, direction, sender, content, timestamp, telegram_message_id"
                f" FROM messages WHERE {conditions} ORDER BY id DESC LIMIT ?",
                [*params, int(limit)],
            ).fetchall()
            return total, coveredMaxID, rows

        total, coveredMaxID, rows = await chatHistoryDB.run(_query)
        messages = []
        skippedCount = 0
        for row in rows:
            try:
                decryptedContent = fernet.decrypt(row["content"]).decode("utf-8")
            except Exception:
                # 解密失败的消息跳过（可能是密钥已更改），不计省略也不阻断
                skippedCount += 1
                continue
            messages.append({
                "id": row["id"],
                "telegramMessageID": row["telegram_message_id"],
                "direction": row["direction"],
                "sender": row["sender"],
                "content": decryptedContent,
                "timestamp": datetime.fromisoformat(row["timestamp"]) if row["timestamp"] else None,
            })
        messages.reverse()

        omittedCount = max(0, total - len(rows))
        if skippedCount > 0:
            await logSystemEvent(
                "❌ 消息解密失败……",
                f"ChatID {chatID}: 补新窗口有 {skippedCount} 条消息读取失败",
                LogLevel.WARNING
            )
        return messages, omittedCount, coveredMaxID if coveredMaxID is not None else afterID

    except Exception as e:
        await logSystemEvent(
            "❌ 补新消息读取失败……",
            f"Chat {chatID}: {str(e)}",
            LogLevel.ERROR,
            exception=e
        )
        return [], 0, afterID


async def getChatList() -> List[dict]:
    """
    获取所有有记录的聊天列表。

    返回：
        聊天列表，每项包含：
            - chat_id: str
            - message_count: int
            - last_message_time: datetime
    """
    try:
        def _query(conn):
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT
                    chat_id,
                    COUNT(*) as message_count,
                    MAX(timestamp) as last_message_time
                FROM messages
                GROUP BY chat_id
                ORDER BY last_message_time DESC
                """
            )
            return cursor.fetchall()

        rows = await chatHistoryDB.run(_query)

        return [
            {
                "chat_id": row["chat_id"],
                "message_count": row["message_count"],
                "last_message_time": datetime.fromisoformat(row["last_message_time"]) if row["last_message_time"] else None
            }
            for row in rows
        ]

    except Exception as e:
        await logSystemEvent(
            "❌ 聊天列表获取失败……",
            str(e),
            LogLevel.ERROR,
            exception=e
        )
        return []


async def clearHistory(chatID: Optional[str] = None) -> bool:
    """
    清空聊天记录。

    参数：
        chatID:     指定要清空的聊天 ID，若为 None 则清空全部

    返回：
        成功返回 True，失败返回 False
    """
    try:
        def _query(conn):
            cursor = conn.cursor()
            if chatID:
                cursor.execute("DELETE FROM messages WHERE chat_id = ?", (str(chatID),))
            else:
                cursor.execute("DELETE FROM messages")

        await chatHistoryDB.run(_query)
        return True

    except Exception as e:
        await logSystemEvent(
            "❌ 记录清空失败……",
            str(e),
            LogLevel.ERROR,
            exception=e
        )
        return False


async def getMessageCount(chatID: Optional[str] = None) -> int:
    """
    获取消息数量。

    参数：
        chatID:     指定聊天 ID，若为 None 则返回全部消息数量

    返回：
        消息数量
    """
    try:
        def _query(conn):
            cursor = conn.cursor()
            if chatID:
                cursor.execute("SELECT COUNT(*) FROM messages WHERE chat_id = ?", (str(chatID),))
            else:
                cursor.execute("SELECT COUNT(*) FROM messages")
            return cursor.fetchone()[0]

        return await chatHistoryDB.run(_query)
    except Exception:
        return 0

# ============================================================================




def iterMessagesWithDateMarkers(messages: List[dict]):
    """
    遍历消息列表，在日期变化时 yield 日期标记。

    用于在显示/导出聊天记录时自动插入日期分隔符，提升长时间跨度记录的可读性。

    参数：
        messages: 消息列表（通常来自 loadHistory）

    Yields：
        ("date", date_str):    日期标记，格式 "YYYY/MM/DD"
        ("message", msg_dict): 消息对象

    示例：
        for item_type, item_data in iterMessagesWithDateMarkers(messages):
            if item_type == "date":
                print(f"[{item_data}]")
            else:
                print(f"  {item_data['content']}")
    """
    lastDate = None

    for msg in messages:
        if msg.get("timestamp"):
            currentDate = msg["timestamp"].date()

            # 日期变化时，先 yield 日期标记
            if currentDate != lastDate:
                yield ("date", currentDate.strftime(TIMESTAMP_FORMAT_DISPLAY))
                lastDate = currentDate

        # 然后 yield 消息本身
        yield ("message", msg)
