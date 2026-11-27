# web 工具

让 LLM 搜索网页、读取公开网页或文本文件的文字内容。

## 功能

### searchWeb - 搜索网页

```python
await searchWeb("python aiohttp 教程")
# 搜索：python aiohttp 教程
#
# 1. Welcome to AIOHTTP — aiohttp 3.14.5 documentation
#    http://docs.aiohttp.org/en/stable/index.html
#    Client session is the recommended interface …
# 2. …
```

**参数**：
- `query` (str): 搜索词，去空后最多 400 字符

**返回**：搜索词与逐条结果，每条含标题、完整链接和摘要（每条最多 200 字符，最多 8 条）。链接可直接交给 `readURL` 读取。通不过地址校验的结果（黑名单域名等）在返回前剔除。

**失败**：抛 `ToolError`（搜索词为空 / 过长、搜索引擎限流或反爬验证页、网络错误等）。

### readURL - 读取网页

```python
await readURL("https://example.com/article")
# 地址：https://example.com/article
# 标题：Example Article
#
# 正文文字……
```

**参数**：
- `url` (str): 要读取的完整地址，必须以 `http://` 或 `https://` 开头

**返回**：实际读取的地址（跟随 redirect 之后）、标题和正文文字。正文超过长度上限或响应体超过字节上限时只保留开头部分，并在正文前标注。

**失败**：抛 `ToolError`，消息里是原因（地址被拒绝、HTTP 错误状态、非文本内容、网络错误等）。

## 调用时机

工具说明对模型全量提供，由模型根据对话内容自行决定是否调用。

## 默认停用

本工具会让 bot 所在的服务器向模型给出的地址发起请求（搜索固定发往 DuckDuckGo），所以在 `data/afcToolsBuiltin.json` 里声明了 `"defaultEnabled": false`，需要 ops 显式启用后才会出现在工具说明里。

## 安全限制

- 只接受 `http` / `https`，不接受带 userinfo 的地址。
- 拒绝黑名单 hostname（`config.py` 的 `WEB_FETCH_BLOCKED_HOSTS`）及其子域；搜索结果里通不过校验的链接在返回前剔除。
- 拒绝私有、回环、链路本地、组播、保留地址；DNS 解析结果在连接时再校验一次。
- redirect 手动跟随，每一跳都重新校验，跳数有上限。
- 只读取文本类内容，响应体按字节上限截断，疑似二进制的响应直接拒绝。
- 不携带 cookie，不使用环境变量里的代理设置（搜索代理单独配置，见下）。
- 搜索端点固定为 DuckDuckGo，模型不能指定搜索服务器或搜索别的地址。

## 依赖说明

DuckDuckGo 按 TLS 指纹反爬：Python 默认指纹的请求（aiohttp 等）会被直接丢弃，连响应都不给。所以搜索请求（`searcher.py`）用 `curl_cffi` 模拟浏览器指纹发起，不走 `fetcher.py` 的 aiohttp Session；读取（`readURL`）的目标是任意地址、无此问题，仍走 aiohttp。

## 配置

抓取与输出配置在 `config.py`，没有敏感项，也不读环境变量：

| 常量 | 含义 |
| --- | --- |
| `WEB_FETCH_TIMEOUT_SECONDS` | 单次 HTTP 请求超时（搜索沿用） |
| `WEB_FETCH_MAX_RETRIES` / `WEB_FETCH_RETRY_BACKOFF_SECONDS` | 网络错误时的重试次数与退避（搜索沿用） |
| `WEB_FETCH_REDIRECT_LIMIT` | 最多跟随的 redirect 跳数 |
| `WEB_FETCH_MAX_BYTES` | 响应体读取上限 |
| `WEB_FETCH_MAX_CHARS` | 正文长度上限（与 AFC 接收上限对齐；超长正文由 LLM 操作循环保存为材料、按范围读取，不在这里截到几千字） |
| `WEB_FETCH_BLOCKED_HOSTS` | 拒绝访问的 hostname（搜索结果同样剔除） |
| `WEB_SEARCH_ENGINE` | 搜索引擎选择，当前只有 `duckduckgo` |
| `WEB_SEARCH_MAX_RESULTS` | 一次搜索返回的结果条数上限 |
| `WEB_SEARCH_SNIPPET_MAX_CHARS` | 单条结果摘要的长度上限 |
| `WEB_SEARCH_QUERY_MAX_CHARS` | 搜索词的长度上限 |

搜索出海代理是部署变量，经根 `config.py` 的 `WEB_SEARCH_PROXY`（`.env` 读取）配置，不配则直连。

## 文件结构

```
web/
├── __init__.py   # 工具入口 searchWeb / readURL
├── config.py     # 工具配置
├── fetcher.py    # 读取：抓取、地址安全校验、正文提取（aiohttp）
├── searcher.py   # 搜索：DuckDuckGo 抓取与结果解析（curl_cffi）
└── README.md
```
