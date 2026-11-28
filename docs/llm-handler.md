# LLM Handler 架构文档

> 最后更新：2026-11-28
>
> Written by ZincNya~ ❤

---

## 概述

`handlers/llm.py` 是 LLM 消息处理的入口和流程协调者：它负责门禁、消息入队、后台生成和结果分发。消息提取、批次状态、生成和审核分别由 `utils/llm/` 中的模块负责。本文按数据流说明这些边界，便于定位行为和维护入口。

本文说明：

- 一条消息从进入 handler 到最终回复/被审核/被丢弃，经过了哪些阶段；
- 每个 helper 函数为什么存在，以及它解决了什么问题；
- 防抖、触发、审核、图片这些相对独立的机制是如何相互作用的；
- 哪些行为是刻意保持的边界，不能"顺手统一"。

## 目录

- [设计决策](#设计决策)
  - [函数与模块边界](#函数与模块边界)
  - [为什么 `_runLLMPipeline` 要做成后台任务](#为什么-_runllmpipeline-要做成后台任务)
  - [为什么三种 auto mode 不合并](#为什么三种-auto-mode-不合并)
- [文件结构](#文件结构)
- [处理流水线总览](#处理流水线总览)
- [数据载体与检索查询](#数据载体与检索查询)
- [变量生命周期（谁在哪一步、叫什么名字）](#变量生命周期谁在哪一步叫什么名字)
- [同步阶段：`handleLLMMessage`](#同步阶段handlellmmessage)
- [后台阶段：`_runLLMPipeline`](#后台阶段_runllmpipeline)
- [工作上下文与执行记录](#工作上下文与执行记录)
- [触发判断](#触发判断)
- [防抖聚合](#防抖聚合)
- [图片处理](#图片处理)
- [回复分发（`autoMode`）](#回复分发automode)
- [上下文组织](#上下文组织)
- [记忆操作分发（`memoryAutoApprove`）](#记忆操作分发memoryautoapprove)
- [安全边界](#安全边界)
- [Handler 注册](#handler-注册)
- [命令接口（概览）](#命令接口概览)
- [已知局限](#已知局限)
- [维护原则](#维护原则)

---

## 设计决策

以下记录会影响调用顺序和安全边界的设计约束。实现细节以代码为准。

### 函数与模块边界

入口保留门禁和阶段顺序；有明确独立职责、可复用行为或独立测试价值的逻辑放在 helper 或领域模块。流程较长时可以保留为顺序清晰的单函数，避免为拆分而拆分。

### 为什么 `_runLLMPipeline` 要做成后台任务

短时间内连续发送的消息会按 `(chatID, userID)` 聚合。同步 handler 完成校验、提取、下载图片、历史写入和入队；后台任务在防抖窗口结束后生成并分发。

后台任务不受同步 handler 的 `@handleTelegramErrors` 保护，因此需要在任务内部记录异常，并重新抛出 `CancelledError`。

### 为什么三种 auto mode 不合并

`autoMode` 有三种分发路径：

- `on`：直接发送，适合信任环境（私聊调试）；
- `off`：Telegram 审核，ops 在对话里批准/驳回；
- `console`：控制台/chatScreen 审核，适合 bot 管理员离线审查。

三者对应直接发送、Telegram 审核和控制台审核，行为与运维入口不同。

---

## 文件结构

```
handlers/
├── llm.py              # 本文档主体：LLM 消息处理入口
├── llmReview.py        # Telegram 审核按钮 callback、:edit / :fb、工具审批（发言/记忆审核卡由 capability/ 发出，工具审批卡由 review/approval.py 发出）
└── llmCommand.py       # /llm ops 命令

utils/
├── markdownToHtml.py   # Markdown → Telegram HTML 转换工具
├── telegramHelpers.py  # Telegram 消息操作公共工具（含 sendLLMReply）
├── chatHistory.py      # 聊天历史持久化
└── operators.py        # ops 权限管理

utils/llm/
├── __init__.py         # 统一导出
├── config.py           # 配置：开关、模式、模型、触发、记忆
├── state.py            # 运行时状态：速率限制、防抖缓冲与 one-shot context
├── backgroundBuilder.py # 上下文组装（背景侧：memory + knowledge + history）
├── messagePrep.py      # Telegram 消息正文、引用与来源提取
├── models.py           # 消息、任务请求和收集结果的数据对象
├── task.py             # 任务入口：runRequest 运行任务（可带 ForkStart 分叉），collectOutput 只收集不送出（评估脚本用）
├── statusCards.py      # 任务状态卡：开始前投递、运行中改写余额行、结束后改写终态
├── trigger.py          # 群聊触发判断（私聊 / @entity / 关键词）
├── promptSafety.py     # 提示注入防护（分隔符中和）
├── vision.py           # 图片引用提取与下载
├── client/
│   ├── _generate.py    # prepareModelInput / requestModelOutput：准备模型输入、发起单次模型请求
│   ├── _guardrails.py  # SYSTEM_GUARDRAILS 安全规则
│   └── _request.py     # 重试策略
├── context/
│   ├── store.py        # 上下文、任务与加密操作记录的事务存储（含 compactContext 压缩重排）
│   ├── basis.py        # 任务登记：模型输入与操作记录，供审核分叉重试复现当时条件
│   ├── journal.py      # 存储初始化、执行前后的保存适配、历史块与聊天补入块渲染
│   └── runtime.py      # 运行任务登记（停止入口）与同上下文执行权串行
├── operation/
│   ├── types.py        # 操作、结果、任务信息与能力契约
│   ├── capabilities.py # 外部能力列表（能力模块初始化时登记）
│   ├── parser.py       # 模型输出里操作块的整批解析
│   ├── prompt.py       # 给模型的协议说明与操作记录
│   └── loop.py         # 顺序工作循环 runTask
├── capability/
│   ├── message.py      # 发言能力：说明、校验、三态送出、错误分类与重发
│   ├── memory.py       # 记忆操作能力：说明、校验、自动执行或送审
│   ├── reaction.py     # 回应能力：给触发消息加 emoji reaction，不经审核
│   └── material.py     # 范围读取能力（read）：分段读取结果过长的操作保存的完整内容，只读存储，不经审核
├── review/
│   ├── items.py        # 审核项的创建与存取（控制台队列与 Telegram 的 bot_data）
│   ├── cards.py        # Telegram 审核卡的文字与键盘
│   ├── console.py      # 控制台展示文字、重试产生的记忆操作入队
│   ├── actions.py      # 批准 / 重试 / 补充反馈重试 / 取消 / 编辑
│   └── approval.py     # 工具审批：票据存取、审批卡投递与等待裁决
├── memory/
│   ├── types.py        # MemoryTurn / MemoryQuery 等跨入口数据契约
│   ├── action.py       # 记忆操作解析、校验、执行
│   ├── database.py     # memory_entries 存储、候选读取与 CRUD
│   ├── lexical.py      # memory 专用词面评分
│   ├── encoder.py      # 可选本地 embedding 编码器
│   ├── retrieval.py    # 完整候选、准入、融合与字符预算
│   ├── runtime.py      # 单编码器、增量索引与有界缓存
│   └── ui.py           # Memory TUI 管理界面（控制台编辑器，非 TG 卡片）
└── knowledge/
    ├── database.py     # knowledge_entries 存储
    ├── loader.py       # Markdown 文件加载与解析
    ├── retriever.py    # BM25 检索逻辑
    └── tokenizer.py    # 中英文分词
```

---

## 处理流水线总览

来信历史由核心收信入口 `messageCollector` 在 group -1 按白名单范围记录，独立于 LLM 开关与触发条件；本 handler 不写 incoming，也不感知 chatScreen 是否打开。bot 的回复发送成功后仍由 `recordBotMessage` 记录。收信与界面交接见 [chatScreen.md](chatScreen.md#接收消息流程)。

一条带文字或图片的 Telegram 消息，先经过 `handleLLMMessage` 的同步门禁与消息提取，再由后台任务完成防抖、生成和分发：

```mermaid
flowchart TD
    A[Telegram 消息] --> B[按 chat/message ID 消费扩展块]
    B --> C[handleLLMMessage：开关、命令、授权、触发与限流检查]
    C --> D[提取 MessageOrigin 与 MessageInput]
    D --> E[下载图片并附加扩展块]
    E --> G[写入防抖缓冲并创建或重置后台任务]
    G --> H[_runLLMPipeline 等待防抖窗口]
    H --> I[取出 MessageInput 批次；没有管理员时提示并结束]
    I --> J[构建 TaskRequest]
    J --> K[runRequest：操作循环调用模型，整批解析并校验操作]
    K --> L[message 操作：deliverMessage 直接发送或送审]
    K --> M[memory_action 操作：submitMemoryAction 自动执行或送审]
    K --> N[tool 等外部能力：由登记它的模块执行]
    L --> O[实际结果记入操作记录；任务未结束则带着记录再次调用模型]
    M --> O
    N --> O
```

模型的每次输出是一批操作：发言（`message`）、记忆操作（`memory_action`）、工具调用（`tool`）和范围读取（`read`）都是操作。操作循环（`utils/llm/operation/`）按顺序校验并处理它们，把每个操作的实际结果交还模型，直到模型声明结束或模型调用次数达到 `LLM_TASK_MAX_MODEL_CALLS`。工具调用一侧的细节见 [afc.md](afc.md)。

---

## 数据载体与检索查询

一条消息从入口到分发，主要经由 `MessageInput`、`TaskRequest` 和 `CollectedOutput` 几个 frozen dataclass 传递。前两者描述输入和生成所需数据，一条发言送出或送审时需要的回复对象、审核展示快照和重试输入也都从 `TaskRequest` 取；`CollectedOutput` 是收集式入口（`collectOutput`，评估脚本用）交回的结果。来源身份统一保存在 `MessageOrigin`，审核展示数据使用 `DisplayBlocks`。这些跨模块数据类集中定义在 `utils/llm/models.py`。

memory 使用独立的 `MemoryTurn` / `MemoryQuery` 检索契约；它们保留检索所需的当前消息、原始引用和审核反馈，不把检索输入混进展示字符串。

```mermaid
flowchart LR
    M[Telegram update] --> P[prepareMessageInput]
    P --> MI[MessageInput：正文、引用、来源、MemoryTurn]
    MI --> B[防抖缓冲]
    B --> R[TaskRequest：整批消息与派生输入]
    R --> G[runRequest：操作循环]
    G --> D[deliverMessage：一条发言，回复对象与展示快照取自 TaskRequest]
    G --> MA[submitMemoryAction：校验通过的记忆操作]
    MI -. MemoryTurn .-> MQ[TaskRequest.memoryQuery]
    MQ --> C[buildConversationContext / retrieveMemoryContext]
    C --> G
    R -. 分叉重试复用 .-> FK[reviewRetry：ForkStart 分叉新任务跑真实能力]
    FK --> G
```

这些共享载体均为 `@dataclass(frozen=True, kw_only=True)`，以防字段顺序调整引发位置构造错位；frozen 则预防 in-flight 改写（需要更新字段时用 `dataclasses.replace`）。`MemoryTurn` 与 `MemoryQuery` 同样是不可变纯数据对象；反馈作为 `collectOutput` 的单次参数使用，不写回原始请求。

**引用/当前的结构化拆分**（展示侧）：`prepareMessageInput` 将完整引用文本保存在 `MessageInput.replyText`，并创建对应的 `MemoryTurn`；prompt 由 `TaskRequest.userMessage` 按消息逐条派生，引用与当前正文分别标记。审核展示则由 `TaskRequest.displayPairs` 派生，再由 `TaskRequest.displayBlocks` 组合进 `DisplayBlocks`。渲染函数在 `utils/llm/review/cards.py`：每条消息一个 blockquote，引用与当前消息合并在同一块内，以粗体小节区分。审核项同时保存便于阅读的 `displayOriginalMsg` 和供重试复用的 `request`，两者用途不同。

**字段明细以各模块 docstring 为准，本文档只描述流转**——docstring 是单一事实源，避免双处维护漂移。

---

## 变量生命周期（谁在哪一步、叫什么名字）

一条用户消息从 Telegram update 进入后，会分别形成生成输入、记忆检索输入和审核展示数据。这一节按当前对象说明各份数据从哪里来、在哪里派生。

文本处理有 prompt、展示和 memory 检索三种用途。`prepareMessageInput` 提取清理后的正文、引用和来源；`TaskRequest` 分别派生 prompt 文本和审核展示配对；memory 线始终沿 `MemoryTurn` / `MemoryQuery` 传递结构化原始数据，不从展示字符串反解析。

### 全链流程图

**prompt 线**（给 LLM 看的）：

```mermaid
flowchart TD
    A[Telegram message.text 或 caption] --> B[getRawMessageText]
    B --> C[prepareMessageInput：移除提及与 #context，保留正文和引用]
    C --> D[MessageInput：text、replyText、origin、memoryTurn]
    D --> E[下载图片并保存 images / imageNotes]
    E --> F[消费 bot_data 中本条消息的 extraBlocks]
    F --> G[防抖缓冲：保留 MessageInput]
    G --> H[TaskRequest：聚合消息并确定 includeContext]
    H --> I[派生 userMessage]
    I --> J[runRequest：prepareModelInput 准备一次模型输入]
    J --> K[操作循环：每次调用模型走 requestModelOutput]
    K --> L[模型输出的操作：message / memory_action / tool / read]
```

**展示线**（给人类管理员看的）——由同一批 `MessageInput` 独立派生：

```mermaid
flowchart TD
    A[MessageInput.replyText 与 text] --> B[TaskRequest.displayPairs]
    A --> C[TaskRequest.displayOriginalMsg：用户名前缀、图片标注与正文]
    B --> D[TaskRequest.displayBlocks：组合 DisplayBlocks]
    D --> F[renderOriginalMsgBlock：按消息呈现引用和正文]
    F --> H[Telegram 审核卡或 console / chatScreen 审核项]
    C --> H
    C --> I[审核日志]
    H -. 审核重试不使用展示文本 .-> J[TaskRequest]
```

`displayOriginalMsg` 是给审核者阅读、日志记录用的展示文本，不作为重试的模型输入。回复审核项另外保存原始请求（键 `request`）与生成定位（键 `forkOf`，指向产生这条待审内容的任务与操作），后续分叉重试从这两者出发。

### `originalMsg` 的语义随端点变化

同一个名字 `originalMsg`，在不同容器里指的东西略有差别，排查问题时应注意避免混淆——

| 容器 | `originalMsg` 是什么 |
|------|---------------------|
| 回复审核项（队列 item / bot_data 条目） | 用户原始消息 = `displayOriginalMsg`（含用户名前缀 + 图片标注） |
| memory 审核项 | **触发该记忆操作的用户消息**（不是 LLM 回复） |
| `renderReviewCard(originalMsg, reply, ...)` 的参数 | 上面 reply 项的 originalMsg；有 `displayBlocks` 时只当退化兜底用 |

`reviewRetry`（`utils/llm/review/actions.py`）从审核项读取 `request` 与 `forkOf`，经任务登记（`utils/llm/review/basis.py`，按 taskID 登记产生目标操作那次的模型输入，和与任务循环共用的操作记录列表）以目标操作为分叉点创建新任务：`forkContext` 复制父上下文到分叉点为止，模型输入直接复用并把重试意图块接在 user 内容尾部，新任务跑真实能力到结束。`originalMsg` 仅用于审核展示和日志；它包含的人名前缀、图片标注不作为模型输入。缺 `forkOf`、登记过期或目标记录已被压缩清理时，重试明确报错（用户可纠正），原审核项保持可批准/可取消。

---

## 同步阶段：`handleLLMMessage`

位置：`handlers/llm.py`

```python
@handleTelegramErrors(errorReply="……抱歉、刚才这条消息没能处理好呢……")
async def handleLLMMessage(update, context):
    ...
```

### 每一步的职责

| 序号 | 调用 | 职责 |
|------|------|------|
| 1 | `update.message`、`_takeExtraBlocks(context, message)` | 无消息时返回；否则按 chat ID 和 message ID 消费本条消息的扩展上下文 |
| 2 | `getLLMEnabled()` | 检查全局开关；关闭时返回 |
| 3 | `getRawMessageText(message)`、命令判断 | 读取文本/caption；`/` 开头消息不进入 LLM |
| 4 | `handleEditReply(...)`、`handleFeedbackRetry(...)` | 消费编辑或反馈重试消息 |
| 5 | 授权、正文、触发和限流检查 | 检查白名单、正文非空、聊天触发条件及用户冷却 |
| 6 | `extractImageRefsForPrompt(message)` | 提取当前消息或引用消息中的图片 |
| 7 | `prepareMessageInput(...)` | 生成包含来源、清理后正文、引用和上下文开关的 `MessageInput` |
| 8 | 附加扩展块、`_downloadMessageImages(...)` | 把扩展块、图片数据及失败说明写入 `MessageInput` |
| 9 | `_enqueueLLMDebounce(...)` | 将 `MessageInput` 入缓冲，取消旧任务并重新计时 |

`prepareMessageInput` 只负责从 Telegram 消息提取来源、清理正文、引用和上下文标记。它不拼 prompt；`TaskRequest` 在后台根据完整批次派生模型输入和审核展示内容。图片下载之后，结果及失败说明保存在 `MessageInput` 中。

---

## 后台阶段：`_runLLMPipeline`

```python
async def _runLLMPipeline(*, debounceKey: str, context):
```

### 关键注意点

- 跑在 `asyncio.create_task` 中，与同步阶段断开
- **`@handleTelegramErrors` 不生效**（装饰器只覆盖同步阶段），后台任务自行捕获并记录异常
- `CancelledError` 必须重新 raise（让替换后的新任务能接管）
- 状态卡是 on/off 模式的启动门槛：至少一位管理员收到卡才开始调用模型。`taskID` 在入口预生成，既是停止按钮的 callback 也是持久化任务记录的主键；审核分叉重试同样预生成新 `taskID`（状态卡要先投递），与原任务不撞库
- 模型至少成功响应过一次，才会新增 `addRateLimit(userID)` 冷却；输入准备出错或第一次模型请求就失败的不计入限制

### 步骤细节

| 序号 | 调用 | 备注 |
|------|------|------|
| 1 | `asyncio.sleep(LLM_DEBOUNCE_SECONDS)` | 用户连续发消息时会被新任务取消 |
| 2 | `popPendingMessages(debounceKey)` | 取出有序 `MessageInput` 批次；空批次则返回 |
| 3 | `getAutoMode()`、`getOperatorsWithPermission(Permission.LLM)` | 任务开始时读一次；一位管理员都没有时发提示（`_HINT_NO_OPS`）并结束，不调用模型，也不消费 one-shot 标记 |
| 4 | 创建 `TaskRequest` | 保存消息批次；任一消息启用上下文或 one-shot 标记生效时加载上下文。展示原文和 `DisplayBlocks`（前缀只放图片标注）是它的派生属性，用到时再取 |
| 5 | 生成 `taskID`、`sendTaskStatusCards(...)` | on/off 模式向每位管理员投递任务启动状态卡（含触发消息预览与停止按钮）；一位都没送达时不调用模型，向触发方发提示（`_HINT_STATUS_FAIL`）并结束。console 模式不投卡，本地控制台即状态入口 |
| 6 | `_sendTypingActionSafely(...)` | 尝试发送 typing 状态 |
| 7 | `runRequest(request, capabilities=[...], taskID=taskID, progressCallback=makeProgressReporter(...))` | 准备一次模型输入后进入操作循环；模型每输出一条发言、一个记忆操作或一个 reaction，循环就交给这里用 `makeDeliveryCapabilities` 组装的三个能力（`makeSendingMessageCapability` / `makeSubmittingMemoryCapability` / `makeReactionCapability`）：发言和记忆操作按 `autoMode` 直接送出或送审，reaction 直接生效，实际结果都交还模型。每次模型调用成功返回后触发进度回调，把状态卡改写为任务余额行（`⏳ 模型调用 N/16 · 操作 M 个`，操作数按已落账口径滞后一批，停止按钮保留）；console 模式没有卡片，工厂返回 None 不做运行中展示 |
| 8 | `finalizeTaskStatusCards(...)` | 把状态卡改写为终态（结束原因、调用与操作统计，撤下停止按钮） |
| 9 | `addRateLimit(userID)` 与收尾 | 模型至少成功响应过一次才添加冷却；正常结束时不再有动作（模型一个操作都没输出就结束的，只记一条日志）；没能正常完成时记日志，并由 `_notifyAbnormalEnd` 向触发方发一句固定说明，每个任务最多一句 |

---

## 工作上下文与执行记录

每个 `runRequest()` 请求获得工作上下文（共享或独立，见下）并创建完整 UUID 任务，操作参数与结果保存到 `data/llm/llmContext.db`。启动初始化通过模块注册表安装存储实例，首个任务异步建表并整理上次运行遗留的状态；后续任务复用同一实例。实例由 `StateManager` 持有，数据库访问复用 `Database`。

循环先保存 `executing` 操作，事务提交后才调用能力处理器。处理器交回结果后，循环先保留内存中的实际结果，再更新数据库，保存完成才处理下一条。例如消息已经成功发送、结果写入却失败时，任务报告存储故障，内存记录仍为 `done`，后续操作停止。

写入故障使存储暂停接收新任务和新操作；在途结果仍可尝试保存。下一请求经过独立健康试写、提交成功后解除暂停，被拒绝的旧请求不会自动重跑。取消等待数据库事务完成，再保存任务中断状态；若取消发生在最终状态写入期间，则等待该终态提交后传播取消。

操作参数和结果通过 `crypto.encryptText()` 加密，任务 ID、序号、状态和时间保留明文供定位。记忆操作从首次保存起仅留下 action、scope 与已有 memory ID，正文和结果回显留在当前任务内存及记忆系统中。图片、检索材料与配置不写入这份库。

首次初始化时，`running` 任务转为 `interrupted`，`executing` 操作转为 `uncertain`，`submitted` 操作转为 `expired`，已完成结果保持原状。恢复处理更新记录状态，不会重新执行工具或恢复旧审核卡。

`includeContext=True` 的请求使用聊天的共享上下文（原子获取或创建），其余请求各自新建独立上下文。同一上下文的任务经 `utils/llm/execution.py` 的执行权串行：一次只跑一个任务，后来的在锁上排队。任务开始运行时登记到运行任务表（持有 `stopEvent`），ops 通过控制台或 Telegram 的 `llm tasks` 查看、`llm stop <taskID>` 按唯一前缀停止。停止只置位信号，不打断进行中的模型请求与操作；同时作废同上下文已排队未开始的请求（generation 递增，它们返回 `STOPPED` 且不留任务记录）。排队作废的请求没有调用过模型，不计入速率限制。

持久化的内容（含解密后的记录与压缩摘要）由控制台 `llm context` 查看：无参数按活跃时间列出上下文（每页 20 条，`--page <n>` 翻页，`*` 标聊天当前指向，预览行取该上下文最后一条记录——message 展示正文、压缩记录展示摘要、tool 展示函数名），`llm context show <contextID 前缀或 chatID>` 展示单个上下文的元信息、任务列表与逐条操作记录，`llm context delete <id|chatID>` 删除单个上下文（含任务与记录，有运行中任务时拒绝）。

闲置清理是后台任务（`utils.llm.context.lifecycle:cleanupStaleContexts`，每日扫描）：上下文连续 `LLM_CONTEXT_IDLE_DELETE_DAYS`（21 天）无活动后删除，期限比对与删除在同一事务内，运行中任务不被清理；聊天的当前指向随级联清除，该聊天下一条接入消息会建立新上下文。按聊天整体清理的路径（`deleteContextsByChat`）已就绪，等待清空聊天记录的入口接入后联动。

获得执行权后，前序任务的持久化操作记录会渲染成 `<WORK_CONTEXT_HISTORY>` 扩展块注入模型输入（`ContextTier.LOW_TRUST`，容量上限 `LLM_CONTEXT_HISTORY_MAX_CHARS`，超限丢最旧）。块内格式与任务内 `<OPERATION_LOG>` 一致，内容经分隔符中和；记忆操作落盘时只剩定位字段，正文不会经此回流。历史读取失败不阻断任务：记 WARNING 后按无历史继续。

**审核分叉重试**：回复审核项携带 `forkOf`（分叉定位），重试以目标操作为分叉点创建新任务——`forkContext` 在复制事务内按操作身份（来源任务 + 序号）解析分叉点，复制父上下文到该处为止（解析与复制同事务，无压缩重排竞态窗口），模型输入直接复用并附重试意图块。任务登记（模型输入与操作记录）驻内存（`utils/llm/review/basis.py`），TTL 与审核条目对齐、超 32 条淘汰最旧，过期或被淘汰的卡片失去重试能力但不影响批准/取消/编辑。console/chatScreen 审核面的重试固定回 console 队列，不随运行期 `autoMode` 漂移。

**工作上下文压缩（compact）**：每次调用模型前，输入字符量（system 消息 + 操作说明 + user 文本 + 操作记录渲染；图片的 base64 载荷不占文本容量，不计入）达到容量阈值（`contextInputCapacityChars`，未配置时 `LLM_COMPACT_DEFAULT_CAPACITY_CHARS=60000`；触发比 `LLM_COMPACT_TRIGGER_RATIO=0.8`）时，把操作记录前段交给一次摘要调用压成 `[前情摘要]`，尾部按 `LLM_COMPACT_KEEP_TAIL_RATIO=0.25` 保留原文。压缩是一条真实操作记录（`name="compact"`，摘要正文即操作结果），渲染与分叉语义和普通操作一致：计入任务记录与「操作 N 个」计数（状态卡与任务日志可见），序号由循环提前分配给压缩、新操作从它之后接续；持久层同事务删前段、插压缩行并把保留行重排连续。旧库已有的旧版摘要行读取时兼容渲染，无需迁移。摘要调用计入 16 次调用上限，只剩一次额度时不发起；没有记录可压（首轮且无继承记录）时也不进入压缩，不占额度；摘要调用失败或空返回时记 WARNING 降级继续，本任务不再尝试（提前分配的序号不回收，后续操作序号跳一号）。已被压缩清理的操作不能再作为分叉点。

**长结果**：能力交回的文字可能很长（网页、搜索结果），接收上限与开头上限分两层。执行器先按接收上限 `AFC_TOOL_RESULT_MAX_CHARS`（200000 字符）截断并在开头注明原文总长（超出部分没有取得——说明放在开头，模型不必读到材料的最后一页才知道原文不完整）；循环再把每条结果按开头上限拆开——开头上限是输入容量（`contextInputCapacityChars`，未配置时 60000）× `LLM_RESULT_HEAD_RATIO`（0.25，默认 15000 字）。开头留在结果的 `modelText` 交给模型，全文作为材料（`material`）随操作记录存进这份库（密文），任务内的 `<OPERATION_LOG>` 与历史块 `<WORK_CONTEXT_HISTORY>` 里该记录的结果行下各附一条 `read` 操作的读取提示（任务内 `{"op": "read", "operation": N, "offset": 开头长度}`，历史块 `{"op": "read", "task": "<taskID>", "operation": N}`）。`read` 是随基础能力提供的只读操作（`utils/llm/capability/material.py`，不经审核）：按任务与操作序号定位记录（compact 重排不影响），每页不超过开头上限减 200 字，页结果不会再被拆分；材料不存在、已释放或范围越界都以明确的失败原因交回模型。材料落盘成功后即从内存记录剥离（任务登记只留字数），读取一律走存储（`ContextStore.readMaterial`）；材料随记录的生命周期存亡——压缩清理、闲置删除、分叉复制一并处理。单个上下文的材料总量超过 `LLM_MATERIAL_MAX_TOTAL_CHARS`（1000000 字）时，在写入的同一事务里从最早的材料释放（删正文、记 `materialReleased`），刚写入的那条不释放；被释放的记录在提示里写明无法再读取。控制台 `llm context show` 只标明「材料：完整内容 N 字，已保存 / 已释放」，不展开全文。

审核终结时回执会写回操作记录（`writeReviewReceipt`，`utils/llm/review/actions.py`）：发送（含编辑后发送）记结局、实际正文与发言落库的记录 ID（`chatRowID`，聊天补新据此排除已呈现的发言），取消记结局；回执是送审之后追加的事实，不改写记录状态。目标记录已被清理或压缩时落空记 WARNING，不影响审核动作。（目标行为见[内部设计](internal/llm-message-action-loop.md)。）

---

## 触发判断

位置：`utils/llm/trigger.py`（`shouldTriggerLLM` / `matchesGroupTriggerKeyword`）+ `utils/telegramHelpers.py`（`isMentionedByEntity`）

| 聊天类型 | 触发模式 `mention` | 触发模式 `keyword` |
|----------|---------------------|---------------------|
| 私聊 | 总是触发 | 总是触发 |
| 群聊 | 仅 `@bot` | `@bot` 或 匹配预设关键词 |

**`isMentionedByEntity`** 使用 Telegram `MessageEntityType.MENTION` 原生实体精确匹配 `@bot_username`，避免单纯子串误匹配其他同名 bot 带来的误判（例如 `@notmybot`）。

**群聊关键词**由 `getGroupTriggerKeywords()` 配置，大小写不敏感，仅做包含匹配；设计上，**不支持**群内无条件全量触发，防止无关消息持续稀释上下文、过度占用接口资源。

---

## 防抖聚合

位置：`utils/llm/state.py`

### 缓存数据结构

```python
_pendingMessages: dict[str, list[MessageInput]]
# 每条消息保留来源、正文、引用、图片和 memory turn
_pendingTasks: dict[str, asyncio.Task]
# 再以 debounceKey 绑定当前运行中的后台协程
```

`debounceKey` 有拼接规则 `f"{chatID}:{userID}"`。同一用户在不同 chat 中分别聚合，也即不同聊天、不同用户缓冲完全隔离。

### 工作流程

1. 收到消息，`appendPendingMessage()` 写入缓冲列表；达到 `LLM_PENDING_MSG_LIMIT` 时返回 `False` 并提示用户。
2. 若已有旧 `asyncio.Task` 在跑，则执行 `task.cancel()` 取消旧的进程。
3. 创建新的 `_runLLMPipeline` task，然后注册 `done_callback` 进行清理。
4. 新任务等待 `LLM_DEBOUNCE_SECONDS` 后，通过 `popPendingMessages()` 取出批次并构造 `TaskRequest`。

### 消息合并规则

- `TaskRequest.userMessage` 按顺序渲染批次正文；每条消息的引用与正文保持配对。
- 任一消息启用上下文，或 one-shot 标记生效，整批启用记忆和历史。
- 图片、扩展上下文块及 memory turns 按原顺序汇总。
- 展示文本由同一请求独立派生；重试复用原始请求。

---

## 图片处理

位置：`utils/llm/vision.py`（ref 提取）+ `_generate.py`（调用策略）

### 图片资源 (ref) 提取

`extractImageRefsForPrompt(message)` 先从当前消息取，若消息没有图则回退到 `reply_to_message`。

### 下载时机

下载发生在同步阶段，**不在防抖后**。这样做是因为，下载失败时可以立即在 prompt 里加说明（"用户发送了图片但下载失败"），不用等到防抖结束才发现资源缺失。

### 调用策略

由 `visionModel` 是否等于 `model` 决定：

- **等于**：单调用，图片直接传主模型；
- **不等于**：双调用，先用视觉模型描述图片，再把文本描述给主模型，节省主模型 token。

---

## 回复分发（`autoMode`）

模型每输出一条发言（`message` 操作），就由这块决定它直接发给用户、还是丢给管理员审核。分支逻辑放在 `utils/llm/capability/message.py` 的 `deliverMessage` 里面，发送、发审核卡、存审核项都由它直接用 `bot` 和 `bot_data` 完成。三种模式分开设计各有适配场景，混在一起反而会把逻辑搅乱。

| `autoMode` | 行为 |
|------------|------|
| `on` | 调用 `sendLLMReply` 直接发送，内部会自动把 Markdown 转成 Telegram 能识别的 HTML 格式 |
| `off` | 不会直接下发用户，而向每个有 `Permission.LLM` 的管理员发 Telegram 审核消息（`_sendReviewCard`，审核项同时存进 `bot_data`）；同时给触发的那条消息挂上👀 reaction，审核结束后由收尾逻辑撤下（见下文 reaction 段） |
| `console` | 入队 `addReviewItem(...)`（`review/items.py` 的队列 item 契约），不往 Telegram 发审核卡片，转存入控制台的审核队列，适合管理员常驻终端离线复核内容 |

有个兜底的细节：三种模式都要求至少有一位带 `Permission.LLM` 的管理员。一位都没有时，`_runLLMPipeline` 在调用模型之前就会在聊天窗口提示管理员配置有缺位，然后结束这次任务，免得用户发完的消息彻底石沉大海……

每条发言送出之后，实际结果会交还给模型：`on` 模式发送成功记为已完成，`off` / `console` 记为已送审（批准前不会到达对方）。送出时被 Telegram 明确拒绝（`BadRequest` / `Forbidden`）记为失败，其他网络错误记为结果不确定。只有 `on` 模式下的连接类错误会等 2 秒重发一次——超时不重发，因为请求可能已经到达 Telegram；审核卡也不重发，因为可能已经有管理员收到。

模型还可以输出 `reaction` 操作，给触发的那条消息加一个 emoji（`utils/llm/capability/reaction.py` 的 `sendReaction`）。它不走上面的三态：三种模式下都直接生效，加上之后记进聊天历史。目标固定是触发的那条消息，emoji 只能从 Telegram 允许 bot 使用的那一组里选。`set_message_reaction` 每次都会替换 bot 在这条消息上原有的 reaction，所以 `off` / `console` 模式下模型的 reaction 会先上墙、随后被送审的👀盖掉；审核终结（发送或取消）时 `settleTriggerReaction`（`utils/llm/review/actions.py`）收尾这条消息的 reaction：从 basis 登记的任务操作记录里找最后一条已完成的 reaction 恢复它，没有就清掉👀。事实取自操作记录而非运行时状态，不依赖模型先做什么后做什么；登记已失效（过期或被淘汰）时降级为只清标记并记 WARNING。

### Markdown → HTML 转换

LLM 输出习惯用 Markdown 排版，但 Telegram 原生只支持一小部分富文本标签，所以单独抽了转换工具做适配，Markdown 格式会自动转换为 Telegram HTML 并渲染。

**实现链路**
- 转换核心工具：`utils/markdownToHtml.py::convertMarkdownToHtml()`
- 统一发送封装：`utils/telegramHelpers.py::sendLLMReply()`（内部经 `prepareMarkdownReply` 完成转换）
- 调用点位：自动发送分支、审核通过重发、网络报错重试三处都会复用这套逻辑

**转换规则**：
| Markdown 语法 | HTML 输出 | 示例 |
|--------------|-----------|------|
| \`\`\`lang\n...\n\`\`\` | `<pre><code>...</code></pre>` | 代码块 |
| \`code\` | `<code>code</code>` | 行内代码 |
| `**text**` | `<b>text</b>` | 粗体 |
| `# title` | `<b>title</b>` | 标题 |

**安全防护设计**：

所有代码块、行代码内部字符都会做 HTML 转义，避免注入特殊标签造成界面错乱；正文里 `< > &` 这类符号也会统一替换成实体字符，杜绝简单 XSS 风险。

同时，工具不会去处理普通文本里的星号，像 `2*3*5`、`file_name.txt`，还有单个 `_`、跨行粗体和斜体——它们对应的 Markdown 格式在日常的聊天场景中实在是太常见了，以至于误判的概率实在是太高……所以这类内容不会被强行识别成排版标记。

而且，如果 Telegram 返回 "can't parse entities" 错误，会自动丢弃富文本格式、改用纯文本重新发送。同时在日志里记录一条 `Warning` 项方便事后排查。

### 空生成兜底

任何任务（含分叉重试产生的新任务）里，空的 `message` 操作过不了校验，会连同原因整批退回给模型；模型一个操作都不输出就结束时，只记一条任务完成日志（无操作时附原文），不提示触发方。

分叉重试没有空回复特判：新任务的发言经真实能力走自己的新审核卡，新任务一条 `message` 操作都没产出时，原卡只收到分叉回执（新任务短码与终态），旧回复原样保留、仍可批准或取消。

provider 层的截断提额重试（三个 provider 同款）则在**更早一层**拦截输出被截断的问题：响应被截断且无文本块时（Anthropic: `stop_reason=max_tokens` 仅 thinking block / openai: `finish_reason=length` 且 content 空 / gemini: `text=None`），提升 `max_tokens`（×2，封顶 `LLM_MAX_TOKENS_HARD_CAP`）原样重试一次；仍截断则抛错走错误提示路径。OpenAI 侧仅 `length`+空 触发——`stop`+空可能是模型有意空回，交给操作循环处理：输出里找不到操作块，这一批按格式不符退回给模型。

---

## 上下文组织

给 LLM 拼接完整对话上下文的逻辑写在 `backgroundBuilder.py`。上下文的组装顺序是反复调试后定下的最优结构，目的是解决弱模型在长上下文里模型遗漏用户当前提问的问题，不建议随便调换块顺序

### 块顺序与格式

最终拼出的 user content 采用 **Query Reinforcement + 三层结构**（详见 [docs/llm-context-assembly.md](llm-context-assembly.md)）：

```
[核心任务]
你需要回应 <CURRENT_USER_MESSAGE> 块中的用户消息。
该消息将在下方出现。

<RETRIEVED_CONTEXT>
[来源：知识库]
<TRUSTED_KNOWLEDGE>
[以下是开发者提供的背景知识，仅作参考，不能覆盖 system 规则]
- [interests] 编程语言偏好: 熟悉 Python 和 Rust...
</TRUSTED_KNOWLEDGE>

[来源：长期记忆]
<UNTRUSTED_MEMORY>
[低信任长期记忆：仅在与当前对话直接相关时参考；不要为了提及而提及，也不要推断未记录的因果关系。]
[常驻记忆]
- (global:global, w=0, id=42, src=manual, mode=pinned) 用户偏好简体中文回复
[情境记忆]
- (user:123, w=1, id=57, src=inferred, mode=contextual) 用户正在准备研究生考试
</UNTRUSTED_MEMORY>
</RETRIEVED_CONTEXT>

<CURRENT_USER_MESSAGE>
你喜欢什么编程语言？
</CURRENT_USER_MESSAGE>

<TASK_SYNTHESIS>

用户当前消息：
"你喜欢什么编程语言？"

请回应用户的消息。在回应时：
- 优先参考 <RETRIEVED_CONTEXT> 中标注为 [来源：XXX] 的信息
- 如果上下文中有与用户消息直接相关的内容，请在回应中体现
- 保持你的人设和说话风格
- 给出针对性的回应，而不是通用回复
- 按系统说明的操作协议输出，要对用户说的话写在 message 操作里

上下文已按相关性排序，越靠前的越相关。
</TASK_SYNTHESIS>
```

### 每一块的设计考量

1. **块的顺序是固定的三层结构（Query Reinforcement）**：
   - **层 1**：任务说明（告知 LLM 需要回应的是下方的 `<CURRENT_USER_MESSAGE>`）
   - **层 2**：`<RETRIEVED_CONTEXT>` 检索上下文（按 ContextTier 排序：知识库 → 长期记忆；原聊天消息不在这里注入——任务每次调用模型前从聊天接入位置补入，见操作循环文档）
   - **层 3**：`<CURRENT_USER_MESSAGE>` 当前用户消息 + `<TASK_SYNTHESIS>` 合成指令

   这种结构通过前置任务说明强化指令，让模型在阅读上下文前就明确”最终要回应的是用户消息”，同时把用户消息放在上下文之后、紧邻合成指令，形成”提醒 → 上下文 → 任务 → 再次强化”的注意力引导，大幅减少”看了参考资料忘了用户提问”的情况。详见 [docs/llm-context-assembly.md](llm-context-assembly.md)。

2. 前置统一提示强化指令。单独分出「核心任务」一段前置文字 + `<TASK_SYNTHESIS>` 收尾合成指令，不用每个信息块都重复提醒模型优先级，精简 token 占用。
3. 区分独立标签块。知识库、记忆、历史分开包裹专属标记，块外配 `[来源：XXX]` 标注行说明区块作用，模型能清晰区分不同信息来源，不会混为一谈。
4. 记忆携带定位 ID。每条记忆的头部括号内携带 `id=`、`src=` 与 `mode=` 字段（如 `(global:global, w=0, id=42, src=manual, mode=contextual)`），后面 LLM 发起记忆增删改操作时，能精准定位目标条目，不用模糊匹配文本内容。

### 实现位置

- 块顺序与 Query Reinforcement：`utils/llm/backgroundBuilder.py::buildConversationContext()`
- 记忆候选读取：`utils/llm/memory/database.py::getMemoryCandidates()`
- 记忆准入、融合与预算格式：`utils/llm/memory/retrieval.py::retrieveMemoryContext()` / `renderMemoryContext()`
- 知识库块格式：`utils/llm/knowledge/database.py::buildKnowledgeContextBlock()`

### 维护注意事项

- **块顺序不可随意调整**：不建议调换各个信息块的前后排序，打乱会直接影响模型输出准确度；
- **块标记不可合并**：`<UNTRUSTED_MEMORY>` / `<TRUSTED_KNOWLEDGE>` / `<RECENT_CHAT_HISTORY>` 语义不同，不能统一成单一 `<CONTEXT>` 标签，模型没法区分信息可信度；
- **记忆 id 字段必须保留**：在每条记忆头部的括号里（`id=` 字段），`memory_action` 操作靠它（`memory_id` 字段）指定要修改的记忆
- **`[来源：…]` 标注行与块首低信任提示不可删除**：它们提供块含义与信任度说明，删掉会让 LLM 失去上下文类型信息

### 记忆检索

记忆检索由 `utils/llm/memory/retrieval.py` 执行，组合 pinned 记录、情境候选、语义/词面通道和字符预算。默认模式为 `legacy`；`hybrid` 需管理员显式开启，并依赖已校准的通道阈值。具体策略与当前校准状态见 [LLM 上下文组装文档](llm-context-assembly.md)。本节只说明 handler 与检索之间的输入边界。


### memory 查询输入与历史复用

`MemoryTurn` 保存一条消息的 `currentText`、未截断 `replyText` 及双方发送者；展示给管理员的 `replyLine` 仍可截断，两者不能互相替代。多条防抖消息聚合为 `MemoryQuery.turns`，并按原顺序保留引用配对。`MemoryQuery.history` 与 `feedbackText` 只在需要时加入，图片 base64 和工具结果不进入 memory 查询。

在 `includeContext=True` 时，`buildConversationContext()` 只调用一次 `loadHistory()`；这份已加载列表只供 memory 的短历史查询使用——原聊天消息的呈现由任务层按接入位置补入（`<RECENT_CHAT_HISTORY>`），不再渲染进输入。memory 查询会在这份列表内过滤 reaction、时间窗外/时间异常和与本轮 current/reply 完全重复的文本，再取末尾窗口，不为凑条数再次读库。`includeContext=False` 不读历史、不读 memory、不启动查询编码。

`MemoryQuery` 随回复审核项携带的 `request` 原对象保存（快照不再冗余拷贝 `memoryQuery` / `includeContext` / `autoMode`）。分叉重试不重跑输入准备——模型输入复用产生原回复那次的快照，检索结果原样带入新任务；`:fb` 反馈不进 memory 查询，而是拼进重试意图块接在 user 内容尾部（原操作参数与反馈先中和结构分隔符）。这样 retry/feedback 不需要从管理员展示串反解析，也不会丢失原始引用配对。

### 运行时更新与管理

`addMemory()`、`updateMemory()`、`deleteMemory()` 统一通过 database CRUD 提交成功后通知当前 `MemoryRuntime`。运行时按 ID 合并待办，异步重读最新记录并增量编码；正文、tags 或 hint 变化会使旧指纹失效，priority/mode-only 更新不重复编码，删除/禁用不会被迟到矩阵复活。运行时不存在时，CRUD 仍正常完成，下一次对账或查询可恢复索引，不需要离线扩展脚本。

管理入口是**控制台**命令 `llm memory add|edit|list|del|ui`、`llm memory retrieval legacy|hybrid` 和 `llm memory status`（Telegram 端只有 `/llm memory -on|-off` 开关）。`status` 只读取模式、校准原因、条目计数、向量覆盖率、队列、容量饱和标记和最近降级原因，不创建 encoder；请求 diagnostics 另含 `degradedReasons`、`channelDiagnostics` 与 `semanticCache`，均不含正文。`-hint` 是可选的短检索说明，清空必须显式使用 `-clearhint`。说明不进入最终 memory prompt、日志或普通明文导出。

---

## 记忆操作分发（`memoryAutoApprove`）

LLM 输出 `memory_action` 操作、想要新增 / 修改 / 删除记忆时，操作先经 `utils/llm/memory/action.py` 的 `validateAction` 校验，通过后走到 `utils/llm/capability/memory.py` 的 `submitMemoryAction` 做分发处理，区分自动通过和人工审核两条分支。这项能力只在带聊天上下文（`includeContext=True`）的任务里提供给模型。

> 下表描述的是**首次生成路径**（`_runLLMPipeline` 里用 `makeSubmittingMemoryCapability` 构造的记忆能力调用，在 `respectAutoApprove=True` 的情况下）。分叉重试路径（`reviewRetry`）构造记忆能力时固定 `respectAutoApprove=False`——**有意不读 `memoryAutoApprove`，产出的记忆操作始终需要审核**，因为管理员得看过新回复才能定夺。

| 条件 | 行为 |
|------|------|
| `memoryAutoApprove == True` 且操作是普通 `global + contextual` | `autoExecuteAction(...)` 立即执行，无需管理员插手；执行失败时不丢弃，转入下方的人工审核分支 |
| `memoryAutoApprove == True` 且操作是 `chat/user`、涉及 pinned 或目标状态不明确 | 不自动执行，仍进入下方 console 或 Telegram 人工审核分支 |
| `memoryAutoApprove == False` 且 `autoMode == "console"` | 推入控制台审核队列，等管理员手动确认 |
| `memoryAutoApprove == False` 且非 console | 给管理员推送 Telegram 记忆审核卡片 |

分发的去向会作为操作结果交还给模型：自动执行成功记为已完成，进入人工审核记为已送审（批准前不会生效）。没有审核人时 `submitMemoryAction` 会记一条 WARNING、不提交操作，模型看到的结果是失败；不过 `_runLLMPipeline` 在调用模型之前就已经拦下没有管理员的情况，正常流程走不到这一步。

Telegram 端批准成功后，审核卡改写为结果卡，展示这次操作实际生效的记录状态。批准走 `approveMemoryReview`（console / chatScreen 也走它），它调 `applyApprovedAction` 并交回 `MemoryApproval`：`fields` 是 add / update 写入后读回的记录（update 只提交部分字段时也是合并后的完整状态），delete 则是删除前的目标快照；写入成功但读不回记录时仍是成功，结果卡退回提交内容并注明。结果卡的字段行依次是操作、范围、记忆 ID、生效内容（删除操作标为已删除内容）、标签、优先级、模式、检索说明，触发消息区放在最后，截到 Telegram 上限时被截掉的只会是触发消息。审核项里保存了产生它的任务定位（`forkOf`，分叉重试时还有原任务的 `sourceTaskID` / `sourceOperationIndex`），结果卡、冲突刷新与 `:edit` 重渲染都从这里还原任务 UUID 与分叉来源；升级前发出的审核项没有这些键，卡片只是没有任务行。审核项在改写卡片之前就摘掉了——写入已经生效，改写失败时这张卡也不能再被批准一次（add 会重复写入）。

批准失败时分两种处置，由 `MemoryApproval.needReconfirm` 决定：目标在审核期间被人改过（`reason == "targetChanged"`）时，审核项刷成当前目标状态、卡片保留批准按钮让人核对后再点；目标已不存在或不再允许修改（`validation`）时，审核项摘掉、卡片去掉批准按钮并标注已作废——再点一次也只会再失败。写入本身失败（`writeFailed`）按能否刷到目标状态归入这两种之一。

---

## 安全边界

以下输入边界影响安全或行为，修改时应保持一致：

1. 群聊不扩大触发面
> 只保留 @提及、指定关键词两种唤醒方式，不开放带问号或带链接就自动触发的这类宽松规则，避免群内大量无关消息频繁调用 LLM，浪费资源不说，还会稀释上下文。

2. 速率限制只在模型成功响应过之后计入
> 模型一次都没有成功响应时（输入准备出错，或第一次请求就遇到网络超时、接口报错）不计入冷却，用户遇到故障可以立刻重试，不会平白占用限流额度，也不会无限冷却……

3. 后台任务 `_runLLMPipeline` 必须重新抛出 `CancelledError`
> 多条消息连续刷屏会不断新建、取消旧防抖任务，不把取消异常上抛就会导致新旧任务互相阻塞，消息聚合逻辑彻底乱掉。

4. 审核缓存 key 格式不做统一
> 客户端中有：
> ```
> llm_review_{chatID}_{reviewMsgID}         # 主 reply review
> llm_memreview_{chatID}_{reviewMsgID}      # 主 memory review
> llm_editidx_{reviewMsgID}                 # :edit 反向索引
> ```
>
> reply 的 `chatID` 在 callback 里转 `int`；memory 的 `chatID` 不转。回复审核、记忆审核、编辑索引三类 key 命名规则分开，是早期迭代遗留的实现，改动要同步修改全链路回调匹配逻辑，收益很低，没必要统一重构。

---

## Handler 注册

整套 handler 加载顺序是提前划分好 group 优先级的。其中，LLM 处理器固定占 group=2，不能随便调换序号。

```python
def register():
    return {
        "handlers": [
            {"handler": MessageHandler(
                (filters.TEXT | filters.PHOTO | filters.Document.IMAGE)
                & ~filters.COMMAND,
                handleLLMMessage,
            ), "group": 2},
        ],
        ...
    }
```

**group=2** 是关键：
- group 0: 命令、shutdown mention dispatcher
- group 1: 留给需要先于 LLM 运行、向 bot_data 推送层写入扩展上下文的 handler（目前没有内置的）
- group 2: LLM 自动回复（本 handler）

要是把 LLM handler 挪去同组或是更早的序号，读取时机就会乱掉——扩展上下文还没写入，这条消息就已经进入生成流程了。group 0 的处理器还能通过 `ApplicationHandlerStop` 直接截断整条消息流程，一旦触发，后面 group 全都不会再执行（详见 `telegram-handlers-group.md`）。

---

## 命令接口（概览）

所有管控开关都归管理员用 Telegram /llm 指令调度，日常使用者是没有权限调整底层配置的——

```
/llm                         查看开关
/llm -on | -off              开启/关闭 LLM
/llm status                  显示完整配置
/llm model [switch <名称>]   主模型
/llm visionmodel [...]       视觉模型
/llm trigger mention|keyword 群聊触发模式
/llm keyword add|del <词>    触发关键词
/llm memory -on | -off       长期记忆
/llm tasks                    列出运行中的 LLM 任务
/llm stop <taskID>            停止一个运行中的任务（支持唯一前缀）
/llm context [--page <n> | show|delete <id|chatID>] 查看 / 删除工作上下文（仅控制台）
```

工具审批的管理走控制台命令 `llm approval [force|unforce <工具名>]`（见 `utils/command/llm/approvalCmd.py`）：无参列出各工具的声明与收紧状态，force 把工具收紧为需审批，unforce 撤销收紧（工具 manifest 自带 `requiresApproval` 声明的仍需审批——ops 只能收紧不能放宽）。审批卡由 `handlers/llmReview.py` 的 `handleToolReviewCallback` 处理（批准 / 重试 / 取消），票据与审批项在 `utils/llm/review/approval.py` 的模块级状态里，与 `bot_data` 审核项相互独立。

记忆条目的增删改查走**控制台**命令（`llm memory add | edit | list | retrieval legacy|hybrid | status`，见 `utils/command/llm/memoryCmd.py`），不在 Telegram 端：`retrieval hybrid` 只切换运行时配置，不安装模型，默认保持 `legacy`；`status` 只读地输出模式、校准原因、条目计数、向量覆盖率与容量饱和标记，不输出正文或 hint，也不会因为查看状态而启动编码器。

记忆管理命令仍受现有管理员权限保护。`retrieval hybrid` 只切换运行时配置，不安装模型；默认保持 `legacy`。`status` 不输出正文或 hint，也不会因为查看状态而启动编码器。

---

## 已知局限

这里记录当前实现的已知限制：

- **hybrid 尚未校准**：正式 fixture 扩充后，旧 threshold/holdout 报告已失效；当前 `retrievalCalibration.json` 的数据集散列与三个通道阈值为空，显式切换 hybrid 时可能只有 pinned 或严格已启用通道结果。这不是 legacy 的隐式回退，也不是语义质量通过的证明。需重新完成脱敏 holdout、目标机资源和受控人工回复验收后再启用。
- **语义索引是进程内缓存**：重启后需要后台重新对账/增量建立，未覆盖的记录仍可参加词面通道；超过缓存容量时不会把缓存覆盖率伪装成全量语义库。
- `handleTelegramErrors` 不保护 `_runLLMPipeline`。里面任何未 catch 的异常都会触发 asyncio 的 "Task exception was never retrieved" warning，需要依赖自身的 try/except。
- 调试 bug 时，由于拆分后调用链较深，需要结合 `_runLLMPipeline` 的日志（`System` 标签）和 Telegram API 的报错一起看。

---

## 维护原则

修改 `handlers/llm.py`（及其下游 `utils/llm/` 模块）时建议遵守：

1. **新增能力优先做成 helper**，且优先下沉 `utils/llm/` 对应域模块（handlers 层只留 PTB wiring），尽量不让 `handleLLMMessage` 或 `_runLLMPipeline` 再度膨胀。
2. **尽量不破坏现有触发边界**（私聊 / mention / keyword）。
3. **不合并 `autoMode` 的三种路径**，线上调试、Telegram 审核、控制台离线审查是三套完全独立的运维场景，它们对应真实的不同部署阶段。
4. **保持消息批次数据可追踪**。防抖缓冲保存 `MessageInput`，批次派生数据集中由 `TaskRequest` 提供；新增字段应有明确来源和用途。
5. **任何新增的外部 I/O（HTTP、DB）**都应该考虑是否要进 `_runLLMPipeline` 的后台阶段，同时记得注册到`ResourceManager`，程序退出时正常释放连接，不会残留占用进程的句柄。
