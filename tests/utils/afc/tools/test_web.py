"""
tests/utils/afc/tools/test_web.py

测试网页工具 utils/afc/tools/web（读取与搜索）
"""

from unittest.mock import AsyncMock, patch

import pytest
from curl_cffi.requests.errors import RequestsError

from config import AFC_TOOL_RESULT_MAX_CHARS

from utils.afc.errors import ToolError
from utils.afc.tools.web import readURL, searchWeb, _formatResult, _TRUNCATED_NOTE_TEMPLATE
from utils.afc.tools.web.config import (
    WEB_FETCH_MAX_CHARS,
    WEB_FETCH_BLOCKED_HOSTS,
    WEB_SEARCH_MAX_RESULTS,
    WEB_SEARCH_QUERY_MAX_CHARS,
    WEB_SEARCH_SNIPPET_MAX_CHARS,
)
from utils.afc.tools.web.fetcher import (
    _isSafeIPAddress,
    _validateURL,
    _makeResult,
    _isTextContentType,
    _isBinaryContent,
    _normalizeText,
    _extractHTML,
)
from utils.afc.tools.web.searcher import searchWebPages, _parseResults, _unwrapDdgHref


# ============================================================================
# _isSafeIPAddress() 测试 — SSRF 防护
# ============================================================================

def test_is_safe_ip_public():
    """公网 IP 通过"""
    assert _isSafeIPAddress("8.8.8.8") is True
    assert _isSafeIPAddress("1.1.1.1") is True
    assert _isSafeIPAddress("2606:4700:4700::1111") is True


def test_is_safe_ip_private():
    """私有 IP 拒绝"""
    assert _isSafeIPAddress("192.168.1.1") is False
    assert _isSafeIPAddress("10.0.0.1") is False
    assert _isSafeIPAddress("172.16.0.1") is False
    assert _isSafeIPAddress("fd00::1") is False


def test_is_safe_ip_loopback():
    """回环地址拒绝"""
    assert _isSafeIPAddress("127.0.0.1") is False
    assert _isSafeIPAddress("::1") is False


def test_is_safe_ip_link_local():
    """链路本地地址拒绝"""
    assert _isSafeIPAddress("169.254.1.1") is False
    assert _isSafeIPAddress("fe80::1") is False


def test_is_safe_ip_multicast():
    """组播地址拒绝"""
    assert _isSafeIPAddress("224.0.0.1") is False
    assert _isSafeIPAddress("ff02::1") is False


def test_is_safe_ip_unspecified():
    """未指定地址拒绝"""
    assert _isSafeIPAddress("0.0.0.0") is False
    assert _isSafeIPAddress("::") is False


def test_is_safe_ip_invalid():
    """无效 IP 字符串拒绝"""
    assert _isSafeIPAddress("not-an-ip") is False
    assert _isSafeIPAddress("999.999.999.999") is False
    assert _isSafeIPAddress("") is False


# ============================================================================
# _validateURL() 测试
# ============================================================================

def test_validate_url_valid():
    """有效 URL 通过"""
    ok, err = _validateURL("https://example.com/path", blockedHosts=[])
    assert ok is True
    assert err == ""


def test_validate_url_http():
    """HTTP 协议通过"""
    ok, err = _validateURL("http://example.com", blockedHosts=[])
    assert ok is True


def test_validate_url_invalid_scheme():
    """不支持的协议拒绝"""
    ok, err = _validateURL("ftp://example.com", blockedHosts=[])
    assert ok is False
    assert "不支持的协议" in err


def test_validate_url_no_scheme():
    """缺少协议拒绝"""
    ok, err = _validateURL("example.com", blockedHosts=[])
    assert ok is False


def test_validate_url_no_hostname():
    """缺少 hostname 拒绝"""
    ok, err = _validateURL("https://", blockedHosts=[])
    assert ok is False
    assert "hostname" in err.lower()


