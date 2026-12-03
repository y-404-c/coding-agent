"""三个角色：Planner 拆解、Executor 执行、Critic 评审。

只有 Planner / Critic 调 LLM，且严格 JSON 协议；Executor 直接复用既有 AgentRunner，
不重写 ReAct 循环。任何角色失败都降级而非抛穿：Planner 用默认计划，Critic 保守拒绝。
"""

from __future__ import annotations

import json
import re
from typing import Any

from codingagent.agent.loop import AgentRunner
from codingagent.domain.enums import Strategy
from codingagent.domain.models import ChatMessage, Problem, RunTrace
from codingagent.llm.base import LLMClient, LLMError

from .models import CriticVerdict, Plan, ReviewRequest

_JSON_FENCE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.S)


def _extract_json(text: str) -> dict[str, Any]:
    """从模型输出里稳健抽取一个 JSON 对象：先去代码围栏，再括号配对。"""
    fenced = _JSON_FENCE.search(text)
    raw = fenced.group(1) if fenced else text
    start = raw.find("{")
    if start < 0:
        raise ValueError("no JSON object in response")
    depth = 0
    for i in range(start, len(raw)):
        if raw[i] == "{":
            depth += 1
        elif raw[i] == "}":
            depth -= 1
            if depth == 0:
                return json.loads(raw[start : i + 1])
    raise ValueError("unbalanced JSON object")


class PlannerRole:
    """把题目拆成修复计划。只给 buggy_code 与测试，不给 correct_code。"""

    SYSTEM = (
        "You are the Planner in a multi-agent bug-fixing team. "
        "Analyze the buggy code and tests, then output a short repair plan. "
        "Reply with ONE JSON object only: "
        '{"hypothesis": str, "steps": [str], "focus_symbols": [str], "risk_notes": str}. '
        "Do not output the fixed code — only a plan. Never guess from any hidden answer."
    )

    def __init__(self, llm: LLMClient) -> None:
        self._llm = llm

    def plan(self, problem: Problem) -> Plan:
        user = (
            f"Problem: {problem.problem_id}\n"
            f"Description: {problem.description.strip() or 'infer from tests'}\n"
            f"Buggy code ({problem.entry_path}):\n{problem.buggy_code}\n"
            f"Tests:\n{problem.test_code[:2000]}"
        )
        messages = [
            ChatMessage(role="system", content=self.SYSTEM),
            ChatMessage(role="user", content=user),
        ]
        try:
            response = self._llm.complete(messages, json_mode=True)
            data = _extract_json(response.text)
            return Plan(
                problem_id=problem.problem_id,
                hypothesis=str(data.get("hypothesis", ""))[:500],
                steps=[str(s) for s in data.get("steps", [])][:8],
                focus_symbols=[str(s) for s in data.get("focus_symbols", [])][:8],
                risk_notes=str(data.get("risk_notes", ""))[:500],
                tokens=response.total_tokens,
            )
        except (LLMError, ValueError, TypeError, json.JSONDecodeError):
            # 降级：不靠计划也能跑，只是没有额外提示。
            return Plan(
                problem_id=problem.problem_id,
                hypothesis="planner unavailable; fall back to default strategy",
                steps=["read target symbol", "make minimal fix", "run official tests"],
            )


class ExecutorRole:
    """执行者：直接调用既有 AgentRunner，把计划作为额外提示注入反馈入口。"""

    def __init__(self, runner: AgentRunner) -> None:
        self._runner = runner

    def execute(
        self,
        problem: Problem,
        strategy: Strategy | str,
        *,
        plan: Plan | None = None,
        feedback_text: str | None = None,
        repeat_index: int = 0,
        run_id: str | None = None,
    ) -> RunTrace:
        """把 Planner 计划与 Critic 建议注入题面 description，使其真正进入 user prompt。

        AgentRunner 内部自纠正循环不暴露 feedback 入参，故在边界处用 model_copy
        构造一个带了协作提示的 Problem，不改 Runner 签名、不污染原始数据集对象。
        """
        hints: list[str] = []
        if plan is not None:
            steps = "; ".join(plan.steps) or "no explicit steps"
            hints.append(f"[Planner] hypothesis={plan.hypothesis}; steps={steps}")
        if feedback_text:
            hints.append(f"[Critic] {feedback_text}")
        effective = problem
        if hints:
            extra = "\n\n## Collaboration hints\n" + "\n".join(hints)
            effective = problem.model_copy(
                update={"description": (problem.description or "") + extra}
            )
        return self._runner.run(
            effective,
            strategy,
            repeat_index=repeat_index,
            config_hash="multiagent",
            run_id=run_id,
        )


class CriticRole:
    """评审者：只看 patch + 测试报告，输出 approve/revise/reject。失败时保守拒绝。"""

    SYSTEM = (
        "You are the Critic in a multi-agent bug-fixing team. "
        "Judge whether the patch is a correct, minimal fix based ONLY on the patch text "
        "and the test report shown. You are NOT given the ground-truth answer. "
        "Reply with ONE JSON object only: "
        '{"decision": "approve|revise|reject", "confidence": 0.0-1.0, '
        '"reasons": [str], "suggestions": [str]}. '
        "approve only if tests pass and the change is minimal and on-target."
    )

    def __init__(self, llm: LLMClient) -> None:
        self._llm = llm

    def review(self, request: ReviewRequest) -> CriticVerdict:
        user = (
            f"Problem: {request.problem_id} ({request.strategy})\n"
            f"Tests passed: {request.test_passed}\n"
            f"Error category: {request.error_category}\n"
            f"Steps used: {request.steps_used}, tokens: {request.tokens}\n"
            f"Changed files: {', '.join(request.changed_files) or 'none'}\n"
            f"Patch:\n{request.patch_text[:3000] or '(no patch)'}\n"
            f"Test report:\n{request.test_summary[:1500] or '(none)'}"
        )
        messages = [
            ChatMessage(role="system", content=self.SYSTEM),
            ChatMessage(role="user", content=user),
        ]
        try:
            response = self._llm.complete(messages, json_mode=True)
            data = _extract_json(response.text)
            decision = str(data.get("decision", "reject"))
            if decision not in {"approve", "revise", "reject"}:
                decision = "reject"
            return CriticVerdict(
                decision=decision,  # type: ignore[arg-type]
                confidence=float(data.get("confidence", 0.0)),
                reasons=[str(r) for r in data.get("reasons", [])][:6],
                suggestions=[str(s) for s in data.get("suggestions", [])][:6],
                tokens=response.total_tokens,
            )
        except (LLMError, ValueError, TypeError, json.JSONDecodeError):
            return CriticVerdict(
                decision="reject",
                confidence=0.0,
                reasons=["critic unavailable; conservative reject"],
            )

    @staticmethod
    def from_trace(problem_id: str, strategy: str, trace: RunTrace) -> ReviewRequest:
        """从 trace 构造评审输入——刻意只取 patch 和测试结果，不取 gold。"""
        final = trace.attempts[-1] if trace.attempts else None
        report = final.test_report if final else None
        summary = ""
        if report is not None:
            summary = (
                f"passed={report.passed} failed={report.failed} errors={report.errors} "
                f"returncode={report.returncode}\n{report.output_tail[:1200]}"
            )
        return ReviewRequest(
            problem_id=problem_id,
            strategy=str(strategy),
            patch_text=trace.final_patch,
            changed_files=final.changed_files if final else [],
            test_passed=trace.passed,
            test_summary=summary,
            error_category=trace.error_category.value,
            steps_used=trace.total_steps,
            tokens=trace.total_tokens,
        )
