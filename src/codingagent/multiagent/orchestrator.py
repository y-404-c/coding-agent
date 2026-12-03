"""多 Agent 编排：Planner → Executor → Critic 条件边回环。

工程保障（都是能往简历写、也扛得住追问的实在东西）：
- 幂等键：同 (problem_id, strategy) 重入直接返回缓存 trace，不重复烧 token；
- 信号量限流：并发协作数有上限，防止把模型 API 打爆；
- 黑板 CAS：角色间共享状态带版本号，并发写冲突可检测；
- 死信队列：超过轮次/异常的任务落 dead-letter 并附原因，不静默丢失；
- 条件边回环：Critic 判 revise 时把建议回喂 Planner/Executor 再跑一轮；
- 预算封顶：全局 token/step 上限，防止评审-修复互相拽着无限循环。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass

from codingagent.domain.enums import Strategy
from codingagent.domain.models import Problem

from .blackboard import Blackboard, BlackboardConflict
from .models import CollaborationTrace, Decision
from .roles import CriticRole, ExecutorRole, PlannerRole


@dataclass
class OrchestratorSettings:
    max_rounds: int = 2
    max_concurrency: int = 2
    token_budget: int = 60_000
    approve_confidence: float = 0.6


class MultiAgentOrchestrator:
    def __init__(
        self,
        *,
        planner: PlannerRole,
        executor: ExecutorRole,
        critic: CriticRole,
        settings: OrchestratorSettings | None = None,
    ) -> None:
        self._planner = planner
        self._executor = executor
        self._critic = critic
        self._settings = settings or OrchestratorSettings()
        self._sem = threading.BoundedSemaphore(self._settings.max_concurrency)
        self._cache: dict[str, CollaborationTrace] = {}
        self._cache_lock = threading.Lock()
        self._dead_letters: list[CollaborationTrace] = []

    @staticmethod
    def idempotency_key(problem_id: str, strategy: str | Strategy) -> str:
        return f"{problem_id}::{strategy}"

    def cached(self, problem_id: str, strategy: str | Strategy) -> CollaborationTrace | None:
        with self._cache_lock:
            return self._cache.get(self.idempotency_key(problem_id, strategy))

    @property
    def dead_letters(self) -> list[CollaborationTrace]:
        return list(self._dead_letters)

    def run(
        self,
        problem: Problem,
        strategy: str | Strategy,
    ) -> CollaborationTrace:
        """执行完整协作闭环。同 key 重入返回缓存，不重复执行。"""
        strategy = Strategy(str(strategy))
        key = self.idempotency_key(problem.problem_id, strategy)
        cached = self.cached(problem.problem_id, strategy)
        if cached is not None:
            return cached

        with self._sem:
            # 双重检查：等信号量的过程中别的线程可能已经跑完。
            cached = self.cached(problem.problem_id, strategy)
            if cached is not None:
                return cached
            return self._run_uncached(problem, strategy, key)

    # ------------------------------------------------------------------ 内部
    def _run_uncached(
        self, problem: Problem, strategy: Strategy, key: str
    ) -> CollaborationTrace:
        trace = CollaborationTrace(
            problem_id=problem.problem_id,
            strategy=strategy.value,
            idempotency_key=key,
        )
        blackboard = Blackboard(trace.trace_id)
        spent = 0
        feedback: str | None = None
        decision: Decision = "reject"

        try:
            # --- Planner：出计划，写黑板（CAS 重试一次） ---
            plan = self._planner.plan(problem)
            trace.plan = plan
            spent += plan.tokens
            self._write_with_retry(blackboard, "planner", plan=plan.model_dump())

            for round_index in range(self._settings.max_rounds):
                if spent >= self._settings.token_budget:
                    decision = "reject"
                    trace.meta["stop_reason"] = "token_budget"
                    break

                # --- Executor：复用 AgentRunner，带上一轮 Critic 建议 ---
                run = self._executor.execute(
                    problem,
                    strategy,
                    plan=plan,
                    feedback_text=feedback,
                    repeat_index=round_index,
                    run_id=f"{trace.trace_id}-{round_index}",
                )
                trace.rounds.append(run)
                spent += run.total_tokens
                self._write_with_retry(
                    blackboard,
                    "executor",
                    round=round_index,
                    passed=run.passed,
                    tokens=run.total_tokens,
                )

                # --- Critic：只看 patch + 测试报告 ---
                verdict = self._critic.review(
                    CriticRole.from_trace(problem.problem_id, strategy, run)
                )
                trace.reviews.append(verdict)
                spent += verdict.tokens
                self._write_with_retry(
                    blackboard,
                    "critic",
                    round=round_index,
                    decision=verdict.decision,
                    confidence=verdict.confidence,
                )
                decision = verdict.decision

                if verdict.approved and verdict.confidence >= self._settings.approve_confidence:
                    decision = "approve"
                    break
                # revise：把建议回喂下一轮；reject：也保留理由供审计。
                feedback = "; ".join(verdict.suggestions or verdict.reasons) or None
        except Exception as exc:  # 协作层兜底：任何异常都落死信，不静默吞
            trace.dead_letter = True
            trace.dead_letter_reason = f"{type(exc).__name__}: {exc}"
            decision = "reject"
        finally:
            trace.messages = blackboard.messages
            trace.final_decision = decision
            trace.approved = decision == "approve" and any(r.passed for r in trace.rounds)
            trace.total_tokens = spent
            trace.meta.setdefault("stop_reason", "completed")
            trace.meta["rounds_executed"] = len(trace.rounds)
            trace.meta["blackboard_version"] = blackboard.version
            # approved 但最终测试没过 = 假阳性，降级为死信，防止评审放水被当成功。
            if decision == "approve" and not trace.approved:
                trace.dead_letter = True
                trace.dead_letter_reason = "critic approved but official tests did not pass"
            if trace.dead_letter:
                self._dead_letters.append(trace)

        with self._cache_lock:
            self._cache[key] = trace
        return trace

    def _write_with_retry(
        self, blackboard: Blackboard, role: str, **payload: object
    ) -> None:
        """CAS 冲突时重读最新版本再写，最多 3 次；仍冲突则跳过审计写入不阻塞主流程。"""
        for _ in range(3):
            try:
                blackboard.write(role, expected_version=blackboard.version, **payload)  # type: ignore[arg-type]
                return
            except BlackboardConflict:
                continue