def test_validate_url_with_userinfo():
    """包含 userinfo 拒绝"""
    ok, err = _validateURL("https://user:pass@example.com", blockedHosts=[])
    assert ok is False
    assert "userinfo" in err


def test_validate_url_blocked_host():
    """黑名单 host 拒绝"""
    ok, err = _validateURL("https://evil.com/path", blockedHosts=["evil.com"])
    assert ok is False
    assert "blocked host" in err


def test_validate_url_blocked_subdomain():
    """黑名单子域名拒绝"""
    ok, err = _validateURL("https://sub.evil.com/path", blockedHosts=["evil.com"])
    assert ok is False
    assert "blocked host" in err


def test_validate_url_ip_literal_private():
    """私有 IP literal 拒绝"""
    ok, err = _validateURL("http://192.168.1.1/", blockedHosts=[])
    assert ok is False
    assert "不是可路由公网地址" in err


def test_validate_url_ip_literal_public():
    """公网 IP literal 通过"""
    ok, err = _validateURL("http://8.8.8.8/", blockedHosts=[])
    assert ok is True


def test_validate_url_localhost():
    """localhost 拒绝"""
    ok, err = _validateURL("http://127.0.0.1/", blockedHosts=[])
    assert ok is False


def test_validate_url_default_blocked_hosts():
    """不传 blockedHosts 时使用工具配置里的黑名单"""
    assert "localhost" in WEB_FETCH_BLOCKED_HOSTS

    ok, err = _validateURL("http://localhost/")
    assert ok is False
    assert "blocked host" in err

    ok, err = _validateURL("http://metadata.google.internal/computeMetadata/v1/")
    assert ok is False


# ============================================================================
# _isTextContentType() 测试
# ============================================================================

def test_is_text_content_type_html():
    """HTML 类型识别"""
    assert _isTextContentType("text/html", "http://example.com") is True
    assert _isTextContentType("text/html; charset=utf-8", "http://example.com") is True


def test_is_text_content_type_plain():
    """纯文本类型识别"""
    assert _isTextContentType("text/plain", "http://example.com") is True


def test_is_text_content_type_json():
    """JSON 类型识别"""
    assert _isTextContentType("application/json", "http://example.com") is True


def test_is_text_content_type_xml():
    """XML 类型识别"""
    assert _isTextContentType("application/xml", "http://example.com") is True
    assert _isTextContentType("application/xhtml+xml", "http://example.com") is True


def test_is_text_content_type_markdown():
    """Markdown 类型识别"""
    assert _isTextContentType("text/markdown", "http://example.com") is True


def test_is_text_content_type_octet_stream_with_extension():
    """octet-stream 但 URL 有文本扩展名"""
    assert _isTextContentType("application/octet-stream", "http://example.com/file.md") is True
    assert _isTextContentType("application/octet-stream", "http://example.com/file.txt") is True
    assert _isTextContentType("application/octet-stream", "http://example.com/file.json") is True


def test_is_text_content_type_octet_stream_no_extension():
    """octet-stream 且无文本扩展名"""
    assert _isTextContentType("application/octet-stream", "http://example.com/file.bin") is False


def test_is_text_content_type_binary():
    """二进制类型拒绝"""
    assert _isTextContentType("image/png", "http://example.com") is False
    assert _isTextContentType("video/mp4", "http://example.com") is False
    assert _isTextContentType("application/pdf", "http://example.com") is False


# ============================================================================
# _isBinaryContent() 测试
# ============================================================================

def test_is_binary_content_with_null():
    """包含 NUL 字节视为二进制"""
    assert _isBinaryContent(b"Hello\x00World") is True


def test_is_binary_content_high_control_chars():
    """控制字符比例过高视为二进制"""
    data = bytes([1, 2, 3, 4, 5] * 100)  # 全是控制字符
    assert _isBinaryContent(data) is True


