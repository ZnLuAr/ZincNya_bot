"""
utils/afc/capability.py

把 AFC 工具箱登记为 LLM 操作循环的一种能力。

AFC 只登记一个能力 tool；具体调用哪个工具写在操作的 name 字段里，工具名因此
自成命名空间，不会和其他能力重名。说明、校验、处理分别转给 contextBuilder 与
executor。

声明或被 ops 收紧为需审批的工具走票据：presubmit 阶段整批投卡（不逐个等待），
handle 阶段按操作顺序等待裁决——批准后执行，取消 / 过期 / 停止记 SKIPPED，
投递失败记 FAILED 回传模型降级。免审工具不建票据，行为与审批机制引入前一致。
"""

from utils.llm.operation.types import Capability, Operation, OperationResult, OperationStatus, TaskInfo
from utils.llm.operation.capabilities import registerCapability

from utils.afc.contextBuilder import buildToolsDescription
from utils.afc.executor import runTool, splitToolName, validateCall
from utils.afc.registry import getEnabledToolsSchema
from utils.afc.toolManager import isApprovalRequired
from utils.llm.context.basis import takeTaskBasis
from utils.llm.review.approval import (
    DECISION_APPROVED,
    DECISION_CANCELLED,
    DECISION_EXPIRED,
    awaitToolApproval,
    submitToolApproval,
    takeTaskTicket,
)




TOOL_CAPABILITY_NAME = "tool"

_ALLOWED_KEYS = {"name", "parameters"}




def _describe(task: TaskInfo) -> str:
    return buildToolsDescription(getEnabledToolsSchema())


async def _validate(args: dict, task: TaskInfo) -> str | None:
    unknownKeys = set(args) - _ALLOWED_KEYS
    if unknownKeys:
        return f"tool 操作只接受 name 和 parameters 两个字段，多出了：{'、'.join(sorted(unknownKeys))}"
    return validateCall(args.get("name"), args.get("parameters"))


async def _presubmit(operations: tuple[Operation, ...], task: TaskInfo) -> None:
    """整批投卡：需审批的工具操作在此建票据，处理阶段按序等待裁决。"""
    # 分叉重试锚在 presubmit 时点的任务进度上：审批中的操作没有持久行，
    # 取已有记录的最大序号做锚（无记录或查无 basis 则 0）
    basis = takeTaskBasis(task.taskID)
    anchorIndex = (
        max((record.operation.index for record in basis.records), default=0)
        if basis is not None else 0
    )
    for operation in operations:
        # 审批判定的 key 域是纯工具名（manifest / afcTools.json），而操作里写的是
        # 「工具名.函数名」完整调用名——先拆段再判；格式不对说明后面 validate
        # 也会拦，不投卡
        split = splitToolName(operation.args.get("name"))
        if split is None or not isApprovalRequired(split[0]):
            continue
        await submitToolApproval(
            task, operation=operation, toolName=operation.args["name"], anchorIndex=anchorIndex,
        )


async def _handle(operation: Operation, task: TaskInfo) -> OperationResult:
    # 免审操作无票据直接执行；有票据则等裁决（投卡已在 presubmit 完成）
    ticket = takeTaskTicket(task.taskID, operation.index)
    if ticket is None:
        return await runTool(operation.args["name"], operation.args.get("parameters"))

    decision = await awaitToolApproval(ticket, task.stopEvent)
    if decision == DECISION_APPROVED:
        # 审批等待期间工具可能被停用，runTool 执行前自会再查一次
        return await runTool(operation.args["name"], operation.args.get("parameters"))
    if decision == DECISION_CANCELLED:
        return OperationResult(status=OperationStatus.SKIPPED, modelText="ops 取消了这次工具调用")
    if decision == DECISION_EXPIRED:
        return OperationResult(status=OperationStatus.SKIPPED, modelText="审批卡已过期，未执行")
    if decision == "stopped":
        return OperationResult(status=OperationStatus.SKIPPED, modelText="任务停止，工具调用未执行")
    return OperationResult(status=OperationStatus.FAILED, modelText="审批卡投递失败，工具调用未执行")




def registerToolCapability() -> None:
    """登记 tool 能力（模块 initFunction；LLM 不 import AFC，由 AFC 把自己加进去）。"""
    registerCapability(Capability(
        name=TOOL_CAPABILITY_NAME,
        describe=_describe,
        validate=_validate,
        handle=_handle,
        presubmit=_presubmit,
    ))
