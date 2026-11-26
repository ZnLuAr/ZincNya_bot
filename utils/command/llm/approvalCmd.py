"""
utils/command/llm/approvalCmd.py

llm approval 控制台子命令：查看与收紧 AFC 工具的人工审批要求。

审批判定 = manifest 声明 OR ops 收紧（只能收紧不能放宽）；force/unforce 只写
afcTools.json 的 requireApproval，即时生效。工具审批卡在模型调用工具前投递给
全部 ops，见 utils/llm/review/approval.py。
"""

from utils.afc.toolManager import getAllAfcTools, setApprovalRequired
from utils.core.logger import logAction, LogLevel, LogChildType




def _formatApprovalList() -> str:
    """渲染各工具的 声明/收紧/判定 三列；无工具时返回一句提示。"""
    allTools = getAllAfcTools()
    if not allTools:
        return "当前没有已安装的 AFC 工具\n"

    lines = []
    for toolName, toolData in sorted(allTools.items()):
        declared = "声明" if toolData.get("approvalDeclared") else "-"
        forced = "收紧" if toolData.get("approvalForced") else "-"
        verdict = "需审批" if toolData.get("requiresApproval") else "免审"
        lines.append(f"  {toolName:<16} {verdict}  (声明:{declared} 收紧:{forced})")
    return "AFC 工具审批要求：\n" + "\n".join(lines) + "\n"


def _formatUsage() -> str:
    return "用法：llm approval [force|unforce <工具名>]\n"


async def handleApprovalCommand(rest: list[str], app):
    if not rest:
        print(_formatApprovalList())
        return

    action = rest[0].lower()
    if action not in ("force", "unforce") or len(rest) < 2:
        print(f"❌ 无法理解这个子命令\n{_formatUsage()}")
        return

    toolName = rest[1]
    allTools = getAllAfcTools()
    if toolName not in allTools:
        known = "、".join(sorted(allTools)) if allTools else "(无)"
        print(f"❌ 没有叫 {toolName} 的工具（可用：{known}）\n")
        return

    required = action == "force"
    if not setApprovalRequired(toolName, required):
        print(f"❌ 写入 afcTools.json 失败，{toolName} 的审批设置未变更\n")
        return

    manifestDeclared = allTools[toolName].get("approvalDeclared")
    if required:
        print(f"已收紧：{toolName} 的调用需要人工审批\n")
    elif manifestDeclared:
        # unforce 只撤收紧；manifest 声明的工具仍需审批
        print(f"已撤销收紧，但 {toolName} 的 manifest 声明了需要审批，判定不变（需审批）\n")
    else:
        print(f"已撤销收紧：{toolName} 恢复免审\n")

    await logAction(
        "System", "AFC 工具审批设置变更",
        f"{toolName} requireApproval={'true' if required else 'false'}（控制台）",
        LogLevel.INFO, LogChildType.WITH_ONE_CHILD,
    )