def test_is_binary_content_text():
    """纯文本不视为二进制"""
    assert _isBinaryContent(b"Hello World") is False
    assert _isBinaryContent("你好世界".encode("utf-8")) is False


def test_is_binary_content_with_newlines():
    """包含换行符的文本不视为二进制"""
    data = b"Line 1\nLine 2\nLine 3"
    assert _isBinaryContent(data) is False


def test_is_binary_content_empty():
    """空数据不视为二进制"""
    assert _isBinaryContent(b"") is False


# ============================================================================
# _normalizeText() 测试
# ============================================================================

def test_normalize_text_basic():
    """基本文本规范化"""
    result = _normalizeText("  Hello  \n  World  ")
    # 两行非空内容之间没有空行
    assert result == "Hello\nWorld"


def test_normalize_text_multiple_empty_lines():
    """合并过多空行为最多两行"""
    text = "Line 1\n\n\n\n\nLine 2"
    result = _normalizeText(text)
    # 最多保留两个空行（即三个换行符）
    assert result == "Line 1\n\n\nLine 2"


def test_normalize_text_trailing_whitespace():
    """去除行尾空白"""
    text = "Line 1   \nLine 2\t\n"
    result = _normalizeText(text)
    # 两行非空内容之间没有空行
    assert result == "Line 1\nLine 2"


def test_normalize_text_empty():
    """空文本返回空字符串"""
    assert _normalizeText("") == ""
    assert _normalizeText("   \n\n   ") == ""


# ============================================================================
# _extractHTML() 测试
# ============================================================================

def test_extract_html_basic():
    """基本 HTML 提取"""
    html = "<html><head><title>Test Page</title></head><body><p>Hello World</p></body></html>"
    title, body = _extractHTML(html)
    assert title == "Test Page"
    assert "Hello World" in body


def test_extract_html_remove_script():
    """移除 script 标签"""
    html = "<html><body><p>Content</p><script>alert('xss')</script></body></html>"
    title, body = _extractHTML(html)
    assert "alert" not in body
    assert "Content" in body


def test_extract_html_remove_style():
    """移除 style 标签"""
    html = "<html><body><p>Content</p><style>body { color: red; }</style></body></html>"
    title, body = _extractHTML(html)
    assert "color" not in body
    assert "Content" in body


def test_extract_html_markdown_body():
    """优先提取 markdown-body 类"""
    html = """
    <html><body>
        <div>Sidebar</div>
        <article class="markdown-body">Main Content</article>
    </body></html>
    """
    title, body = _extractHTML(html)
    assert "Main Content" in body
    assert "Sidebar" not in body


def test_extract_html_article():
    """提取 article 标签"""
    html = """
    <html><body>
        <div>Header</div>
        <article>Article Content</article>
        <div>Footer</div>
    </body></html>
    """
    title, body = _extractHTML(html)
    assert "Article Content" in body


def test_extract_html_main():
    """提取 main 标签"""
    html = """
    <html><body>
        <nav>Navigation</nav>
        <main>Main Content</main>
        <footer>Footer</footer>
    </body></html>
    """
    title, body = _extractHTML(html)
    assert "Main Content" in body


def test_extract_html_no_title():
    """无 title 标签"""
    html = "<html><body><p>Content</p></body></html>"
    title, body = _extractHTML(html)
    assert title == ""
    assert "Content" in body


def test_extract_html_fallback_to_body():
    """无特殊容器时回退到 body"""
    html = "<html><body><p>Paragraph 1</p><p>Paragraph 2</p></body></html>"
    title, body = _extractHTML(html)
    assert "Paragraph 1" in body
    assert "Paragraph 2" in body


def test_extract_html_invalid():
    """无效 HTML 回退到纯文本"""
    html = "Not really HTML <unclosed tag"
    title, body = _extractHTML(html)
    # 应该不抛异常，返回某种文本
    assert isinstance(title, str)
    assert isinstance(body, str)


