"""
utils/llm/review/approval.py

工具审批的票据与投卡。

tool 能力在 presubmit 阶段为每个需审批的工具操作建票据、把审批卡投递给全部
ops（整批先投、不逐张等待）；handle 阶段按操作顺序等待票据裁决。票据是进程内
asyncio.Future：回调先到就先落定，等待方后到立即拿到结果；停止信号与 TTL 过期
也走同一票据（resolve 成 "expired"），等待方用 asyncio.wait 双等待停止信号。

票据、审批项与卡片反查索引都是本模块的模块级状态（进程内、TTL 过期、重启即
失，与 items.py 的 bot_data 审核项同生命周期）：存取全在本模块一侧闭合，不经
bot_data 传递——capability 与任务入口无需再拿 botData 通道，回调侧也只调本
模块的接口。key 前缀不进 items.py，避免清理逻辑相互 import 成环。

审批卡投给多位 ops、任何一位都可裁决：审批项按 ticketID 存、已投卡片按
(所在聊天, msgID) 建反查索引——两位 ops 的私聊消息序号撞上时也不会互相覆盖。
"""

import asyncio
import time
import uuid
from dataclasses import dataclass

from config import LLM_REVIEW_TTL_SECONDS, Permission

from utils.core.logger import logSystemEvent, LogLevel
from utils.operators import getOperatorsWithPermission

from .cards import buildForkSourceLine, buildProgressLine, renderToolApprovalCard


# 票据裁决的取值（也是 awaitToolApproval 的返回值；stopped 由等待方感知）
DECISION_APPROVED = "approved"
DECISION_CANCELLED = "cancelled"
DECISION_EXPIRED = "expired"
DELIVERY_FAILED = "deliveryFailed"

_STOPPED_NOTE = "[任务已停止，未执行]"
_EXPIRED_NOTE = "[审批已过期，未执行]"
_DISCARDED_NOTE = "[本次未执行]"




@dataclass
class ToolApprovalTicket:
    """
    一次工具调用的审批票据。

    future 的结果即裁决（approved / cancelled / expired / deliveryFailed）；
    stopped 不走票据——等待方从 stopEvent 醒来后自行处理。bot 是投卡用的
    Bot 实例引用（运行期资源），作废卡片时复用。anchorIndex 是分叉重试的
    锚点：presubmit 当时任务记录的最大操作序号（无记录则 0）——审批中的
    工具操作没有持久行，重试分叉不能直接用它的序号。
    """

    ticketID: str
    taskID: str
    chatID: str
    operationIndex: int
    toolName: str
    parameters: dict
    anchorIndex: int
    bot: object = None
    future: asyncio.Future = None
    modelCall: int = 0
    sourceTaskID: str = ""
    sourceOperationIndex: int = 0




# 模块级状态：票据本体、per-task 暂存（presubmit 与 handle 是两次独立调用、
# 无共享闭包，票据只能经模块级传递；按 taskID 隔离）、审批项与卡片反查索引
_tickets: dict[str, ToolApprovalTicket] = {}
_taskTickets: dict[str, dict[int, ToolApprovalTicket]] = {}
_reviews: dict[str, dict] = {}
_cardIndex: dict[str, str] = {}


def _toolCardIndexKey(chatID, msgID) -> str:
    return f"{chatID}_{msgID}"


async def submitToolApproval(task, *, operation, toolName, anchorIndex) -> ToolApprovalTicket:
    """
    建票据并投卡：逐 ops 发送审批卡，至少一位收到 = 已投递。

    task.bot 为 None（控制台评估等入口）或没有可投的 ops、或全部投递失败时，
    票据直接落定为 deliveryFailed——等待方按 FAILED 回传模型，自然降级。
    投递失败的卡片位置不进反查索引，迟到回调自然查无此项。
    """
    loop = asyncio.get_running_loop()
    ticket = ToolApprovalTicket(
        ticketID=uuid.uuid4().hex,
        taskID=task.taskID,
        chatID=task.chatID,
        operationIndex=operation.index,
        toolName=toolName,
        parameters=operation.args.get("parameters") or {},
        anchorIndex=anchorIndex,
        bot=task.bot,
        future=loop.create_future(),
        modelCall=operation.modelCall,
        sourceTaskID=task.sourceTaskID,
        sourceOperationIndex=task.sourceOperationIndex,
    )
    _tickets[ticket.ticketID] = ticket
    _taskTickets.setdefault(task.taskID, {})[operation.index] = ticket

    bot = task.bot
    opsList = getOperatorsWithPermission(Permission.LLM)
    if bot is None or not opsList:
        ticket.future.set_result(DELIVERY_FAILED)
        _removeReview(ticket.ticketID)
        return ticket

    try:
        text, markup = renderToolApprovalCard(
            ticket.toolName, ticket.parameters, task.chatID,
            progressLine=buildProgressLine(task.taskID, operation.modelCall, operation.index),
            forkSourceLine=buildForkSourceLine(task.sourceTaskID, task.sourceOperationIndex),
        )
        delivered = []
        for opsID in opsList:
            try:
                msg = await bot.send_message(
                    chat_id=opsID, text=text, reply_markup=markup, parse_mode="HTML",
                )
                delivered.append((str(msg.chat_id), msg.message_id))
            except asyncio.CancelledError:
                raise
            except Exception:
                continue  # 逐个尝试，至少一位收到即可
    except asyncio.CancelledError:
        raise
    except Exception:
        # 票据已建、卡片没投出去：先落定 deliveryFailed 让等待方走 FAILED 降级，
        # 异常向上交给 presubmit 记 WARNING；否则 future 无人落定，handle 会挂到停止
        ticket.future.set_result(DELIVERY_FAILED)
        _removeReview(ticket.ticketID)
        raise

    if not delivered:
        ticket.future.set_result(DELIVERY_FAILED)
        _removeReview(ticket.ticketID)
        return ticket

    _reviews[ticket.ticketID] = {
        "taskID": ticket.taskID,
        "chatID": ticket.chatID,
        "cards": delivered,
        "createdAt": time.time(),
    }
    for cardChatID, msgID in delivered:
        _cardIndex[_toolCardIndexKey(cardChatID, msgID)] = ticket.ticketID
    return ticket


