"""
utils/afc/tools/web

网页工具 - 让 LLM 搜索网页、读取公开网页或文本文件的文字内容。

主函数（供 AFC 调用）：
    - searchWeb: 搜一次网页，返回若干条结果（标题、链接、摘要）
    - readURL: 读取一个 http(s) 地址的文字内容

抓取、地址安全校验与正文提取在 fetcher.py；搜索抓取与结果解析在 searcher.py
（DuckDuckGo 按 TLS 指纹反爬，搜索不走 aiohttp）。这里只 import 模块而不
import 其中的函数名：registry 会把本包内定义的公开函数都登记为工具函数。
"""

from config import WEB_SEARCH_PROXY

from utils.afc.errors import ToolError

from . import fetcher, searcher
from .config import WEB_FETCH_MAX_CHARS, WEB_SEARCH_QUERY_MAX_CHARS


_TRUNCATED_NOTE = "（内容过长，只保留了开头部分）"
_TRUNCATED_NOTE_TEMPLATE = "（内容过长：原文共 {total} 字，只保留前 {kept} 字）"


# ==============================================================================
# 主入口（供 AFC registry 扫描）
# ==============================================================================

async def readURL(url: str) -> str:
    """
    读取一个公开网页或文本文件的文字内容。

    参数：
        url: 要读取的完整地址，必须以 http:// 或 https:// 开头

    返回：
        实际读取的地址、标题与正文文字；内容过长时只保留开头部分并标注
    """
    if not isinstance(url, str) or not url.strip():
        raise ToolError("url 不能为空")

    result = await fetcher.fetchURL(url.strip())
    if not result["ok"]:
        raise ToolError(f"读取失败：{result['error'] or '未知错误'}")

    return _formatResult(result)


async def searchWeb(query: str) -> str:
    """
    搜索网页，返回若干条结果。

    参数：
        query: 搜索词

    返回：
        搜索词与逐条结果；每条含标题、完整链接和摘要，链接可直接交给 readURL 读取。
        没有结果或结果不相关时，换关键词或换语言表述再搜一次，而不是直接放弃
    """
    if not isinstance(query, str) or not query.strip():
        raise ToolError("query 不能为空")
    query = query.strip()
    if len(query) > WEB_SEARCH_QUERY_MAX_CHARS:
        raise ToolError(f"query 过长（最多 {WEB_SEARCH_QUERY_MAX_CHARS} 字符）")

    result = await searcher.searchWebPages(query, proxy=WEB_SEARCH_PROXY)
    if not result["ok"]:
        raise ToolError(f"搜索失败：{result['error'] or '未知错误'}")

    return _formatSearchResult(result)




def _formatResult(result: dict) -> str:
    """把抓取结果排成给模型看的文字：地址、标题、截断标注、正文。"""
    text = result["text"]
    truncated = result["truncatedBytes"]
    note = _TRUNCATED_NOTE
    if len(text) > WEB_FETCH_MAX_CHARS:
        note = _TRUNCATED_NOTE_TEMPLATE.format(total=len(text), kept=WEB_FETCH_MAX_CHARS)
        text = text[:WEB_FETCH_MAX_CHARS]
        truncated = True

    lines = [f"地址：{result['finalUrl'] or result['requestedUrl']}"]
    if result["title"]:
        lines.append(f"标题：{result['title']}")
    if truncated:
        lines.append(note)
    lines.append("")
    lines.append(text)

    return "\n".join(lines)


def _formatSearchResult(result: dict) -> str:
    """把搜索结果排成给模型看的文字：搜索词 + 逐条 标题 / 链接 / 摘要。"""
    lines = [f"搜索：{result['query']}", ""]
    for index, entry in enumerate(result["results"], start=1):
        lines.append(f"{index}. {entry['title']}")
        lines.append(f"   {entry['url']}")
        if entry["snippet"]:
            lines.append(f"   {entry['snippet']}")

    return "\n".join(lines)