# ============================================================================
# readURL() 工具入口测试
# ============================================================================

def _okResult(text="正文", title="标题", truncatedBytes=False):
    result = _makeResult("https://example.com/a")
    result.update({
        "ok": True,
        "finalUrl": "https://example.com/b",
        "status": 200,
        "contentType": "text/html",
        "title": title,
        "text": text,
        "truncatedBytes": truncatedBytes,
    })
    return result


async def test_read_url_success():
    """成功时交回地址、标题和正文，并去掉参数两端空白"""
    fetch = AsyncMock(return_value=_okResult())
    with patch("utils.afc.tools.web.fetcher.fetchURL", fetch):
        output = await readURL("  https://example.com/a  ")

    fetch.assert_awaited_once_with("https://example.com/a")
    assert output == "地址：https://example.com/b\n标题：标题\n\n正文"


@pytest.mark.parametrize("url", ["", "   ", None, 123])
async def test_read_url_empty_raises(url):
    """空地址或非字符串直接报告失败，不发起抓取"""
    fetch = AsyncMock()
    with patch("utils.afc.tools.web.fetcher.fetchURL", fetch):
        with pytest.raises(ToolError):
            await readURL(url)

    fetch.assert_not_awaited()


async def test_read_url_fetch_failure_raises():
    """抓取失败时抛 ToolError，原因取自结果的 error 字段"""
    failed = _makeResult("https://example.com/a")
    failed["error"] = "HTTP 404"

    with patch("utils.afc.tools.web.fetcher.fetchURL", AsyncMock(return_value=failed)):
        with pytest.raises(ToolError, match="HTTP 404"):
            await readURL("https://example.com/a")


def test_format_result_truncates_long_text():
    """正文超过上限时截断并标注原文总长"""
    output = _formatResult(_okResult(text="x" * (WEB_FETCH_MAX_CHARS + 50), title=""))

    note = _TRUNCATED_NOTE_TEMPLATE.format(total=WEB_FETCH_MAX_CHARS + 50, kept=WEB_FETCH_MAX_CHARS)
    assert note in output
    assert "标题：" not in output
    assert output.endswith("x" * WEB_FETCH_MAX_CHARS)
    assert "x" * (WEB_FETCH_MAX_CHARS + 1) not in output


def test_fetch_max_chars_stays_below_receive_limit():
    """正文上限要给地址、标题和标注留余量，整条结果才不会被 AFC 执行器再截一次"""
    assert AFC_TOOL_RESULT_MAX_CHARS - WEB_FETCH_MAX_CHARS >= 2000


def test_format_result_hands_over_long_text_intact():
    """长正文原样交出：容量由操作循环负责（只把开头交给模型、余下保存为材料），工具不截"""
    text = "y" * 100000

    output = _formatResult(_okResult(text=text, title=""))

    assert "只保留了开头部分" not in output
    assert output.endswith(text)


def test_format_result_marks_byte_truncation():
    """抓取阶段被字节上限截断时同样标注"""
    output = _formatResult(_okResult(truncatedBytes=True))
    assert "只保留了开头部分" in output


def test_format_result_falls_back_to_requested_url():
    """没有最终地址时用请求地址"""
    result = _okResult()
    result["finalUrl"] = None
    assert _formatResult(result).startswith("地址：https://example.com/a\n")



# ============================================================================
# 搜索 — 链接解包（_unwrapDdgHref）
# ============================================================================

def test_unwrap_decodes_uddg():
    """uddg 包装链接解出真实地址；parse_qs 已解码一次，参数原样保留"""
    href = "//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Fa%3Fb%3D1%2B2&rut=xyz"

    assert _unwrapDdgHref(href) == "https://example.com/a?b=1+2"


def test_unwrap_keeps_direct_link():
    """广告位等直接给的真实链接（协议相对或绝对）原样交回"""
    assert _unwrapDdgHref("//example.com/page") == "https://example.com/page"
    assert _unwrapDdgHref("https://example.com/page") == "https://example.com/page"


