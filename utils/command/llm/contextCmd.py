"""
utils/command/llm/contextCmd.py

llm context 控制台子命令：查看工作上下文的列表与详情（只读）。

排查 LLM 跨轮行为的入口——历史记录、压缩摘要与任务执行情况都存在
llmContext.db 且内容列加密，本命令把解密后的实际存储展示给 ops。
"""

import json
import time

from utils.llm.context.history import RECORD_STATUS_LABELS, RECEIPT_OUTCOME_LABELS
from utils.llm.context.lifecycle import getContextStore
from utils.llm.context.store import ContextStorageError, StorageNotInitialized
from utils.llm.operation.types import COMPACT_OPERATION_NAME

from .._helpRender import renderSubcommands




# 列表每页条数；更早的上下文用 --page <n> 翻页（定位解析仍用全量）
_PAGE_SIZE = 20

# 预览与详情里参数 / 结果的截断长度；预览压成单行，详情比给模型看的历史块宽
_PREVIEW_MAX_CHARS = 36
_ARG_MAX_CHARS = 2048
_RESULT_MAX_CHARS = 2048

# 任务状态到展示文字（与记录状态标签同风格，仅本命令使用）
_TASK_STATUS_LABELS = {
    "running": "运行中",
    "completed": "已完成",
    "limitReached": "达到调用上限",
    "stopped": "已停止",
    "failed": "失败",
    "interrupted": "已中断（重启）",
}

# 子命令速查表（用法提示的数据源；新增子命令时同步此处与分发分支）
_CONTEXT_SUBCOMMANDS = {
    "(无参数) [--page <n>]": "列出工作上下文（* 为聊天当前指向，--page 翻页）",
    "show <id|chatID>": "查看单个上下文的任务与操作记录（contextID 前缀或 chatID）",
    "delete <id|chatID>": "删除一个工作上下文（含任务与记录；有运行中任务时拒绝）",
}

# 存储尚未初始化（还没跑过 LLM 任务，建表延迟到第一个任务）时的提示
_UNINITIALIZED_HINT = "还没有任何工作上下文（存储尚未初始化，第一个 LLM 任务运行时会自动建库）\n"




def _formatTime(timestamp: float, withDate=True) -> str:
    fmt = "%m-%d %H:%M:%S" if withDate else "%H:%M:%S"
    return time.strftime(fmt, time.localtime(timestamp))