def resolveToolApproval(ticketID: str, decision: str) -> bool:
    """回调裁决入口（approve / cancel）；票据有效且未决时落定一次，返回是否生效。"""
    ticket = _tickets.get(ticketID)
    if ticket is None or ticket.future.done():
        return False
    ticket.future.set_result(decision)
    return True


def findTicketByCard(chatID, msgID) -> ToolApprovalTicket | None:
    """从审批卡位置（query.message 的 chat_id + message_id）反查票据。"""
    ticketID = _cardIndex.get(_toolCardIndexKey(chatID, msgID))
    return _tickets.get(ticketID) if ticketID else None


def takeTaskTicket(taskID: str, operationIndex: int) -> ToolApprovalTicket | None:
    """handle 阶段取走 presubmit 预挂的票据；取走即出暂存表（免审操作返回 None）。"""
    taskMap = _taskTickets.get(taskID)
    if taskMap is None:
        return None
    return taskMap.pop(operationIndex, None)


def _removeReview(ticketID: str) -> None:
    """
    裁决/作废后删审批项、反查索引与票据本体；不动 per-task 暂存。

    暂存是 handle 取票据的通道：裁决可能发生在 handle 取用之前（ops 手速快过
    循环），若这里一并删除，取消裁决会被 takeTaskTicket 的 None 分支当成免审
    直接执行。暂存只由 takeTaskTicket 消费、任务收尾 discardTaskTickets 清。
    """
    entry = _reviews.pop(ticketID, None)
    if entry:
        for cardChatID, msgID in entry.get("cards", []):
            _cardIndex.pop(_toolCardIndexKey(cardChatID, msgID), None)
    _tickets.pop(ticketID, None)


def finalizeToolReview(ticketID: str) -> None:
    """回调裁决生效后的收尾：删审批项与卡片索引（卡片编辑由回调侧自行完成）。"""
    _removeReview(ticketID)


async def awaitToolApproval(ticket: ToolApprovalTicket, stopEvent: asyncio.Event) -> str:
    """
    等待裁决：approved / cancelled / expired / deliveryFailed / stopped。

    双等待票据与停止信号，先到者胜；stopEvent 先醒时作废卡片并收尾票据，
    迟到的批准经票据已删而落空（findTicketByCard 查无票据 → 回调提示失效）。
    """
    async def _waitForStop():
        await stopEvent.wait()
        return "stopped"

    stopWaiter = asyncio.ensure_future(_waitForStop())
    futureWaiter = asyncio.ensure_future(ticket.future)
    try:
        done, _ = await asyncio.wait(
            {stopWaiter, futureWaiter}, return_when=asyncio.FIRST_COMPLETED,
        )
    finally:
        for waiter in (stopWaiter, futureWaiter):
            if not waiter.done():
                waiter.cancel()

    # 两个都完成时（毫秒级竞态）取 stopped：停止边界的语义是保守的
    # ——停止后才点下的批准不执行
    if stopWaiter in done:
        result = "stopped"
    else:
        result = futureWaiter.result()

    if result == "stopped":
        await _discardTicket(ticket, _STOPPED_NOTE)
    elif result == DECISION_EXPIRED:
        # cleanupExpiredToolApprovals 只 resolve 不删条目：卡片编辑与收尾在这里做
        await _discardTicket(ticket, _EXPIRED_NOTE)
    return result


async def discardTaskTickets(taskID: str) -> None:
    """
    任务收尾时清掉本任务未被 handle 消费的票据（前序失败被 SKIPPED 的工具操作），
    卡片标注「本次未执行」；已由裁决/作废路径收尾的票据不在暂存表，自然跳过。
    """
    for ticket in list(_taskTickets.pop(taskID, {}).values()):
        await _discardTicket(ticket, _DISCARDED_NOTE)


def cleanupExpiredToolApprovals() -> None:
    """
    过期清理。在过期时还在等审批的票据判为 expired（等待方醒来编辑卡片并收尾条目）。
    已裁决的票据不动（approve / cancel 后条目由回调侧收尾，这里不覆盖裁决）；
    审批项与票据同在模块级状态里，重启一起消失，没有孤儿条目要扫。
    """
    cutoff = time.time() - LLM_REVIEW_TTL_SECONDS
    for ticketID, entry in list(_reviews.items()):
        if entry.get("createdAt", 0) >= cutoff:
            continue
        ticket = _tickets.get(ticketID)
        if ticket is not None and not ticket.future.done():
            ticket.future.set_result(DECISION_EXPIRED)


async def _discardTicket(ticket: ToolApprovalTicket, note: str) -> None:
    """作废票据：已投卡片尽力标注说明，然后收尾条目。"""
    if ticket.bot is not None:
        entry = _reviews.get(ticket.ticketID)
        for cardChatID, msgID in (entry.get("cards", []) if entry else []):
            try:
                await ticket.bot.edit_message_text(
                    chat_id=cardChatID, message_id=msgID, text=note, parse_mode="HTML",
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                continue  # 卡片可能已被删除；标注是尽力而为
    _removeReview(ticket.ticketID)
    await logSystemEvent(
        "LLM 工具审批票据作废",
        f"task={ticket.taskID}, tool={ticket.toolName}, note={note}",
        LogLevel.INFO,
    )