def test_unwrap_rejects_bad_input():
    assert _unwrapDdgHref("") == ""
    assert _unwrapDdgHref("javascript:alert(1)") == ""
    assert _unwrapDdgHref("//duckduckgo.com/l/?rut=xyz") == ""



# ============================================================================
# 搜索 — 结果页解析（_parseResults）
# ============================================================================

_RESULT_BLOCK = """
<div class="result results_links results_links_deep web-result ">
  <h2 class="result__title">
    <a rel="nofollow" class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fdocs.aiohttp.org%2Fen%2Fstable%2Findex.html&amp;rut=abc">{title}</a>
  </h2>
  <div class="result__extras">
    <div class="result__snippet">{snippet}</div>
  </div>
</div>
"""


def _resultPage(*blocks) -> str:
    return f'<html><body><div id="links">{"".join(blocks)}</div></body></html>'


def test_parse_results_extracts_entries():
    html = _resultPage(
        _RESULT_BLOCK.format(title="标题 一", snippet="摘要 一"),
        _RESULT_BLOCK.format(title="标题 二", snippet=""),
    )

    results = _parseResults(html)

    assert len(results) == 2
    assert results[0] == {
        "title": "标题 一",
        "url": "https://docs.aiohttp.org/en/stable/index.html",
        "snippet": "摘要 一",
    }
    assert results[1]["title"] == "标题 二"
    assert results[1]["snippet"] == ""


def test_parse_results_skips_block_without_link():
    html = _resultPage('<div class="result"><div>没有链接的结果块</div></div>')

    assert _parseResults(html) == []


def test_parse_results_truncates_snippet():
    html = _resultPage(_RESULT_BLOCK.format(title="t", snippet="长" * (WEB_SEARCH_SNIPPET_MAX_CHARS + 10)))

    results = _parseResults(html)

    assert len(results) == 1
    assert len(results[0]["snippet"]) == WEB_SEARCH_SNIPPET_MAX_CHARS


def test_parse_results_handles_empty_or_broken_html():
    assert _parseResults("") == []
    assert _parseResults("not html at all") == []



# ============================================================================
# 搜索 — searchWebPages
# ============================================================================

def _patchSearch(status: int = 200, entries: list | None = None, sideEffect=None):
    """包住请求层与日志：默认返回 200 + 给定结果，或按 sideEffect 抛错。"""
    request = AsyncMock(side_effect=sideEffect) if sideEffect else AsyncMock(
        return_value=(status, entries or []),
    )
    return (
        patch("utils.afc.tools.web.searcher._requestSearch", request),
        patch("utils.afc.tools.web.searcher.logSystemEvent", AsyncMock()),
    )


async def test_search_filters_blocked_hosts_and_caps_results():
    """黑名单 / 私有地址的结果剔除；条数截到上限"""
    entries = [
        {"title": "正常", "url": "https://example.com/a", "snippet": "s"},
        {"title": "黑名单", "url": "http://localhost/x", "snippet": "s"},
        {"title": "私有地址", "url": "http://169.254.169.254/latest", "snippet": "s"},
    ] + [
        {"title": f"结果 {i}", "url": f"https://example.org/{i}", "snippet": "s"}
        for i in range(WEB_SEARCH_MAX_RESULTS + 2)
    ]

    requestMock, logMock = _patchSearch(entries=entries)
    with requestMock, logMock:
        result = await searchWebPages("词")

    urls = [entry["url"] for entry in result["results"]]
    assert result["ok"] is True
    assert "http://localhost/x" not in urls
    assert "http://169.254.169.254/latest" not in urls
    assert len(result["results"]) == WEB_SEARCH_MAX_RESULTS


