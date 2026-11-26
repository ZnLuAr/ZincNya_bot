"""
utils/llm/context/basis.py

按 taskID 登记每个任务的快照。

包括三份内容，供审核分叉重试重跑生成时复现当时的条件：

    - 实际使用的模型输入：一次任务只在开始时准备一次输入（检索记忆、描述
      图片都在那一步完成），重试直接复用它、不重新准备——重跑要基于和当时
      一致的材料，而不是拿新的检索结果再生成一次。
    - 已完成的操作记录：重试从产生待审内容的那个操作处切开，之前的操作作为
      已有进度原样渲染给模型，目标操作本身重新生成。
    - 触发任务的原始请求：重试入口按它构造同构请求（工具审批卡的分叉重试用，
      能力层运行期只拿得到 TaskInfo，从这里补齐）。

操作记录登记的是任务循环正在追加的同一个列表，不复制副本——原任务还在运行
时产生的审核项也能分叉，取到的就是当时的最新进度（含分叉继承的前缀）。

登记只在待审卡还有效的窗口内保留（卡片本身是内存态，重启即失效），TTL 与
审核条目对齐；条目数超上限时释放最旧的登记，对应卡片失去重试能力，批准、
取消与编辑不受影响。
"""

import time
from dataclasses import dataclass, field

from config import LLM_REVIEW_TTL_SECONDS

from utils.llm.client import ModelInput
from utils.llm.models import TaskRequest
from utils.llm.operation.types import OperationRecord




# 注册表条目上限：超出时按创建时间释放最旧的登记
_TASK_BASIS_MAX_TASKS = 32




@dataclass
class TaskBasis:
    """各个任务登记的，实际使用的模型输入，和与任务循环共用的操作记录列表。"""

    contextID: str
    modelInput: ModelInput
    records: list[OperationRecord] = field(default_factory=list)
    request: TaskRequest | None = None
    createdAt: float = 0.0


_taskBases: dict[str, TaskBasis] = {}




def registerTaskBasis(
    taskID: str, contextID: str, modelInput: ModelInput, records: list[OperationRecord],
    request: TaskRequest | None = None,
) -> None:
    """
    登记一个任务实际使用的模型输入与操作记录列表。

    records 必须传任务循环会追加的同一个列表（分叉任务从继承的前缀记录起步），
    登记不复制副本——列表继续增长对取用方直接可见。同 ID 重复登记按最新一次覆盖。
    request 是触发任务的原始请求：工具审批等审核卡分叉重试时按它构造同构的
    重试请求（能力层只拿得到 TaskInfo，从这里补齐）。
    """
    _evictExpired()
    _evictOverloaded()
    _taskBases[taskID] = TaskBasis(
        contextID=contextID, modelInput=modelInput, records=records,
        request=request, createdAt=time.time(),
    )


def takeTaskBasis(taskID: str) -> TaskBasis | None:
    """取得一个任务登记的模型输入与操作记录列表；已过期或被淘汰时返回 None。"""
    _evictExpired()
    return _taskBases.get(taskID)


def _evictExpired() -> None:
    """清理超过 TTL 的登记；窗口与审核条目一致，卡片失效后这些内容没有用途。"""
    cutoff = time.time() - LLM_REVIEW_TTL_SECONDS
    for taskID in [key for key, basis in _taskBases.items() if basis.createdAt < cutoff]:
        del _taskBases[taskID]


def _evictOverloaded() -> None:
    """条目数超上限时释放最旧的登记，限制常驻内存。"""
    while len(_taskBases) >= _TASK_BASIS_MAX_TASKS:
        oldest = min(_taskBases, key=lambda taskID: _taskBases[taskID].createdAt)
        del _taskBases[oldest]
