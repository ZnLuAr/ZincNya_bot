"""
utils/afc/tools/web/searcher.py

网页搜索：DuckDuckGo HTML 端点抓取与结果解析。

DuckDuckGo 按 TLS 指纹反爬：Python 默认指纹的请求（aiohttp 等）会被直接丢弃，
连响应都不给；所以这里的请求不走 fetcher 的 aiohttp Session，改用 curl_cffi
模拟浏览器指纹发起。端点域名固定为 DuckDuckGo，模型不能指定别的地址。

结果页里每条结果的链接经 //duckduckgo.com/l/?uddg=<编码后的真实地址> 包装，
解析时解开取真实 URL；广告位偶尔直接给真实链接，同样接受。抓回的 HTML 用
BeautifulSoup 解析成 (标题, 链接, 摘要) 列表，交给 __init__.py 的 searchWeb
格式化。
"""

import asyncio
from urllib.parse import urljoin, urlsplit, parse_qs

from bs4 import BeautifulSoup
from curl_cffi.requests import AsyncSession
from curl_cffi.requests.errors import RequestsError

from utils.core.logger import logSystemEvent, LogLevel, LogChildType

from .config import (
    WEB_FETCH_MAX_RETRIES,
    WEB_FETCH_RETRY_BACKOFF_SECONDS,
    WEB_FETCH_TIMEOUT_SECONDS,
    WEB_SEARCH_ENGINE,
    WEB_SEARCH_MAX_RESULTS,
    WEB_SEARCH_SNIPPET_MAX_CHARS,
)
from .fetcher import _validateURL


_DDGO_HTML_ENDPOINT = "https://html.duckduckgo.com/html/"

# curl_cffi 的浏览器指纹档位；chrome 是其默认维护最积极的档
_IMPERSONATE = "chrome"

# DDG 对可疑请求返回 HTTP 202 + 验证页（正文没有结果结构），与真正的空结果区分开
_DDGO_CHALLENGE_STATUS = 202


# DuckDuckGo HTML 端点；换引擎属于换实现，不作为配置项
_ENDPOINTS = {
    "duckduckgo": _DDGO_HTML_ENDPOINT,
}


async def searchWebPages(query: str, *, proxy: str | None = None) -> dict:
    """
    搜一次网页，返回结果 dict：ok / query / results / error。

    results 是 (title, url, snippet) 的列表，已剔除通不过地址校验的结果并
    截到条数上限。失败不对外抛异常（取消除外），原因写 error 字段，结束前
    记一条 ops 日志。超时与重试沿用 WEB_FETCH_*（同一网络环境）。
    """
    result = {"ok": False, "query": query, "results": [], "error": ""}

    endpoint = _ENDPOINTS.get(WEB_SEARCH_ENGINE)
    if endpoint is None:
        result["error"] = f"不支持的搜索引擎配置：{WEB_SEARCH_ENGINE}"
        await _logSearchResult(result)
        return result

    for attempt in range(WEB_FETCH_MAX_RETRIES + 1):
        try:
            status, results = await _requestSearch(endpoint, query, proxy)
            if status == _DDGO_CHALLENGE_STATUS:
                result["error"] = "搜索引擎返回了反爬验证页（HTTP 202），稍后再试"
                break
            if status != 200:
                result["error"] = f"HTTP {status}"
                break

            results = [entry for entry in results if _validateURL(entry["url"])[0]]
            result["results"] = results[:WEB_SEARCH_MAX_RESULTS]
            if result["results"]:
                result["ok"] = True
            else:
                result["error"] = "没有搜到可用的结果（关键词可能太偏，或结果页结构有变）"
            break
        except (asyncio.TimeoutError, RequestsError) as e:
            if attempt < WEB_FETCH_MAX_RETRIES:
                await asyncio.sleep(WEB_FETCH_RETRY_BACKOFF_SECONDS)
                continue
            result["error"] = f"搜索请求失败（{attempt + 1} 次尝试均出错）：{type(e).__name__} {e}"
            break
        except Exception as e:
            result["error"] = f"搜索时出现意外异常：{type(e).__name__} {e}"
            break

    await _logSearchResult(result)
    return result


async def _requestSearch(endpoint: str, query: str, proxy: str | None) -> tuple[int, list[dict]]:
    """发一次搜索请求，交回 (HTTP 状态码, 解析出的结果列表)。"""
    # 搜索频率低，不复用全局会话：每次开一个、用完即关，省掉生命周期管理
    async with AsyncSession(
        impersonate=_IMPERSONATE, timeout=WEB_FETCH_TIMEOUT_SECONDS, proxy=proxy,
    ) as session:
        resp = await session.get(endpoint, params={"q": query})
        return resp.status_code, _parseResults(resp.text)


def _parseResults(html: str) -> list[dict]:
    """解析 DuckDuckGo HTML 结果页；页面结构对不上时交回空列表，不抛异常。"""
    try:
        soup = BeautifulSoup(html, "lxml")
    except Exception:
        try:
            soup = BeautifulSoup(html, "html.parser")
        except Exception:
            return []

    results: list[dict] = []
    for block in soup.select("div.result"):
        link = block.select_one("a.result__a")
        if link is None:
            continue

        url = _unwrapDdgHref(link.get("href") or "")
        if not url:
            continue

        snippetTag = block.select_one(".result__snippet")
        snippet = snippetTag.get_text(" ", strip=True) if snippetTag else ""
        results.append({
            "title": link.get_text(" ", strip=True),
            "url": url,
            "snippet": snippet[:WEB_SEARCH_SNIPPET_MAX_CHARS],
        })

    return results


def _unwrapDdgHref(href: str) -> str:
    """
    解开结果链接的 uddg 重定向包装，交回真实地址。

    普通结果的链接形如 //duckduckgo.com/l/?uddg=<URL 编码的真实地址>，广告位
    偶尔直接给真实链接（协议相对 // 开头）。解不出或不是 http(s) 的交回空串。
    """
    if not href:
        return ""

    absolute = urljoin("https://duckduckgo.com", href)
    split = urlsplit(absolute)

    if split.hostname == "duckduckgo.com" and split.path == "/l/":
        # parse_qs 已经把 uddg 的值解码过一次，不能再 unquote（会二次解码）
        target = parse_qs(split.query).get("uddg", [""])[0]
        candidate = target or ""
    else:
        candidate = absolute

    if not candidate.startswith(("http://", "https://")):
        return ""
    return candidate


async def _logSearchResult(result: dict) -> None:
    """把搜索结果写进 ops 日志，失败单独用 WARNING 级别便于排查。"""
    query = result.get("query", "?")

    if result.get("ok"):
        await logSystemEvent(
            "网页搜索完成",
            f"{query} | {len(result['results'])} 条结果",
            LogLevel.INFO,
            LogChildType.WITH_ONE_CHILD,
        )
        return

    await logSystemEvent(
        "网页搜索失败",
        f"{query} | {result.get('error') or '未知错误'}",
        LogLevel.WARNING,
        LogChildType.WITH_ONE_CHILD,
    )