async def test_search_challenge_status_reports_antibot():
    """HTTP 202 是反爬验证页，与真正的空结果区分开"""
    requestMock, logMock = _patchSearch(status=202)
    with requestMock, logMock:
        result = await searchWebPages("词")

    assert result["ok"] is False
    assert "反爬" in result["error"]


async def test_search_http_error_reported():
    requestMock, logMock = _patchSearch(status=403)
    with requestMock, logMock:
        result = await searchWebPages("词")

    assert result["ok"] is False
    assert result["error"] == "HTTP 403"


async def test_search_empty_results_reported():
    requestMock, logMock = _patchSearch(entries=[])
    with requestMock, logMock:
        result = await searchWebPages("词")

    assert result["ok"] is False
    assert "没有搜到" in result["error"]


async def test_search_retries_then_reports_network_error():
    """网络错误重试用尽后把原因写进 error，不抛异常"""
    requestMock, logMock = _patchSearch(sideEffect=RequestsError("boom"))
    sleepMock = AsyncMock()
    with requestMock, logMock, patch("utils.afc.tools.web.searcher.asyncio.sleep", sleepMock):
        result = await searchWebPages("词")

    assert result["ok"] is False
    assert "搜索请求失败" in result["error"]
    assert "boom" in result["error"]


async def test_search_unsupported_engine_reported():
    """引擎配置不认识时不发请求，直接报告配置错误"""
    requestMock, logMock = _patchSearch()
    with (
        requestMock as request,
        logMock,
        patch("utils.afc.tools.web.searcher.WEB_SEARCH_ENGINE", "bogus"),
    ):
        result = await searchWebPages("词")

    assert result["ok"] is False
    assert "不支持" in result["error"]
    request.assert_not_awaited()



# ============================================================================
# 搜索 — searchWeb（工具入口）
# ============================================================================

async def test_search_web_formats_results():
    okResult = {
        "ok": True, "query": "词", "error": "",
        "results": [{"title": "标题", "url": "https://example.com/a", "snippet": "摘要"}],
    }
    search = AsyncMock(return_value=okResult)
    with patch("utils.afc.tools.web.searcher.searchWebPages", search):
        output = await searchWeb("  词  ")

    search.assert_awaited_once_with("词", proxy=None)
    assert "搜索：词" in output
    assert "1. 标题" in output
    assert "https://example.com/a" in output
    assert "摘要" in output


async def test_search_web_passes_configured_proxy():
    """代理从根 config 读进来传给搜索层"""
    okResult = {
        "ok": True, "query": "词", "error": "",
        "results": [{"title": "t", "url": "https://example.com/a", "snippet": "s"}],
    }
    search = AsyncMock(return_value=okResult)
    with (
        patch("utils.afc.tools.web.searcher.searchWebPages", search),
        patch("utils.afc.tools.web.WEB_SEARCH_PROXY", "http://127.0.0.1:7897"),
    ):
        await searchWeb("词")

    assert search.await_args.kwargs["proxy"] == "http://127.0.0.1:7897"


@pytest.mark.parametrize("query", ["", "   ", None, 123])
async def test_search_web_empty_raises(query):
    search = AsyncMock()
    with patch("utils.afc.tools.web.searcher.searchWebPages", search):
        with pytest.raises(ToolError):
            await searchWeb(query)

    search.assert_not_awaited()


async def test_search_web_overlong_query_raises():
    search = AsyncMock()
    with patch("utils.afc.tools.web.searcher.searchWebPages", search):
        with pytest.raises(ToolError, match="query 过长"):
            await searchWeb("词" * (WEB_SEARCH_QUERY_MAX_CHARS + 1))

    search.assert_not_awaited()


async def test_search_web_failure_raises():
    failed = {"ok": False, "query": "词", "results": [], "error": "HTTP 403"}
    with patch("utils.afc.tools.web.searcher.searchWebPages", AsyncMock(return_value=failed)):
        with pytest.raises(ToolError, match="搜索失败：HTTP 403"):
            await searchWeb("词")