def _pageSlice(rows: list[dict], page: int) -> tuple[list[dict], int, int]:
    """算出当前页的行与页码信息；页码越界时收到最后一页。"""
    totalPages = max(1, (len(rows) + _PAGE_SIZE - 1) // _PAGE_SIZE)
    page = max(1, min(page, totalPages))
    start = (page - 1) * _PAGE_SIZE
    return rows[start:start + _PAGE_SIZE], page, totalPages


def _renderPreviewLine(content: dict) -> str:
    """把最后一条记录渲染成单行预览：正文优先，压缩记录展示摘要，工具调用展示函数名。"""
    name = content.get("name", "?")
    args = content.get("args") or {}
    if name == COMPACT_OPERATION_NAME:
        text = (content.get("result") or {}).get("modelText") or ""
    elif name == "message":
        text = args.get("text") or ""
    elif name == "tool":
        text = args.get("name") or name
    else:
        text = name
    text = " ".join(text.split())[:_PREVIEW_MAX_CHARS] + ("..." if len(text) > _PREVIEW_MAX_CHARS else "")
    return f"      {text}" if text else "      （空）"


def _formatContextList(pageRows: list[dict], page: int, totalPages: int, total: int, previews: dict) -> str:
    """渲染一页上下文列表：元信息一行、预览一行；* 标记聊天当前指向。"""
    if not pageRows:
        return "没有任何工作上下文\n"

    lines = []
    for row in pageRows:
        mark = "*" if row["isCurrent"] else " "
        lines.append(
            f"  {mark} {row['contextID'][:8]}  chat {row['chatID']}"
            f"  {_formatTime(row['lastActivity'])}"
            f"  记录 {row['recordCount']}  任务 {row['taskCount']}"
            + (f"（{row['runningCount']} 运行中）" if row["runningCount"] else "")
        )
        content = previews.get(row["contextID"])
        lines.append(_renderPreviewLine(content) if content is not None else "      （无记录）")
    if totalPages > 1:
        lines.append(f"  共 {total} 个上下文，第 {page}/{totalPages} 页；用 --page <n> 翻页")
    lines.append("用 llm context show <contextID 前缀或 chatID> 查看详情\n")
    return "\n".join(lines)


def _resolveContextID(rows: list[dict], token: str) -> str:
    """把 contextID 前缀或 chatID 解析成唯一 contextID；无匹配或多匹配时报错。"""
    byChat = [row for row in rows if row["isCurrent"] and row["chatID"] == token]
    if len(byChat) == 1:
        return byChat[0]["contextID"]
    byPrefix = [row for row in rows if row["contextID"].startswith(token)]
    if not byChat and not byPrefix:
        raise ValueError("没有匹配的工作上下文")
    if len(byPrefix) > 1:
        raise ValueError(f"前缀匹配到 {len(byPrefix)} 个上下文，请加长前缀区分")
    return byPrefix[0]["contextID"]


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + "……（已截断）"


def _renderRecord(record: dict) -> list[str]:
    """渲染一条操作记录；压缩记录整段展开摘要正文。"""
    content = record["content"]
    name = content.get("name", "?")
    status = RECORD_STATUS_LABELS.get(record["status"], record["status"])
    head = f"  #{record['position']} {name} → {status}"
    if record.get("createdAt"):
        head += f"  {_formatTime(record['createdAt'], withDate=False)}"
    lines = [head]

    if name == COMPACT_OPERATION_NAME:
        summary = (content.get("result") or {}).get("modelText") or ""
        lines.append("    摘要：" + _truncate(summary, _RESULT_MAX_CHARS))
        return lines

    argsText = json.dumps(content.get("args", {}), ensure_ascii=False)
    lines.append("    参数：" + _truncate(argsText, _ARG_MAX_CHARS))
    saved = content.get("result") or {}
    resultText = saved.get("modelText") or ""
    if resultText:
        lines.append("    结果：" + _truncate(resultText, _RESULT_MAX_CHARS))
    # 结果过长的记录只显示开头：标明全文是已保存还是已释放，控制台不展开全文
    released = saved.get("materialReleased")
    if released:
        lines.append(f"    材料：完整内容 {released} 字，已释放")
    elif saved.get("material"):
        total = saved.get("materialChars") or len(saved["material"])
        lines.append(f"    材料：完整内容 {total} 字，已保存")
    receipt = content.get("receipt")
    if receipt:
        outcome = RECEIPT_OUTCOME_LABELS.get(receipt.get("outcome"), receipt.get("outcome", "?"))
        line = f"    回执：{outcome}"
        if receipt.get("at"):
            line += f"  {_formatTime(receipt['at'], withDate=False)}"
        lines.append(line)
        if receipt.get("text"):
            lines.append("    正文：" + _truncate(receipt["text"], _RESULT_MAX_CHARS))
    return lines


async def _formatContextDetail(token: str) -> str:
    """定位上下文并渲染详情：元信息、任务列表、全部操作记录。"""
    store = getContextStore()
    rows = await store.listContexts()
    contextID = _resolveContextID(rows, token)

    info = await store.contextInfo(contextID)
    context = info["context"]
    lines = [f"上下文 {contextID}  chat {context['chatID']}"]
    if context.get("parentContextID"):
        lines.append(f"  fork 自 {context['parentContextID']}@{context['parentPosition']}")
    lines.append(f"  活跃 {_formatTime(context['lastActivity'])}")

    if info["tasks"]:
        lines.append("任务：")
        for task in info["tasks"]:
            status = _TASK_STATUS_LABELS.get(task["status"], task["status"])
            lines.append(f"  {task['taskID'][:8]}  {status}  模型调用 {task['modelCalls']}")
    else:
        lines.append("任务：（无）")

    records = await store.readRecords(contextID)
    lines.append(f"记录（{len(records)} 条）：")
    if not records:
        lines.append("  （空）")
    for record in records:
        lines.extend(_renderRecord(record))

    return "\n".join(lines) + "\n"


async def _deleteContext(token: str) -> None:
    """定位并删除一个上下文；业务拒绝（如仍有运行中任务）与故障分开报告。"""
    try:
        store = getContextStore()
        rows = await store.listContexts()
        contextID = _resolveContextID(rows, token)
        await store.deleteContext(contextID)
        print(f"已删除工作上下文 {contextID}\n")
    except ValueError as e:
        print(f"❌ {e}\n")
    except StorageNotInitialized:
        print(_UNINITIALIZED_HINT)
    except ContextStorageError as e:
        print(f"❌ {e}\n")
    except Exception as e:
        print(f"❌ 删除失败：{e}\n")


async def _printContextDetail(token: str) -> None:
    try:
        print(await _formatContextDetail(token))
    except ValueError as e:
        print(f"❌ {e}\n")
    except StorageNotInitialized:
        print(_UNINITIALIZED_HINT)
    except Exception as e:
        print(f"❌ 读取失败：{e}\n")




async def _printContextList(page: int = 1) -> None:
    """取一页上下文与它们的最后记录预览并打印。"""
    try:
        store = getContextStore()
        rows = await store.listContexts()
        pageRows, page, totalPages = _pageSlice(rows, page)
        previews = await store.latestPreviews([row["contextID"] for row in pageRows])
        print(_formatContextList(pageRows, page, totalPages, len(rows), previews))
    except StorageNotInitialized:
        print(_UNINITIALIZED_HINT)
    except Exception as e:
        print(f"❌ 读取失败：{e}\n")




async def handleContextCommand(rest: list[str], app):
    """llm context 的分发：无参数（可 --page）列上下文，show 看单个详情。"""
    if not rest or rest[0].lower() == "--page":
        page = 1
        if rest:
            if len(rest) < 2 or not rest[1].isdigit():
                print("❌ --page 需要一个正整数页码\n")
                return
            page = int(rest[1])
        await _printContextList(page)
        return

    if rest[0].lower() == "show":
        if len(rest) < 2:
            print(renderSubcommands("/llm context 可用的子命令有", _CONTEXT_SUBCOMMANDS))
            return
        await _printContextDetail(rest[1])
    elif rest[0].lower() == "delete":
        if len(rest) < 2:
            print(renderSubcommands("/llm context 可用的子命令有", _CONTEXT_SUBCOMMANDS))
            return
        await _deleteContext(rest[1])
    else:
        print(renderSubcommands("/llm context 可用的子命令有", _CONTEXT_SUBCOMMANDS))
