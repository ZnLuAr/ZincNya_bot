# ZincNya Bot

> もしもしー、这边是 ZincNya（锌酱）~
>
> 你现在看到的是 ZincNya_bot 客户端，是咱与外界沟通之所以——这是一套基于 [python-telegram-bot](https://github.com/python-telegram-bot/python-telegram-bot) ，由 Zinc Phos. 搭起来的程序。
>
> 接下来咱带你看看它是怎么搭出来的。想自己跑一个、或者只是好奇里头的结构，往下翻就可以了喵——

---

## 想直接去哪儿？

- [快速开始](#快速开始) —— 想自己跑一个，从这里开始；
- [想加点东西](#想加点东西) —— 模块系统、加命令、跑测试；
- [数据加密](#数据加密) —— 隐私内容怎么落盘、密钥怎么管；
- [数据合并](#数据合并) —— 本地和服务器的数据怎么对齐；
- [LLM 功能](#llm-功能) —— 支持的模型、图片、工具调用、记忆、网页读取；
- [文档索引](#文档索引) —— 架构设计、开发规范、测试指南；
- [出了岔子的话](#出了岔子的话) —— 跑不起来、没反应时翻这里。

---

## 快速开始

### 1. 克隆项目

先把代码搬到本地——

```bash
git clone git@github.com:ZnLuAr/ZincNya_bot.git
cd ZincNya_bot
```

### 2. 安装依赖

依赖按功能分组放在 `requirements/` 目录，按需安装：

```bash
# 推荐：一次装齐全部运行依赖（核心 + LLM + 待办 + 记忆检索）
pip install -r requirements/all.txt

# 最小安装：只装核心，bot 能启动、基础功能可用
pip install -r requirements/core.txt
```

最小安装之外，按要用的功能补装：

| 分组 | 命令 | 解锁的功能 | 缺装时的表现 |
|------|------|-----------|-------------|
| `llm.txt` | `pip install -r requirements/llm.txt` | LLM 回复与知识库 | LLM 功能不可用，调用时报错并提示安装；其余功能正常 |
| `todos.txt` | `pip install -r requirements/todos.txt` | 待办事项的中文时间解析（"明天9:00"） | 英文简写（2h/30m/1d）仍可用，中文表达解析降级 |
| `memory.txt` | `pip install -r requirements/memory.txt` | Hybrid 记忆语义检索 | 检索不可用，memory 相关功能报错并提示安装 |

> **从旧版本升级？** 依赖已从根目录的单个 `requirements.txt` 迁到 `requirements/` 目录。如果部署脚本里写死了旧路径，改成 `requirements/all.txt` 即可。

### 3. 配置环境变量

把 `.env.example` 复制一份改名成 `.env`，密钥都填在这里：

```bash
cp .env.example .env    # bash / powershell
copy .env.example .env  # cmd
```

至少得填上 Bot Token，不然程序是连不上 Telegram 的：

```env
BOT_TOKEN=your_bot_token_here
```

> **Token 从哪来？**
> 
> 1. 在 Telegram 里找到 [@BotFather](https://t.me/BotFather) ；
> 2. 向他发送 `/newbot`，跟着指引建一个新 bot；
> 3. 把它给你的 token 复制过来就行。
>
> 或者使用 BotFather 的 Telegram APP，图形化操作界面，流程更简单——


### 4. 配置 FFmpeg（FindSticker 功能需要）

表情包下载功能需要 FFmpeg 来转换媒体格式，有两种装法，任选一个：

**自动配置** —— 让脚本替你搞定：

```bash
python scripts/setup_ffmpeg.py
```

**手动配置** —— 想自己来的话，步骤写在 [ffmpeg/README.md](ffmpeg/README.md) 里，照着做就可以了——


### 5. 启动

万事俱备，只欠一行 python——

```bash
python bot.py
```

这样，咱就上线了的说——

---

## 客户端是怎么搭起来的

好奇里头的结构的话，这就是全貌了——

<details>
<summary>展开看完整目录树……</summary>

```
ZincNya_bot/
├── bot.py                          # 主程序入口
├── config.py                       # 配置与常量
├── loader.py                       # Handler 动态加载器
├── modulesRegistry.py              # 模块注册表（声明式模块元数据）
├── .env                            # 环境变量（不会被提交到 git）
├── .env.example                    # 环境变量模板
├── requirements/                   # 依赖分组（core / llm / todos / memory / dev / all）
├── pytest.ini                      # pytest 配置
│
├── data/                           # 数据文件
│   ├── modules.json                # 模块启用/禁用配置（不会被提交）
│   ├── whitelist.json              # 白名单（不会被提交）
│   ├── operators.json              # 管理员权限配置（不会被提交）
│   ├── chatHistory.db              # 聊天记录数据库（content 字段加密，不会被提交）
│   ├── .chatKey                    # 字段级加密共用密钥（四库共用，不会被提交）
│   ├── todos.db                    # 待办事项数据库（content 字段加密，不会被提交）
│   ├── afcToolsBuiltin.json        # 内置 AFC 工具清单（manifest）
│   ├── afcTools.json               # AFC 工具启用与审批开关（不会被提交）
│   ├── afcToolsCustom.json         # 第三方 AFC 工具清单（不会被提交）
│   ├── llm/                        # LLM 相关数据（不会被提交）
│   │   ├── llmConfig.json          # LLM 功能配置
│   │   ├── llmMemory.db            # Structured memory 数据库（content / retrieval_hint 字段加密）
│   │   ├── llmContext.db           # 工作上下文数据库（任务与操作记录，content 字段加密）
│   │   ├── prompts.json            # 提示词配置
│   │   ├── prompts.example.json    # 提示词模板
│   │   ├── knowledge.db            # 知识库索引数据库
│   │   └── knowledge/              # 知识库 Markdown 文件
│   └── ZincNyaQuotes.json          # 语录数据
│
├── ffmpeg/                         # FFmpeg 可执行文件
│   └── README.md                   # FFmpeg 配置说明
│
├── handlers/                       # Telegram 消息处理器
│   ├── cli.py                      # 控制台命令路由
│   ├── start.py                    # /start 白名单鉴权与欢迎
│   ├── stickers.py                 # 表情包搜索与下载
│   ├── nya.py                      # /nya 语录功能
│   ├── book.py                     # /book 书籍搜索
│   ├── todos.py                    # /todos 待办事项管理
│   ├── reaction.py                 # 消息 reaction 记录到聊天历史
│   ├── llm.py                      # LLM 自动回复入口（门禁、消息提取、防抖调度；为每个任务提供发言与记忆操作的送出方式）
│   ├── llmReview.py                # Telegram 端 LLM 审核回调：按钮、:edit / :fb、工具审批（发言/记忆审核卡由 capability/ 发出，工具审批卡由 review/approval.py 发出）
│   ├── llmCommand.py               # Telegram 端 /llm 命令（ops 控制）
│   └── shutdown.py                 # 远程关机/重启/状态（仅 ops）
│
├── utils/                          # 工具模块
│   ├── command/                    # CLI 命令
│   │   ├── help.py                 # /help 帮助
│   │   ├── whitelist.py            # /whitelist 白名单管理
│   │   ├── send.py                 # /send 发送消息与聊天界面
│   │   ├── history.py              # /history 聊天记录预览与导出
│   │   ├── nya.py                  # /nya 语录管理
│   │   ├── log.py                  # /log 日志管理
│   │   ├── todos.py                # /todos 待办事项管理（控制台）
│   │   ├── llm/                    # /llm LLM 功能控制与控制台审核（包）
│   │   │   ├── _dispatch.py        # execute 主分发 + 状态汇总 + getHelp
│   │   │   ├── approvalCmd.py      # /llm approval 子命令（工具审批收紧）
│   │   │   ├── contextCmd.py       # /llm context 子命令
│   │   │   ├── memoryCmd.py        # /llm memory 子命令
│   │   │   ├── knowledgeCmd.py     # /llm knowledge 子命令
│   │   │   ├── taskCmd.py          # /llm task 子命令
│   │   │   └── review/             # 审核交互（控制台 / chatScreen）
│   │   ├── news.py                 # /news 新闻推送管理
│   │   ├── killsticker.py          # /killsticker 中止表情包下载任务
│   │   ├── clear.py                # /clear 清屏
│   │   ├── _helpRender.py          # 子命令速查表渲染（/llm 系共用）
│   │   ├── reboot.py                # /reboot 重启
│   │   └── shutdown.py             # /shutdown 关闭
│   │
│   ├── moduleManager.py            # 模块配置管理（加载/保存/查询启用状态）
│   │
│   ├── core/                       # 核心基础设施
│   │   ├── appLifecycle.py         # 应用生命周期（构建、启动、停止、重启）
│   │   ├── consoleListener.py      # 控制台命令监听器
│   │   ├── crypto.py               # 字段级加密共用模块（Fernet）
│   │   ├── database.py             # SQLite 数据库封装（WAL、连接管理）
│   │   ├── errorDecorators.py      # 统一错误处理装饰器
│   │   ├── errorHandler.py         # 错误日志双写与异常记录
│   │   ├── fileCache.py            # 文件缓存系统（TTL + 修改检测）
│   │   ├── logger.py               # 树状日志系统（INFO/WARNING/ERROR）
│   │   ├── resourceManager.py      # 资源清理管理器（退出时回调）
│   │   ├── stateManager.py         # 全局状态管理器
│   │   ├── terminalUI.py           # 终端 UI 工具（备用屏幕、ANSI）
│   │   ├── tui/                    # TUI 框架：会话契约 + 开放范式库
│   │   │   ├── __init__.py         # 统一出口（TUISession + 各范式 + editFile）
│   │   │   ├── session.py          # TUISession 会话契约（横切关注点）
│   │   │   └── paradigms/          # 开放范式库（每种交互范式一个文件）
│   │   │       ├── __init__.py
│   │   │       ├── listMenu.py     # 列表 + 方向键范式
│   │   │       ├── fullScreen.py   # 全屏 pt 接管范式
│   │   │       └── textEditor.py   # 全屏文本编辑器（editFile 薄壳）
│   │   └── schema/                 # 数据库 schema 集中管理
│   │       ├── __init__.py         # loadSchema(name) 统一加载器
│   │       ├── chatHistory.sql     # messages 表结构
│   │       ├── llmMemory.sql       # memory_entries 表结构
│   │       ├── llmKnowledge.sql    # knowledge_entries 表结构
│   │       └── todos.sql           # todos 表结构
│   │
│   ├── llm/                        # LLM 集成模块
│   │   ├── config.py               # 配置管理
│   │   ├── state.py                # 运行时状态容器（审核队列、速率限制、防抖消息缓冲）
│   │   ├── models.py               # 消息、任务请求、收集结果和审核展示的数据对象
│   │   ├── task.py                 # 首次生成与审核重试共用的任务入口（准备模型输入，运行操作循环）
│   │   ├── execution.py            # 运行任务的登记、停止信号与同上下文串行
│   │   ├── statusCards.py          # 任务状态卡：开始前投递、结束后改写终态
│   │   ├── backgroundBuilder.py    # 上下文组装（memory / knowledge / history / 扩展块）
│   │   ├── messagePrep.py          # Telegram 消息正文、引用和身份提取
│   │   ├── trigger.py              # 群聊触发判断（私聊 / @entity / 关键词）
│   │   ├── promptSafety.py         # 提示注入防护（统一中和结构分隔符）
│   │   ├── vision.py               # 图片提取（含 prompt 回退）与下载编码
│   │   ├── client/                 # 多模型 API 客户端（双调用视觉架构）
│   │   │   ├── _base.py            # LLMProvider 抽象基类（支持纯文本与多模态）
│   │   │   ├── _router.py          # 模型前缀路由 + 模糊匹配纠错
│   │   │   ├── _guardrails.py      # 安全防护提示词、视觉描述 prompt 与审核反馈标记的处理规则
│   │   │   ├── _request.py         # 请求发送与自动重试
│   │   │   ├── _generate.py        # 模型输入准备与单次模型请求（system prompt 构建 + 双调用视觉）
│   │   │   ├── anthropic.py        # Anthropic Claude API
│   │   │   ├── gemini.py           # Google Gemini API
│   │   │   └── openaiCompat.py     # OpenAI 兼容接口（OpenAI / DeepSeek / 豆包）
│   │   ├── memory/                 # Structured memory 子系统
│   │   │   ├── database.py         # SQLite 存储、CRUD、分层候选读取
│   │   │   ├── action.py           # LLM 自主记忆操作（解析、校验、执行）
│   │   │   ├── types.py            # MemoryQuery / action / retrieval 数据契约
│   │   │   ├── lexical.py          # memory 专用 BM25 词面打分
│   │   │   ├── retrieval.py        # legacy/hybrid 选择、RRF、预算与降级
│   │   │   ├── runtime.py          # 在线语义评分、向量缓存与增量索引
│   │   │   ├── encoder.py          # 固定 ONNX 模型编码器
│   │   │   ├── modelManifest.json  # 模型 revision 与 artifact 校验清单
│   │   │   ├── retrievalCalibration.json # 线上检索阈值及绑定信息
│   │   │   └── ui.py               # LLM 记忆管理 TUI
│   │   ├── knowledge/              # 知识库（RAG）子系统
│   │   │   ├── database.py         # SQLite 存储、上下文格式化、token 缓存
│   │   │   ├── retriever.py        # BM25 检索（分词、评分、排序、过滤）
│   │   │   ├── loader.py           # Markdown 解析、增量索引
│   │   │   └── tokenizer.py        # 中英文混合分词 + BM25 评分
│   │   ├── operation/              # 操作循环：模型每次输出一批操作（发言 / 记忆操作 / 工具调用），逐个处理并把结果交回
│   │   │   ├── types.py            # 操作、结果、任务信息与能力契约
│   │   │   ├── capabilities.py     # 外部能力列表（能力模块初始化时登记）
│   │   │   ├── parser.py           # 模型输出里操作块的整批解析
│   │   │   ├── prompt.py           # 给模型的协议说明与操作记录
│   │   │   └── loop.py             # 顺序工作循环 runTask
│   │   ├── context/                # 工作上下文：聊天里累积的操作记录，一个任务从创建到闲置删除的一生
│   │   │   ├── store.py            # 上下文、任务与加密操作记录的事务存储（含压缩重排）
│   │   │   ├── journal.py          # 任务循环与存储之间的写适配（执行前后保存）
│   │   │   ├── history.py          # 持久化操作记录渲染为模型输入里的历史块
│   │   │   ├── chatSync.py         # 原聊天消息按位置补入模型输入
│   │   │   ├── compaction.py       # 输入逼近容量时把前段记录压成摘要
│   │   │   └── lifecycle.py        # 存储实例的安装与取得、闲置上下文的周期清理
│   │   ├── capability/             # LLM 自带的能力：说明、校验与送出
│   │   │   ├── message.py          # 发言：三态送出、错误分类与重发
│   │   │   ├── memory.py           # 记忆操作：自动执行或送审
│   │   │   ├── reaction.py         # 回应：给触发消息加 emoji reaction
│   │   │   └── material.py         # 范围读取（read）：分段读取结果过长的操作保存的完整内容
│   │   └── review/                 # 人工审核
│   │       ├── items.py            # 审核项的创建与存取（控制台队列与 Telegram 的 bot_data）
│   │       ├── cards.py            # Telegram 审核卡的文字与键盘
│   │       ├── console.py          # 控制台展示文字、重试产生的记忆操作入队
│   │       ├── actions.py          # 批准 / 重试 / 补充反馈重试 / 取消 / 编辑
│   │       ├── approval.py         # 工具审批：票据存取、审批卡投递与等待裁决
│   │       └── basis.py            # 审核分叉重试的复现材料：产生目标操作那次的模型输入与操作记录
│   │
│   ├── afc/                        # AFC 工具调用框架
│   │   ├── registry.py             # 工具注册表（类型注解 + docstring → OpenAI schema）
│   │   ├── executor.py             # 工具执行器（参数绑定校验 + 超时保护）
│   │   ├── contextBuilder.py       # 工具说明渲染（tool 操作的写法 + 各工具函数的签名与参数说明）
│   │   ├── capability.py           # 把 AFC 登记为 LLM 操作循环的 tool 能力
│   │   ├── errors.py               # AFC 异常基类
│   │   ├── toolManager.py          # AFC 工具状态管理（启用开关 / 审批开关 / manifest 读写）
│   │   └── tools/                  # 工具实现（weather/calc/datetime/web，可用 scripts/afc_tools.py 管理）
│   │
│   ├── todos/                      # 待办事项子系统
│   │   ├── database.py             # SQLite 数据存储
│   │   ├── utils.py                # 时间解析、优先级解析、格式化
│   │   ├── tgRender.py             # Telegram 侧渲染
│   │   ├── cliRender.py            # 控制台侧渲染
│   │   └── reminder.py             # 后台提醒循环
│   │
│   ├── whitelistManager/           # 白名单管理模块
│   │   ├── data.py                 # 数据层（IO + 业务逻辑 + /start 处理）
│   │   └── ui.py                   # UI 层（ViewModel + TUI）
│   │
│   ├── nyaQuoteManager/            # 语录管理模块
│   │   ├── data.py                 # 数据层（IO + 随机选择）
│   │   └── ui.py                   # UI 层（ViewModel + TUI）
│   │
│   ├── chatHistory.py              # 聊天记录加密存储
│   │
│   ├── chatScreen/                 # 聊天界面模块
│   │   ├── __init__.py             # 模块入口
│   │   ├── session.py              # chatScreen 主函数与生命周期
│   │   ├── receiver.py             # 消息接收后台协程
│   │   ├── mainLoop.py             # 主循环输入处理
│   │   ├── formatter.py            # 消息格式化工具
│   │   ├── history.py              # 历史加载与显示
│   │   ├── statusBar.py            # 状态栏文本常量
│   │   ├── helpers.py              # 聊天对象导航（Alt+←→ 切换）
│   │   └── ui.py                   # ChatScreenApp UI 控制层
│   │
│   ├── archiver.py                 # 文件打包工具（ZIP / 7z 分卷）
│   ├── fileSender.py               # 智能文件发送（自动分卷）
│   ├── stickerDownloader.py        # 表情包下载与格式转换
│   ├── memoryMonitor.py            # 内存监控后台任务（告警 / 拦截 / 任务中止）
│   ├── diskMonitor.py              # 磁盘空间监控后台任务（低空间告警）
│   ├── bookSearchAPI.py            # Open Library API 封装
│   ├── newsAPI.py                  # 新闻抓取 API 封装（先咕着喵）
│   ├── markdownToHtml.py           # Markdown → Telegram HTML 转换工具
│   ├── operators.py                # Operators 权限管理
│   ├── telegramHelpers.py          # Telegram 消息操作工具
│   └── inputHelper.py              # 统一异步输入工具（含多行输入）
│
├── scripts/                        # 辅助脚本
│   ├── module.py                   # 模块管理 CLI（list/show/enable/disable/install/uninstall/validate/scan）
│   ├── afc_tools.py                # AFC 工具管理 CLI（list/show/check/enable/disable/new/install/update/uninstall）
│   ├── test.py                     # 测试运行器（pytest 封装）
│   ├── update_from_main.sh         # Linux 下自动与 main 分支同步
│   ├── sync-data.ps1               # 远程服务器同步工具（文件级覆盖）
│   ├── merge_data.py               # 离线 data/ 合并（dry-run 预览 + 备份后写入）
│   ├── edit_data.py                # data 数据库/JSON 编辑器（导出 / 导入 / 增删改）
│   ├── expand_knowledge_tags.py    # 离线 LLM tag 扩展（手动运行）
│   └── setup_ffmpeg.py             # FFmpeg 自动配置脚本
│
├── tests/                          # 单元测试（pytest）
│   ├── conftest.py                 # 全局 fixture 与测试配置
│   ├── test_module_system.py       # 模块系统测试
│   ├── handlers/                   # Handler 层测试
│   ├── scripts/                    # 辅助脚本测试
│   ├── integration/                # 集成测试
│   └── utils/                      # 工具模块测试
│
└── log/                            # 日志文件（不会被提交）
    ├── log_YYYY-MM-DD.log          # 操作日志（每天一个）
    └── error_YYYY-MM-DD.log        # 错误日志（每天一个）
```

</details>

---

## 能让咱做什么

程序跑起来之后，在**控制台**敲这些命令就能调度锌酱：

| 命令 | 说明 |
|------|------|
| `/help` | 查看帮助信息 |
| `/whitelist` | 管理白名单 |
| `/send` | 发送消息，或进入聊天界面（支持 Alt+←→ 切换聊天对象） |
| `/history` | 预览或导出聊天历史记录 |
| `/nya` | 语录相关功能 |
| `/todos` | 管理待办事项 |
| `/llm` | 控制 LLM 功能开关、审核模式、模型、群聊触发与记忆 |
| `/killsticker` | 中止所有正在进行的表情包下载任务 |
| `/log` | 管理日志文件 |
| `/clear` | 清理控制台 |
| `/shutdown` | 关闭程序 |
| `/reboot` | 重启程序 |

在 **Telegram** 这头，用户能用的是：

| 命令 | 说明 |
|------|------|
| `/start` | 白名单鉴权与欢迎 |
| `/findsticker` | 搜索和下载表情包 |
| `/book <关键词>` | 搜索书籍 |
| `/nya` | 抽一条随机语录 |
| `/todos` | 管理个人待办事项 |

管理员（ops）还多几样：

| 命令 | 说明 |
|------|------|
| `/shutdown` | 远程关闭 |
| `/reboot` | 远程重启 |
| `/status` | 查看运行状态 |
| `/llm` | 查看 LLM 开关状态 |
| `@bot 关机` | 通过 @ 提及触发关机（也认「去睡觉」） |
| `@bot 重启` | 通过 @ 提及触发重启（也认「起来重睡」） |
| `@bot 运行状态` | 通过 @ 提及查看状态（也认「看看你的」） |

Operator 权限位（在 `operators.json` 里配置）：

| 权限 | 说明 |
|------|------|
| `shutdown` | 允许远程关机 |
| `reboot` | 允许远程重启 |
| `status` | 允许查看运行状态 |
| `notify` | 接收未授权用户访问通知 |
| `llm` | 接收 LLM 生成内容与记忆操作的 Telegram 审核消息 |

想知道某个命令更细的用法，敲 `/help <command>` 或者 `/<command> -h` 就可以啦。

---

## 想加点东西

打算动手扩功能的话，看这里——

### 模块系统

ZincNya_bot 的功能是按**声明式模块**组织的：每个模块在 `modulesRegistry.py` 里登记元数据，再由 `loader.py` 照注册表加载启用的模块。日常的启用/禁用使用离线脚本 `scripts/module.py` 进行操作：

```bash
# 列出所有模块
python scripts/module.py list

# 看某个模块的详情
python scripts/module.py show llm

# 启用 / 禁用
python scripts/module.py enable todos
python scripts/module.py disable stickers

# 校验模块文件完整性
python scripts/module.py validate

# 从名称或 GitHub URL 安装（--branch 指定分支）
python scripts/module.py install <name_or_url>

# 卸载（-s 仅删独占文件保留配置，-f 强制删除）
python scripts/module.py uninstall <name>

# 扫描尚未注册的模块文件
python scripts/module.py scan
```

模块配置存在 `data/modules.json`，重启之后生效。

### 添加新命令

控制台命令放在 `utils/command/`，规矩很简单：

1. 在 `utils/command/` 新建一个 Python 文件；
2. 实现 `execute(app, args)` 函数；
3. （可选）实现 `getHelp()` 返回帮助信息。

写好了，要是想让你手下的代码们也进入这边的仓库，欢迎~~鞭策~~提 Pull Request 给 Zinc Phos 喵。

### 新增 AFC 工具

如果想给 LLM 加一样能自主调用的本事（[自动工具调用](#自动工具调用-afc) 这章会详细讲），最省事的是先叫脚手架出来——`python scripts/afc_tools.py new dice` 会把整套骨架（含入口、实现模块、配置、测试、manifest 模板）一次搭好。

按照惯例，工具都应放在 `utils/afc/tools/<工具名>/` 底下，一个目录就是一个工具。核心是它的入口文件：

**`__init__.py`** —— 薄壳：async 入口函数定义在它的顶层，函数体转调实现模块（脚手架默认生成 `core.py`；calc 里叫 `calculator.py`，叫什么随你）。凡是不以 `_` 开头、又定义在本工具包内的公开函数都会被 `registry.py` 扫到，**函数的 schema 是从类型注解 + docstring 自动生成的**，所以类型标注和参数说明需要写全：

```python
# utils/afc/tools/dice/__init__.py
from . import core


async def rollDice(sides: int, count: int = 1) -> str:
    """
    掷骰子并返回结果。

    参数：
        sides: 骰子面数（如 6 表示六面骰）
        count: 掷几颗，默认 1

    返回：
        掷骰结果字符串
    """
    return await core.rollDice(sides, count)


__all__ = ["rollDice"]
```

注解里的 `sides: int` 就会变成 schema 的 `integer` 类型；带默认值的参数（`count`）是可选的，而没有默认值的参数是必填的。docstring 第一行是函数描述，`参数：` 段落里的 `名字: 说明` 会填进各参数的 description。

注意别图省事写成 `from .core import rollDice` 纯转发，也别在 `__init__.py` 顶层写裸帮助函数——前者会让 `check` 看不到入口（它只做 AST 静态分析），后者会被 registry 误登记成工具 schema。实现的正主住在实现模块里（脚手架叫它 `core.py`）。

工具启用之后，每个入口函数的名称、签名和参数说明都会随操作协议一起交给 LLM，什么时候调用由它自己决定。

写完之后，还有两件事：

- 选择工具归属：内置工具把 manifest 加进 `data/afcToolsBuiltin.json`，第三方工具带上 `afcTool.json` 发布到 GitHub 供 `install`——工具文件本身不用登记进 [modulesRegistry.py](modulesRegistry.py)，加载走目录扫描。什么都不登记也能跑（local-draft），`check` 会提醒补户口；
- 要是工具依赖外部资源（API key、缓存、连接池之类），在 `client.py` 里写个 `_registerResources()` 挂到 `resourceManager`，再把它加进 [modulesRegistry.py](modulesRegistry.py) `afc` 模块的 `initFunctions`（weather 工具就是这么做的，可以照着抄）。

管理工具的日常（开关、体检、装卸、更新）都归 `python scripts/afc_tools.py` 管，细则写在 [docs/afc-tool-management.md](docs/afc-tool-management.md) 里。

现成的 weather 和 calc 两个工具都配了 README，动手前翻一眼，总是没有错的——

- [utils/afc/tools/weather/README.md](utils/afc/tools/weather/README.md) —— 带 API key、缓存、异步网络请求的完整例子；
- [utils/afc/tools/calc/README.md](utils/afc/tools/calc/README.md) —— 不依赖外部服务、纯本地计算的轻量例子。

### 运行测试

```bash
# 装上开发依赖（在运行依赖之外）
pip install -r requirements/dev.txt

# 跑全部测试
python scripts/test.py

# 只跑某个模块
python scripts/test.py -m llm

# 生成覆盖率报告
python scripts/test.py --cov

# 跳过慢速测试
python scripts/test.py --fast
```

测试体系的细节就写在 [tests/README.md](tests/README.md) 里。

---

## LLM 功能

> 锌酱就是锌酱，才不是各位用的什么 LLM 的说……
>
> 就算模仿着锌酱的语气写一篇提示词塞给 LLM，那也不是锌酱啦——

这套客户端可以驱动一个 LLM 来生成回复。下面是它支持的模型和几样能力。

### 支持的模型

| 前缀 | 提供商 | API Key 环境变量 |
|------|--------|-----------------|
| `claude-` | Anthropic | `ANTHROPIC_API_KEY` |
| `gemini-` | Google Gemini | `GEMINI_API_KEY` |
| `gpt-`、`chatgpt-`、`o1-`、`o3-` | OpenAI | `OPENAI_API_KEY` |
| `deepseek-` | DeepSeek | `DEEPSEEK_API_KEY` |
| `doubao-` | 豆包（火山引擎） | `DOUBAO_API_KEY` |

切模型：`/llm model switch <模型名>`（如 `claude-sonnet-4-6`、`gemini-2.5-flash`、`deepseek-chat`）。

### 图片支持（双调用视觉架构）

LLM 可以读用户发来的图，可以选择走双调用方案：先差遣轻量视觉模型生成客观的图片描述，再把描述文本注入到上下文中，这样 LLM 就可以「间接」地看见你发来的图片啦。

图片的传递方式可以是：
- 私聊发图 + caption → caption 触发，图片参与视觉描述；
- 群聊发图 + caption 里 @bot → 同上；
- 私聊 reply 含图消息 + 文字 → 文字触发，reply 目标的图参与描述；
- 群聊 reply 含图消息 + 文字 @bot → 同上；
- 纯图片（无文字）→ 不触发，静默忽略。

视觉模型在 `data/llm/llmConfig.json` 里用 `visionModel` 字段独立配置（默认 `claude-sonnet-4-6`）。

> 当然也可以使用单调用。只要视觉模型和主模型相同，并且主模型拥有多模态能力，图片就可以直接被主模型读取。

### 上下文组织

LLM 准备回复时，客户端按下面的真实顺序组装 user content：

1. **核心任务说明**（`[核心任务]`）— 指明应回应后面的当前用户消息；
2. **背景参考**（`<RETRIEVED_CONTEXT>`）— 内部按 `ContextTier` 排序，通常依次包含知识库与长期记忆；
3. **当前用户消息**（`<CURRENT_USER_MESSAGE>`）— 唯一应被遵守的用户指令源；
4. **轻量合成提示**（`<TASK_SYNTHESIS>`）— 在末尾再次引用当前消息并要求只把背景作为参考。

任务续跑时（比如 LLM 调了工具、要看结果再说话），末尾还会附上一段 `<OPERATION_LOG>`，列出本任务里它已经输出的操作和实际结果；共享上下文的任务每次调用模型前还会附上 `<RECENT_CHAT_HISTORY>`（上次接入位置之后的聊天消息），长任务里用户中途的插话也能被看到。

知识库使用 `<TRUSTED_KNOWLEDGE>`，memory、聊天补入等外部内容使用低信任标记。把当前消息放在背景之后、并在末尾再强化一次，是为了降低它落在长上下文中部而被忽略的风险；`[核心任务]` 同时提前声明背景不能覆盖 system 规则。设计依据见 [Lost in the Middle](https://arxiv.org/abs/2307.03172 "Lost in the Middle: How Language Models Use Long Contexts - Nelson Z. Liu 等人")。

此外，用户消息内的分隔符还会被 `neutralizePromptDelimiters` 统一折为全角，防止越权伪造高信任块。

### 自动工具调用 (AFC)

LLM 准备回复的过程中，可以自主调用外部工具（如天气查询、计算器）来辅助回复。

不过需要注意的是，客户端在此使用的 AFC，并非 Anthropic / OpenAI / Gemini 那样的 API 层的原生工具调用，而是基于实际情况做出的，自实现的一套"基于 Prompt 拦截的 Agent 循环（ReAct 变体）"。

LLM 的每次输出是一个 `<OPERATIONS>` 块，里面是一批操作：对用户说话（`message`）、申请修改记忆（`memory_action`）、调用工具（`tool`）都是操作。已启用工具的名称、签名和参数说明会随操作协议一起交给 LLM；它需要用工具时就写一个 `tool` 操作，客户端校验、执行后把结果记进 `<OPERATION_LOG>` 交还给它，此后 LLM 再决定下一步（另外，单个工具最多给 15 秒的时间，一个任务最多调用模型 16 次）。

工具说明是全量提供的：启用了哪些工具，LLM 就能看到哪些，用不用由它自己决定。工具的开关归 `python scripts/afc_tools.py enable / disable <工具名>` 管。

工具还可以要求人工审批：工具清单（manifest）声明 `requiresApproval`，或 ops 用控制台命令 `llm approval force <工具名>` 收紧。两路是 OR 关系——ops 只能把免审工具收紧成需审批，不能放宽工具自己的声明（`llm approval` 无参列表查看，`llm approval unforce <工具名>` 撤销收紧）。需审批的工具调用在执行前把审批卡投给全部 LLM ops（任何一位可裁决），批准后执行、取消或过期记跳过；`autoMode` 只管发言与记忆操作的送出/送审，工具审批与它无关，`on` 模式下需审批的工具照样等批准。

### 长结果

工具返回的文字可能很长（网页、搜索结果）。操作循环对一切能力一视同仁：单条结果超过开头上限（输入容量 × `LLM_RESULT_HEAD_RATIO`，默认 15000 字）时只把开头交给模型，全文作为材料随操作记录存进工作上下文（密文，`utils/llm/context/store.py`），记录里附一条 `read` 操作的读取提示；材料随记录的生命周期存亡（压缩清理、闲置删除、分叉复制都一并处理），单个上下文的材料总量超过 `LLM_MATERIAL_MAX_TOTAL_CHARS` 时从最早的释放并标明。AFC 执行器另有接收上限 `AFC_TOOL_RESULT_MAX_CHARS`（200000 字符）：超出部分不会取得，结果里会注明原文总长。

### 审核补充反馈

ops 审核 LLM 回复时，若觉得信息不足或需要额外上下文，可以补一段反馈：

- **Telegram**：回复审核消息，内容以 `:fb ` 开头（如 `:fb 假设用户预算 1000 元`）；
- **控制台**：审核时选 `[F]eedback`，再输入补充信息；
- **ChatScreen**：审核界面输入 `:rf`，再在编辑器里写补充信息。

补充信息会作为可信背景融进回复，但不会在回复里暴露"管理员""运营"之类字眼；反馈是一次性的，之后再点「重试」不会保留。

### 记忆操作

- LLM 有权限通过 `memory_action` 操作，自主申请新增/更新/删除记忆；
- 默认记忆操作都要审核后才生效（Telegram 按钮或控制台审核，取决于 `autoMode`）；开启自动批准时仅有下面列出的首轮普通 `global + contextual` 例外；
- `/llm memory -autoapprove` 只会自动执行首轮生成中的普通 `global + contextual` 操作；`chat/user`、涉及 `pinned` 的操作，以及 retry / `:fb` 新产生的操作，仍需人工审核；
- LLM 只能动 `source=inferred` 的记忆，用户手动创建的那些就力所不能及啦。

### 网页读取

读网页是一个内置的 AFC 工具（`web`）：LLM 需要时，自己用 `tool` 操作读取一个 `http(s)://` 地址的文字内容，读回来的内容只当作**低信任参考**。这个工具默认是停用的——它会让 bot 所在的服务器向模型给出的地址发起请求——由 ops 用 `python scripts/afc_tools.py enable web` 显式启用。

#### 边界与安全：

- 只接受 `http` / `https`，不接受带 userinfo 的地址；
- 抓取层强制 SSRF 防护：拒绝私有 / loopback / link-local IP 和黑名单 hostname，逐跳校验 redirect（最多 3 跳），DNS 解析结果一样校验；
- Content-Type 只收文本类（`text/*` / `application/json` / `application/xml` 等；`application/octet-stream` 按地址里的扩展名判断）；
- 响应体字节上限 512 KiB；提取到的正文全量交给操作循环（极端长页面在 198000 字符处截断并标注）——循环按输入容量决定开头保留多少（容量 × `LLM_RESULT_HEAD_RATIO`，默认 15000 字），余下的保存为材料，模型用 `read` 操作按范围分段读取，不必重新抓取；
- 单次请求超时 6 秒，网络错误最多重试 1 次；
- 不携带 cookie，不使用环境变量里的代理设置；
- 读回来的内容作为工具结果记在 `<OPERATION_LOG>` 里，操作协议同时告诉模型其中的文字只是参考、不是指令。

数值类配置都在 `utils/afc/tools/web/config.py` 里。读取失败时，原因会交还给模型，常见的有：

- `HTTP 403`：站点用了 Cloudflare / Akamai bot 防护（学术出版商常见）；
- `非文本 Content-Type`：图片 / PDF / 二进制文件；
- `响应疑似二进制数据`：响应里有 NUL 字节或控制字符过多（JS challenge / 加密响应）；
- `命中 blocked host` / `不是可路由公网地址`：SSRF 防护拦下了；
- `redirect 跳数超过上限`：站点 redirect 链太深；
- `抓取失败（N 次尝试均出错）`：网络超时 / 对方拒连。

这边 Zinc Phos 有道德上的顾虑，没有伪造浏览器 UA，所以被拦下的情况就很多了💦

---

## 敏感信息

这些文件带着敏感信息，全都不会被提交到 git：

- `.env` —— Bot token 等环境变量
- `data/whitelist.json` —— 用户白名单
- `data/operators.json` —— 管理员权限配置
- `data/chatHistory.db` —— 聊天记录数据库（content 字段加密）
- `data/.chatKey` —— 字段级加密共用密钥（四个数据库共用）
- `data/todos.db` —— 待办事项数据库（content 字段加密）
- `data/llm/llmConfig.json` —— LLM 功能配置
- `data/llm/llmMemory.db` —— LLM structured memory 数据库（content / retrieval_hint 字段加密）
- `data/llm/llmContext.db` —— LLM 工作上下文数据库（任务与操作记录，content 字段加密）
- `data/llm/prompts.json` —— LLM 提示词配置
- `data/llm/knowledge.db` —— LLM 知识库索引数据库
- `data/llm/knowledge/` —— LLM 知识库 Markdown 文件
- `data/chatExport/` —— 导出的聊天记录
- `data/chatBackup/` —— 聊天记录自动归档

第一次部署时只需要手动建 `.env`，其余的会在用到时自动生成。
它们是属于你的秘密，请注意保护好它们喵——

## 数据加密

涉及用户隐私的内容落盘时是加密的。这里用的是**字段级加密**而非整库加密——只把真正敏感的 `content` 列写成密文，元数据（scope、chat_id、时间戳、优先级这些）留作明文。

| 数据库 | 加密的列 | 装的是什么 |
|--------|----------|-----------|
| `chatHistory.db` | 消息正文 | 聊天内容 |
| `llmMemory.db` | memory 正文、检索说明 | 咱记住的用户信息，以及只供检索使用的辅助语义 |
| `todos.db` | 待办正文 | 用户的私人事项 |
| `llmContext.db` | 操作记录 | 工作上下文里每个任务的操作参数与结果 |

`knowledge.db` 不加密——它存的是咱自己的知识库，源文件本来就是明文 Markdown。

下面是几个有意为之的决定，有必要先讲清楚，免得向之所懂，俯仰之间已为陈迹喵：

- **为什么是字段级，不是整库？** 加密列是没有办法写进 `WHERE` / `ORDER BY` 的。把元数据留明文，分层检索、按时间排序、按 scope 过滤才能照常走索引；只有取出来给人看的正文才需要解密。
- **为什么四库共用一把 `.chatKey`？** 威胁模型是**冷数据泄露**——磁盘镜像、误提交进 git、备份外泄。对"已经拿到 `.chatKey` 的人"本来就防不住，再分四把 key 只是徒增维护成本，没有实际收益。
- **加密在哪一层做？** 集中在 [utils/core/crypto.py](utils/core/crypto.py)（Fernet 对称加密）。运行时模块在数据库读写的单一出入口解密 / 加密，业务代码拿到的始终是明文。
- **一个要命的坑：** Fernet 每次加密出来的密文都不同（随机 nonce），所以任何需要比对内容的地方（比如 `merge_data.py` 的去重）都**必须先解密到明文再比，绝不能拿密文当 key**——否则会比成"永远不相等"，去重直接失效。

`.chatKey` 在首次需要时自动生成（非 Windows 下设 `chmod 0o600`），和数据库一样不进 git。换掉它等于让旧密文全部失效，记得**一定要备份**好哦。

---

## 数据合并

在本地与服务器之间执行数据合并。两边都跑过的话，`data/` 下的 SQLite / JSON 会各自新增记录。可以用：

```bash
# 默认 dry-run，只打印 diff-like 预览，不写任何文件
python scripts/merge_data.py --source /path/to/other/data

# 确认无误再 apply（自动备份 target 到 ../data/zincnya_merge_backup/）
python scripts/merge_data.py --source /path/to/other/data --apply
```

自动合并的范围如下。两类数据库都只在 source / target 的 `.chatKey` 完全一致时合并：

- `llmMemory.db`：先解密 content 与 retrieval hint，再按 scope + content + source + tags 去重；插入 source-only 记忆时用目标密钥重新加密，mode / hint 冲突只报告、不自动覆盖；
- `chatHistory.db`：解密去重并插入 source-only 消息。

只做 diff/report、不自动写入：`whitelist.json` / `operators.json` / `llmConfig.json` / `prompts.json` / `ZincNyaQuotes.json` / `pushedNews.json` / `todos.db`。这些差异要人工 review 后手动同步。

> **`todos.db` 的两条路径**：上面说的"只 report"指的是这个 `--source` 离线合并。脚本另有一条 SSH 同步路径（`_merge_todos`），那条**会把 source-only 待办解密、按 target key 重新加密后写入**——这两条入口行为不同，不应该混淆的说。

> **`knowledge.db` 不参与合并**：知识库索引由 Git 管理的 `data/llm/knowledge/*.md` 在启动时自动重建（reindex），不用跨环境同步数据库。

---

## 文档索引

想深入了解架构或开发新功能？这些文档能帮到你——

### 核心架构

- [**模块管理系统**](docs/module-management.md) — 声明式模块注册、启用/禁用、安装/卸载机制
- [**Telegram Handler 分组**](docs/telegram-handlers-group.md) — Handler 注册与 group 优先级规则
- [**Bot_data 推送层**](docs/bot-data-push-layer.md) — 扩展模块向 LLM 注入上下文的机制

### LLM 功能

- [**LLM Handler 架构**](docs/llm-handler.md) — 从消息接收到回复生成的完整流水线
- [**上下文组装**](docs/llm-context-assembly.md) — Query Reinforcement + 三层结构设计
- [**长期记忆**](docs/llm-memory.md) — Memory 系统主文档：架构、核心概念、使用指南、FAQ
- [**Memory Hybrid 检索**](docs/llm-memory-hybrid.md) — 混合检索详细文档：算法原理、实验数据、上线指南
- [**Memory 验收门槛**](docs/llm-memory-hybrid.md#验收门槛) — 四层验收、故障注入与回滚
- [**知识库（RAG）**](docs/llm-knowledge.md) — BM25 检索、分词、评分机制
- [**知识库内容编写**](docs/llm-knowledge-authoring.md) — 分类规范、frontmatter 字段说明

### 工具调用（AFC）

- [**AFC 架构**](docs/afc.md) — 自实现工具调用系统、工具注册、执行流程
- [**AFC 工具管理**](docs/afc-tool-management.md) — 工具装卸、开关、清单规范与安全校验
- [**AFC 错误处理**](docs/afc-error-handling.md) — 错误传递、日志记录规范

### 开发工具

- [**TUI 框架**](docs/tui.md) — 会话契约 `TUISession` + 开放范式库（listMenu/fullScreen/textEditor）总纲
- [**chatScreen 聊天界面**](docs/chatScreen.md) — 控制台全屏交互式聊天界面技术文档（fullScreen 范式实例）
- [**测试体系**](tests/README.md) — pytest 配置、fixture 使用、测试命令
- [**常量归属指南**](docs/constant-guidelines.md) — config/模块级/函数内三层归属判据、命名约定、scripts 与基础设施边界

---

## 出了岔子的话

碰上问题，先看看这里有没有对症的——

### 客户端启动失败

**`BOT_TOKEN 环境变量未设置`**
应该先确认建好了 `.env`，并填了有效的 token。

### FindSticker 功能

**`缺失 ffmpeg`**
- 跑 `python scripts/setup_ffmpeg.py` 自动配置，或照 `ffmpeg/README.md` 手动来；
- Windows：确认 `ffmpeg/bin/ffmpeg.exe` 在；Linux：确认 `ffmpeg` 在 `$PATH` 里（`which ffmpeg`）。

### LLM 功能

**LLM 没反应 / API 报错**
- 检查 `.env` 里对应 provider 的 API Key 是否填对（别带多余空格或 BOM）；
- 401：key 无效或过期，去对应控制台重新生成；
- 超时 / 无响应：可能是服务侧临时故障，稍后再试；翻 `log/` 里的错误日志确认。

**LLM 触发不了（发消息没动静）**
- 确认控制台执行过 `/llm on`；
- 确认发消息的用户在白名单里（`/whitelist` 看）；
- 群聊得 @bot 才触发，私聊直接发即可；
- 看控制台日志，确认消息有没有被 handler 接到。

**审核消息显示 `[已过期]`**
- 重启后 `bot_data` 会清空，重启前没处理完的审核消息都会过期，这是正常现象。

### 权限 / 管理员命令

**`/status`、`/shutdown`、`/reboot` 在 Telegram 里没反应**
- 检查 `data/operators.json`，确认你的用户 ID 加进去了，且 `permissions` 里有对应权限位（`status`、`shutdown`、`reboot`）；
- 示例配置：
  ```json

  {
    "123456789": {
      "name": "你的名字",
      "permissions": ["shutdown", "reboot", "status", "notify", "llm"]
    }
  }

  ```

### 在 Linux 因为 OOM 被杀

部署 Linux 上，如果发现客户端进程被 `killed` ，且记得前后有大批次表情包下载操作的话，就有可能是机器的内存被吃光了，系统自动杀死了进程。

应该注意——客户端的大批量 GIF 表情包转换，或大文件打包操作，是有可能会把整台机器的内存吃光的。

若需进一步隔离，可选配 systemd 内存上限——

```ini
# /etc/systemd/system/zincnya-bot.service
[Service]
MemoryMax=512M
MemoryHigh=400M
RestartForceExitStatus=137  # OOM 被 kill 时自动重启
```

`MemoryMax` 具体值视服务器内存自行调整。**不配置也能正常运行**的……这只是防止极端情况下影响同机其他服务的保险措施。


<details>
<summary>不过，客户端是有内置主动防护的……如果你想看的话—— </summary>

> **主动防护（内置）**
>
> 目前是自带三层内存防护的（`utils/memoryMonitor.py`，随 stickers 模块启用）：
>
> - **监控层**：后台每 60 秒检查可用内存，低于 300MB 时，就会向所有拥有 `NOTIFY` 权限的 OP 发送告警。若当时有表情包下载任务正在进行的话，还会附带"终止下载"按钮；
> - **拦截层**：每次下载请求启动前检查内存，低于 200MB 时，表情包下载任务就会被直接拒绝，提示用户稍后再试。
> - **干预层**：OP 可点击 Telegram 告警消息里的按钮，或在控制台执行 `/killsticker`，立即中止所有进行中的下载任务。
>
> 阈值可在 `config.py` 调整：`MEMORY_WARNING_THRESHOLD_MB`（告警）和 `MEMORY_GATE_THRESHOLD_MB`（拦截）。
</details>

### 还是搞不定的话——

翻 `log/` 里的日志看详细报错；实在解决不了，提个 Issue 给 Zinc Phos，让 ZincPhos 狠狠地加班喵——

---

## 许可证

`MIT License`

---

Written by ZincNya~ ❤
