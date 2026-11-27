# AFC 错误处理规范

> 最后更新：2026-11-27
>
> Written by ZincNya~ ❤

这份规范定义 AFC 框架内错误如何抛出、传递、捕获、记录——旨在给出一份区分调用错误、外部依赖错误、预期外错误的指南，确保日志可追溯、交给 LLM 的失败原因可读、测试友好。

## 目录

- [概述](#概述)
- [核心原则](#核心原则)
- [错误类体系](#错误类体系)
- [错误处理层级](#错误处理层级)
- [框架级异常类](#框架级异常类)
- [日志记录规范](#日志记录规范)
- [测试指南](#测试指南)
- [参考](#参考)

---

## 概述

AFC 工具执行是一条长长的调用栈：从操作循环到 `executor`，再到 `工具函数`，最后到 `外部 API`，错误可能在任何一层冒出来。要是每层各按各的处理，最后就会乱成一团——所以，这份统一规范便应势而生了。目的有四：

1. **让错误传递清晰**：区分调用本身的错误、外部依赖错误、预期外错误；
2. **让日志可追溯**：关键错误记 `logSystemEvent`，便于审计和调试；
3. **让失败原因可读**：交给 LLM 的是一句读得懂的原因，而非一大坨堆栈 traceback；
4. **使测试友好**：特定异常类型，便于单元测试断言。

---

## 核心原则

用一句话来概括，就是 **工具用抛异常表示失败，executor 统一接住，记为失败并把原因交给 LLM。**

不应该在工具函数内部直接返回 `"错误：xxx"` 字符串——executor 只要拿到字符串就记为「已完成」，LLM 在操作记录里看到的状态和实际情况对不上，日志里记下的也是 `AFC 执行成功`。正确的做法是抛 `ToolError` 或 `ToolDependencyError`，把给 LLM 看的原因写在异常消息里。

---

## 错误类体系

错误也是分种类的——调用时填错了参数，和外部 API 突然掉线，是两回事，不该混为一谈。目前 AFC 把错误分成四类，各自对应一种异常：

### 1. 调用本身的错误 → `ToolError`

> **语义**：这次调用没法完成，问题出在调用上（参数格式错误、超出范围、不支持的值、算不出来）。
>
> **处理**：executor 记为失败，异常消息原文交给 LLM。消息要写成 LLM 读了能改正调用的说明，不带内部路径、密钥或堆栈。
>
> **定义位置**：`utils/afc/errors.py`（框架级，所有工具共享）。

### 2. 外部依赖错误 → `ToolDependencyError`

> **语义**：外部 API / 服务不可用、超时、认证失败、限流。
>
> **含义**：工具函数抛出此异常表示"我的实现没问题，但依赖的外部服务遇到了问题"。
>
> **处理**：和 `ToolError` 一样，executor 记为失败，异常消息原文交给 LLM。
>
> **定义位置**：`utils/afc/errors.py`（框架级，所有工具共享）。

### 3. 工具内部业务错误 → 工具自定义异常（建议继承 `ValueError`）

> **语义**：工具特有的业务逻辑错误（如"不支持的运算符"、"数学域错误"）。
>
> **处理**：在工具入口捕获，转成 `ToolError` 再抛出。自定义异常直接漏到 executor 的话，会被当成预期外错误，消息到不了 LLM。
>
> **建议**：让工具自定义异常继承 `ValueError`，这样，在工具入口用一条 `except` 即可覆盖，同时保留精确的异常类型供单测断言。
>
> **定义位置**：工具目录下的 `errors.py`。

### 4. 预期外错误 → 其他异常

> **语义**：未预料的异常（代码 bug、依赖库内部错误）。
>
> **处理**：由 executor 的 `except Exception` 兜底，记为失败并记 ERROR 日志。LLM 只看到 `工具 <名称> 内部出错（<异常类名>）`，异常内容只进日志。`AFCError` 基类本身也按这一类处理——只有 `ToolError` 和 `ToolDependencyError` 的消息会交给 LLM。

---

## 错误处理层级

四类异常抛出来之后，得有能接住它们的东西。AFC 从下到上分为四层，每层各管一段——工具函数只管抛出、入口函数负责把异常收拢成约定的两种、executor 负责落成明确的结果，框架层则负责接住漏出来的异常：

### 1. 工具函数层（内部实现，如 API 客户端）

**职责**：抛出语义化异常，携带足够的上下文信息。

**规则**：
- 外部依赖错误按类型抛 `ToolDependencyError`（认证失败、限流、服务不可用、超时、网络错误）
- 调用本身的错误抛 `ToolError`；抛 `ValueError` 或工具自定义异常也可以，但要由入口层转成 `ToolError`
- **不捕获 `Exception`**（让上层兜底）

**示例**：

```python
from utils.afc.errors import ToolError, ToolDependencyError

# 正面示例：语义清晰
if response.status == 401:
    raise ToolDependencyError("API 密钥无效或已过期")
elif response.status == 429:
    raise ToolDependencyError("API 请求频率超限")
elif response.status == 400:
    raise ToolError(f"参数不合法：{param}")

# 反面示例：全用 ValueError，语义不清；漏到 executor 后消息也到不了 LLM
if response.status != 200:
    raise ValueError(f"API 错误 {response.status}")
```

### 2. 工具入口函数层（如 `getWeather` / `calculate`）

**职责**：让走出入口的异常只剩 `ToolError` 和 `ToolDependencyError` 两种，消息是写给 LLM 看的原因。

**规则**：
- 参数一看就不对的，直接抛 `ToolError`
- 内部实现抛出的 `ValueError` / 工具自定义异常，转成 `ToolError`（`raise ToolError(str(e)) from e`）
- `ToolDependencyError` 原样往上抛
- 预期外的 `Exception` 可以不管，executor 会兜底；想给 LLM 一句比「内部出错」更具体的话时再转换，转换后的消息只带异常类型，不带异常内容
- 入口处记不记日志由工具自己定——executor 对每次失败都会记一条

**模板**：

```python
async def toolEntry(...) -> str:
    """工具入口函数"""
    if not param:
        raise ToolError("参数不能为空")

    try:
        # ... 实现逻辑
        return formattedResult

    except ValueError as e:
        # 调用本身的错误
        await logSystemEvent("tool_input_error", f"...{e}")
        raise ToolError(str(e)) from e

    except ToolDependencyError as e:
        # 外部依赖错误
        await logSystemEvent("tool_dependency_error", f"...{e}")
        raise

    except Exception as e:
        # 预期外错误——细节只进日志，消息里只带异常类型
        await logSystemEvent("tool_unexpected_error", f"...{type(e).__name__}: {e}")
        raise ToolDependencyError(f"服务暂时不可用（{type(e).__name__}）") from e
```

### 3. Executor 层（`utils/afc/executor.py`）

**职责**：运行工具函数，把每种情况落成一个明确的结果（已完成 / 失败）交回操作循环。

**规则**：
- 工具函数返回字符串 → 记为已完成，返回值交给 LLM；超过接收上限 `AFC_TOOL_RESULT_MAX_CHARS`（200000 字符）时只保留前一段并注明原文总长（超出部分没有取得），记一条 WARNING。上限之内的长度问题（开头保留多少、余下怎么读）由操作循环负责
- 工具函数抛 `ToolError` / `ToolDependencyError` → 记为失败，异常消息原文交给 LLM；消息为空时换成「工具没有给出失败原因」
- 工具函数抛其他异常 → 记为失败，LLM 只看到 `工具 <名称> 内部出错（<异常类名>）`
- 执行超过 `AFC_TOOL_TIMEOUT_SECONDS`、返回值不是字符串 → 记为失败
- `CancelledError` 记日志后继续向外抛，不当成失败吞掉
- `ToolError` / `ToolDependencyError` 的消息会原文交给 LLM，也会写进日志——因此「不暴露敏感细节」的责任落在写这条消息的工具身上，密钥、内部路径等敏感信息不要拼进去。其他异常的内容则只留在日志里，executor 不会把它交给 LLM

Executor 是框架统一入口，工具开发者几乎无需关心此层——工具函数只需正常返回结果字符串，或抛出异常让框架捕获。各种情况对应的文字和日志事件，列在 [docs/afc.md](afc.md) 的「超时与异常」一节。

### 4. 框架层（registry / 操作循环）

**职责**：扫描工具、把调用接进操作循环；校验不通过或有异常漏出来时，给出明确的结果而不是让任务崩掉。

**规则**：
- 工具导入失败（`ImportError`）在当前的实现为静默跳过、**不记日志**，继续扫描其它工具
- 被禁用工具（`isAfcToolEnabled() == False`）不出现在工具说明里；LLM 仍然调用它时，校验返回 `工具 <工具名> 当前未启用`——这是开关行为，不算错误
- 调用校验不通过（未知工具、参数不匹配、类型不符）不抛异常，原因作为一句文字退回给 LLM，这一批操作都不执行
- 取工具说明、校验、处理这三步里漏出来的异常，由操作循环接住并记日志（`LLM 能力说明异常` / `LLM 操作校验异常` / `LLM 操作处理异常`）

——缺了依赖而 import 不进来的工具，最多让它自己不上线，其他工具照常可用。

---

## 框架级异常类

上面反复提到的 `ToolError` 和 `ToolDependencyError`，就定义在这里。框架级异常放在一处，所有工具共享，不用自己再造一个：

### 定义位置：`utils/afc/errors.py`

```python
"""
AFC 框架级异常定义。

工具用抛异常表示失败，不把失败写进正常返回文字：
    - ToolError：调用本身有问题（参数取值不对、算不出来等），消息会交给模型
    - ToolDependencyError：外部依赖不可用，消息同样会交给模型
其他异常由执行器兜住并记为失败，异常内容只进日志，不交给模型。
"""


class AFCError(Exception):
    """AFC 框架基础异常类。"""
    pass


class ToolError(AFCError):
    """
    工具明确失败。

    消息文字会作为失败原因交给模型，要写成模型读了能改正调用的说明，
    不要带内部路径、密钥或堆栈。
    """
    pass


class ToolDependencyError(AFCError):
    """
    外部依赖错误（网络 API、数据库、文件系统等）。

    工具遇到外部依赖不可用时应抛此异常，执行器记为失败并把消息交给模型。
    """
    pass
```

### 工具自定义异常（继承 `ValueError`）

工具目录下 `errors.py` 定义业务异常，继承 `ValueError` 以便入口层统一捕获、转成 `ToolError`：

```python
class MyToolError(ValueError):
    """工具业务错误基类（继承 ValueError）"""
    pass


class SpecificError(MyToolError):
    """具体错误类型（供单测精确断言）"""
    pass
```

**好处**：

1. 单测可精确断言 `with pytest.raises(SpecificError)`
2. 入口层统一 `except ValueError` 覆盖所有子类
3. 语义清晰：这些都是"调用本身的错误"，不是内部 bug

---

## 日志记录规范

### 何时记日志

executor 对每次执行至少记一条，工具不用重复操心：

| 场景 | 级别 | 事件名 |
|------|------|--------|
| 工具执行成功 | INFO | `AFC 执行成功` |
| 工具抛 `ToolError` / `ToolDependencyError` | INFO | `AFC 工具报告失败` |
| 预期外错误（其他异常） | ERROR | `AFC 执行异常` |
| 工具执行超时 | WARNING | `AFC 执行超时` |
| 返回值不是字符串 | ERROR | `AFC 返回值类型不符` |
| 返回值超过接收上限 `AFC_TOOL_RESULT_MAX_CHARS` | WARNING | `AFC 返回内容超接收上限` |
| 执行中途被取消 | WARNING | `AFC 执行被取消` |

工具想留下更细的现场（查的是哪个城市、算的是哪条表达式），可以在入口处再记一条自己的事件，事件名由工具自己起，如 `<tool>_input_error` / `<tool>_dependency_error`。

### 日志格式

```python
await logSystemEvent(
    "event_type",
    f"简要描述：{toolName}.{funcName}, 关键参数=..., error={str(e)}"
)
```

**注意**：不要在日志里回显密钥 / 凭据（按 key 名引用）；虽然 `logSystemEvent` 已做了部分的脱敏，但工具自己拼接的消息还需要自己检查。

---

## 测试指南

测试错误处理和测试正常流程是两码事——要验证的不是"它能算对"，而是"它在出岔子时会不会整段垮掉"：对的异常该抛、错的堆栈不该暴露；日志是要记的、格式是要对的……

### 调用本身的错误

```python
async def test_invalid_input():
    with pytest.raises(ToolError, match="参数不能为空"):
        await toolEntry(invalidParam)
```

### 外部依赖错误

```python
async def test_dependency_error():
    with patch('...client', side_effect=ToolDependencyError("服务不可用")):
        with pytest.raises(ToolDependencyError, match="服务不可用"):
            await toolEntry(...)
```

### 预期外错误

```python
async def test_unexpected_error():
    with patch('...impl', side_effect=RuntimeError("bug")):
        with pytest.raises(ToolDependencyError) as excInfo:
            await toolEntry(...)

    # 消息只带异常类型，不带异常内容
    assert str(excInfo.value) == "服务暂时不可用（RuntimeError）"
```

### 精确异常断言（工具内部）

```python
def test_specific_error_raised():
    with pytest.raises(SpecificError):
        internalFunction(badInput)
```

---

## 参考

- `utils/afc/errors.py` — 框架级异常类
- `utils/afc/executor.py` 的 `runTool()` — 工具调用顶层异常处理
- [docs/afc.md](afc.md) — AFC 架构文档
