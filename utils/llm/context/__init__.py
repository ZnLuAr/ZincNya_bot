"""
utils/llm/context/

工作上下文：聊天里一路累积的操作记录，任务靠它知道之前做过什么。

    - store：上下文、任务与加密操作记录的事务存储
    - journal：任务循环与存储之间的写适配（执行前后保存）
    - history：持久化操作记录渲染为模型输入里的历史块
    - chatSync：原聊天消息按位置补入模型输入
    - compaction：输入逼近容量时把前段记录压成摘要
    - lifecycle：存储实例的安装与取得、闲置上下文的周期清理

按子模块导入。不属于这里、但常被一起找的两块：运行任务的登记、停止与同上下文
串行在 utils/llm/execution.py，审核分叉重试的复现材料在 utils/llm/review/basis.py。
"""
