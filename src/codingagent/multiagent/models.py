"""多 Agent 协作的结构化消息与产物。全部 Pydantic，便于落库与复现。"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, Field

from codingagent.domain.models import RunTrace

RoleName = Literal["planner", "executor", "critic", "orchestrator"]
Decision = Literal["approve", "revise", "reject"]


class Plan(BaseModel):
    """Planner 产出：把题目拆成可执行的修复步骤。不含答案，只含策略。"""

    problem_id: str
    hypothesis: str = ""
    steps: list[str] = Field(default_factory=list)
    focus_symbols: list[str] = Field(default_factory=list)
    risk_notes: str = ""
    tokens: int = 0


class ReviewRequest(BaseModel):
    """Critic 的输入：只看 patch 与测试报告，不看 correct_code。"""

    problem_id: str
    strategy: str
    patch_text: str = ""
    changed_files: list[str] = Field(default_factory=list)
    test_passed: bool = False
    test_summary: str = ""
    error_category: str = ""
    steps_used: int = 0
    tokens: int = 0


class CriticVerdict(BaseModel):
    """Critic 产出：是否接受当前 patch，附理由与改进建议。"""

    decision: Decision = "reject"
    confidence: float = 0.0
    reasons: list[str] = Field(default_factory=list)
    suggestions: list[str] = Field(default_factory=list)
    tokens: int = 0

    @property
    def approved(self) -> bool:
        return self.decision == "approve"


class RoleMessage(BaseModel):
    """Blackboard 中一条带版本号的角色消息。"""

    seq: int
    version: int
    role: RoleName
    payload: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class CollaborationTrace(BaseModel):
    """一次协作的完整产物：计划、各轮 trace、评审、最终裁决。"""

    trace_id: str = Field(default_factory=lambda: uuid.uuid4().hex)
    problem_id: str
    strategy: str
    idempotency_key: str = ""
    plan: Plan | None = None
    rounds: list[RunTrace] = Field(default_factory=list)
    reviews: list[CriticVerdict] = Field(default_factory=list)
    messages: list[RoleMessage] = Field(default_factory=list)
    final_decision: Decision = "reject"
    approved: bool = False
    dead_letter: bool = False
    dead_letter_reason: str = ""
    total_tokens: int = 0
    started_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    finished_at: datetime | None = None
    meta: dict[str, Any] = Field(default_factory=dict)
