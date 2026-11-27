"""
utils/llm/capability/

LLM 自带的能力，每个能力一个文件，说明、校验与送出都在里面：

    - message：发言——按 autoMode 直接发送或送审
    - memory：记忆操作——自动批准并执行，或送审
    - reaction：给触发消息加 emoji reaction——不经审核，直接生效
    - material：按范围读取结果过长的操作保存的完整内容——只读存储，不经审核

发言和记忆操作各有「真正送出」与「只收集」两种构造方式，入口按场景选用：Telegram
首次生成与审核重试都用前者（重试产生的记忆操作固定送审），只收集的构造留给评估
脚本。reaction 不经审核，两种路径都提供。工具等外部能力不在这里，它们在各自模块
初始化时登记到 utils/llm/operation/capabilities.py。
"""

from .message import (
    MESSAGE_CAPABILITY_NAME,
    deliverMessage,
    makeCollectingMessageCapability,
    makeMessageCapability,
    makeSendingMessageCapability,
)
from .memory import (
    MEMORY_CAPABILITY_NAME,
    makeCollectingMemoryCapability,
    makeMemoryCapability,
    makeSubmittingMemoryCapability,
    submitMemoryAction,
)
from .reaction import (
    REACTION_CAPABILITY_NAME,
    makeReactionCapability,
    sendReaction,
)
from .material import READ_CAPABILITY_NAME, makeReadCapability

from utils.llm.models import TaskRequest


def makeDeliveryCapabilities(
    request: TaskRequest,
    *,
    bot, botData, autoMode: str, opsList: list,
    respectAutoApprove: bool = True,
) -> list:
    """
    组装送出三元组（发言、记忆送审、reaction）：Telegram 首次生成与审核
    重试共用的交付能力组合，顺序即提供顺序。

    respectAutoApprove=False 时记忆操作始终送审——重试产生的记忆操作，ops
    要看过新回复才能定夺。reaction 不经审核，三种 autoMode 下都直接生效。
    """
    return [
        makeSendingMessageCapability(
            request, bot=bot, botData=botData, autoMode=autoMode, opsList=opsList,
        ),
        makeSubmittingMemoryCapability(
            request, bot=bot, botData=botData, autoMode=autoMode, opsList=opsList,
            respectAutoApprove=respectAutoApprove,
        ),
        makeReactionCapability(request, bot=bot),
    ]


__all__ = [
    "MESSAGE_CAPABILITY_NAME",
    "deliverMessage",
    "makeCollectingMessageCapability",
    "makeDeliveryCapabilities",
    "makeMessageCapability",
    "makeSendingMessageCapability",
    "MEMORY_CAPABILITY_NAME",
    "makeCollectingMemoryCapability",
    "makeMemoryCapability",
    "makeSubmittingMemoryCapability",
    "submitMemoryAction",
    "REACTION_CAPABILITY_NAME",
    "makeReactionCapability",
    "sendReaction",
    "READ_CAPABILITY_NAME",
    "makeReadCapability",
]
