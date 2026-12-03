"""多 Agent 协作层：Planner / Executor / Critic 三角色 + Blackboard 共享状态。

设计原则：
- 复用既有 AgentRunner 做执行，不重写 ReAct 循环；
- 所有角色通过结构化 JSON 通信，产出可审计；
- 黑板用版本号 CAS 防并发覆盖，幂等键防重复提交，信号量限流，死信兜底；
- 内部不接触 gold patch / correct_code，critique 只依据测试报告与 patch 文本。
"""

from .blackboard import Blackboard, BlackboardConflict
from .models import (
    CollaborationTrace,
    CriticVerdict,
    Plan,
    ReviewRequest,
    RoleMessage,
)
from .orchestrator import MultiAgentOrchestrator, OrchestratorSettings
from .roles import CriticRole, ExecutorRole, PlannerRole

__all__ = [
    "Blackboard",
    "BlackboardConflict",
    "CollaborationTrace",
    "CriticVerdict",
    "Plan",
    "ReviewRequest",
    "RoleMessage",
    "MultiAgentOrchestrator",
    "OrchestratorSettings",
    "PlannerRole",
    "ExecutorRole",
    "CriticRole",
]
