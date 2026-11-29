"""
白名单数据层

IO 操作与业务逻辑：ensure/load/save、权限检查、CRUD 操作、/start 鉴权与通知
"""

import os
import json
import time

from config import WHITELIST_MAX_NOTIFY_CACHE, WHITELIST_NOTIFY_COOLDOWN, WHITELIST_PATH, Permission

from utils.core.logger import logAction, LogLevel, LogChildType
from utils.operators import getOperatorsWithPermission


_lastNotifyTime: dict[str, float] = {}




def ensureWhitelistFile():
    os.makedirs(os.path.dirname(WHITELIST_PATH) , exist_ok=True)
    if not os.path.exists(WHITELIST_PATH):
        with open(WHITELIST_PATH , "w" , encoding="utf-8") as f:
            json.dump({"allowed": {} , "suspended": {}} , f , ensure_ascii=False , indent=2)


def loadWhitelistFile():
    from utils.core.fileCache import getWhitelistCache
    ensureWhitelistFile()
    cache = getWhitelistCache()
    return cache.get()


def saveWhitelistFile(data):
    from utils.core.fileCache import getWhitelistCache
    cache = getWhitelistCache()
    cache.set(data)


def whetherAuthorizedUser(userID: int | str) -> bool:
    data = loadWhitelistFile()
    userID = str(userID)
    return userID in data.get("allowed" , {}) and userID not in data.get("suspended" , {})


def getAllowedUserIDs() -> list[str]:
    """
    返回所有 allowed 用户的 chatID 列表（按 whitelist 插入顺序）。

    不包含 suspended 用户。顺序与 /send -c 选择列表一致。
    复用 loadWhitelistFile() 的 fileCache,不重复读盘。
    """
    data = loadWhitelistFile()
    return list(data.get("allowed", {}).keys())




def userOperation(operation , userID:str|None=None , comment=None) -> bool | dict:

    data = loadWhitelistFile()
    userID = str(userID) if userID else None

    match operation:
        case "addUser":
            if userID not in data["allowed"]:
                data["allowed"][userID] = {"comment": ""}
                saveWhitelistFile(data)
                return True
            return False

        case "deleteUser":
            if userID in data["allowed"]:
                data["allowed"].pop(userID)
                saveWhitelistFile(data)
                return True
            return False

        case "suspendUser":
            if userID in data["allowed"] and userID not in data["suspended"]:
                data["suspended"][userID] = data["allowed"].pop(userID)
                saveWhitelistFile(data)
                return True
            return False

        case "unsuspendUser":
            if userID in data["suspended"]:
                data["allowed"][userID] = data["suspended"].pop(userID)
                saveWhitelistFile(data)
                return True
            return False

        case "listUsers":
            return dict(data)

        case "setComment":
            if userID in data["allowed"]:
                data["allowed"][userID]["comment"] = comment
            elif userID in data["suspended"]:
                data["suspended"][userID]["comment"] = comment
            else:
                return False
            saveWhitelistFile(data)
            return True

        case _:
            raise ValueError(f"未知的操作类型喵：{operation}")




async def handleStart(update , context):
    user = update.effective_user
    userID = str(user.id)
    userName = user.username or "Unknown"
    name = f"{user.first_name} {user.last_name or ''}".strip()

    if not whetherAuthorizedUser(userID):
        # 冷却期内不重复通知 operator（防止刷 /start 轰炸）
        now = time.monotonic()
        lastTime = _lastNotifyTime.get(userID)

        # 没有记录就是没通知过，不能拿 0 当「上次通知时间」：time.monotonic() 是开机以来的秒数，
        # bot 在开机不足一个冷却周期内启动时，0 会被当成刚通知过，通知发不出去
        if lastTime is None or now - lastTime > WHITELIST_NOTIFY_COOLDOWN:
            # 清理过期条目（语义上等同于"从未记录"，删除后若再触发会正确重新通知）
            expired = [k for k, t in _lastNotifyTime.items() if now - t > WHITELIST_NOTIFY_COOLDOWN]
            for k in expired:
                del _lastNotifyTime[k]
            # 安全上限兜底（正常情况不触发）
            if len(_lastNotifyTime) >= WHITELIST_MAX_NOTIFY_CACHE:
                del _lastNotifyTime[next(iter(_lastNotifyTime))]
            _lastNotifyTime[userID] = now
            notifyText = (
                f"有不认识的人碰到锌酱了喵——\n\n"
                f"用户：{name}\n"
                f"用户名：@{userName}\n"
                f"ID：{userID}"
            )
            for opID in getOperatorsWithPermission(Permission.NOTIFY):
                try:
                    await context.bot.send_message(chat_id=int(opID), text=notifyText)
                except Exception:
                    pass

        await logAction(
            update.effective_user,
            "未授权访问",
            f"{name}(@{userName} / {userID})",
            LogLevel.WARNING,
            LogChildType.WITH_ONE_CHILD
        )
        return

    await update.message.reply_text("欢迎回来喵——")
