"""多 Agent 协作层测试。全部离线（ScriptedLLM + FakeRunner），不调真实模型。"""

from __future__ import annotations

import concurrent.futures
import threading
import time

import pytest

from codingagent.domain.enums import Strategy
from codingagent.domain.models import Problem, RunTrace
from codingagent.llm.scripted import ScriptedLLMClient
from codingagent.multiagent import (
    Blackboard,
    BlackboardConflict,
    CriticRole,
    ExecutorRole,
    MultiAgentOrchestrator,
    OrchestratorSettings,
    PlannerRole,
    ReviewRequest,
)
from codingagent.multiagent.roles import _extract_json


def _problem(problem_id: str = "bitcount") -> Problem:
    return Problem(
        problem_id=problem_id,
        function_name="bitcount",
        entry_path="python_programs/bitcount.py",
        test_path="tests/test_bitcount.py",
        buggy_code="def bitcount(n):\n    return n\n",
        correct_code="def bitcount(n):\n    return n.bit_count()\n",
        test_code="def test_bitcount(): assert bitcount(7) == 3\n",
        description="count set bits",
    )


def _plan_json(hypothesis: str = "h", steps: list[str] | None = None) -> str:
    steps = steps or ["fix"]
    return (
        '{"hypothesis":"' + hypothesis + '","steps":["' + '","'.join(steps)
        + '"],"focus_symbols":["f"],"risk_notes":"low"}'
    )


def _verdict_json(decision: str, confidence: float, suggestions: list[str] | None = None) -> str:
    suggestions = suggestions or []
    return (
        '{"decision":"' + decision + '","confidence":' + str(confidence)
        + ',"reasons":["r"],"suggestions":["' + '","'.join(suggestions) + '"]}'
    )


def _trace(problem_id: str, passed: bool, tokens: int = 100) -> RunTrace:
    from datetime import datetime, timezone

    return RunTrace(
        run_id=f"r-{problem_id}-{passed}",
        strategy=Strategy.S2,
        problem_id=problem_id,
        passed=passed,
        total_tokens=tokens,
        total_steps=5,
        started_at=datetime.now(timezone.utc),
    )


class FakeRunner:
    """只实现 run(problem, strategy, **kw) -> RunTrace，模拟 AgentRunner。"""

    def __init__(self, passed: bool = True, delay: float = 0.0) -> None:
        self.passed = passed
        self.delay = delay
        self.seen_descriptions: list[str] = []
        self.calls = 0
        self._lock = threading.Lock()

    def run(self, problem: Problem, strategy: Strategy, **kw) -> RunTrace:
        self.seen_descriptions.append(problem.description or "")
        with self._lock:
            self.calls += 1
            call_no = self.calls
        if self.delay:
            time.sleep(self.delay)
        return _trace(problem.problem_id, self.passed, tokens=100 + call_no)


# ------------------------------------------------------------------ JSON 抽取
def test_extract_json_handles_fence_and_plain():
    assert _extract_json('```json\n{"a": 1}\n```') == {"a": 1}
    assert _extract_json('prefix {"a": 1, "b": [2]} suffix') == {"a": 1, "b": [2]}
    with pytest.raises(ValueError):
        _extract_json("no json here")


# ------------------------------------------------------------------ Planner
def test_planner_parses_and_degrades():
    good = ScriptedLLMClient([_plan_json("off-by-one", ["read", "fix", "test"])])
    plan = PlannerRole(good).plan(_problem())
    assert plan.hypothesis == "off-by-one"
    assert plan.steps == ["read", "fix", "test"]
    assert plan.focus_symbols == ["f"]

    bad = ScriptedLLMClient(["not json at all"])
    fallback = PlannerRole(bad).plan(_problem())
    assert "fall back" in fallback.hypothesis
    assert len(fallback.steps) >= 2

    # 关键：Planner 的 prompt 不含 correct_code，杜绝偷看答案
    prompt = "".join(m.content for m in good.calls[0])
    assert "return n.bit_count()" not in prompt


# ------------------------------------------------------------------ Critic
def test_critic_parses_degrades_and_ignores_gold():
    good = ScriptedLLMClient([_verdict_json("approve", 0.9)])
    verdict = CriticRole(good).review(
        ReviewRequest(
            problem_id="bitcount", strategy="S2", patch_text="- old\n+ new", test_passed=True
        )
    )
    assert verdict.approved
    assert verdict.confidence == 0.9

    bad = ScriptedLLMClient(["garbage"])
    assert CriticRole(bad).review(ReviewRequest(problem_id="x", strategy="S2")).decision == "reject"

    prompt = "".join(m.content for m in good.calls[0])
    assert "return n.bit_count()" not in prompt  # gold 不进评审输入


# ------------------------------------------------------------------ Blackboard CAS
def test_blackboard_cas_and_append_only():
    bb = Blackboard("t1")
    m1 = bb.write("planner", expected_version=0, plan="p")
    assert bb.version == 1 and m1.seq == 1

    with pytest.raises(BlackboardConflict):
        bb.write("executor", expected_version=0, passed=True)  # 过期版本

    m2 = bb.write("executor", expected_version=1, passed=True)
    assert m2.seq == 2 and bb.version == 2
    assert [m.seq for m in bb.messages] == [1, 2]
    # 外部改副本不影响内部
    bb.messages.clear()
    assert len(bb.messages) == 2


def test_blackboard_concurrent_writes_detected():
    bb = Blackboard("t2")
    errors: list[str] = []

    def worker(i: int) -> None:
        try:
            bb.write("executor", expected_version=0, idx=i)
        except BlackboardConflict:
            errors.append("conflict")

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(worker, range(8)))
    assert len(errors) >= 1  # 至少一个并发写被 CAS 拦下
    assert bb.version == 1  # 只有一个写成功


# ------------------------------------------------------------------ Executor 注入
def test_executor_injects_hints_into_prompt():
    fake = FakeRunner(passed=True)
    plan = PlannerRole(ScriptedLLMClient(['{"hypothesis":"h","steps":["s1"]}'])).plan(_problem())
    ExecutorRole(fake).execute(
        _problem(), Strategy.S2, plan=plan, feedback_text="critic says revise"
    )
    desc = fake.seen_descriptions[0]
    assert "[Planner]" in desc and "[Critic]" in desc
    assert "collaboration hints" in desc.lower()


# ------------------------------------------------------------------ Orchestrator
def _orchestrator(planner_llm, critic_llm, runner, *, settings=None):
    return MultiAgentOrchestrator(
        planner=PlannerRole(planner_llm),
        executor=ExecutorRole(runner),
        critic=CriticRole(critic_llm),
        settings=settings,
    )


def test_orchestrator_approve_path():
    orch = _orchestrator(
        ScriptedLLMClient(['{"hypothesis":"h","steps":["fix"]}']),
        ScriptedLLMClient(['{"decision":"approve","confidence":0.9,"reasons":["ok"]}']),
        FakeRunner(passed=True),
    )
    trace = orch.run(_problem(), Strategy.S2)
    assert trace.approved
    assert trace.final_decision == "approve"
    assert len(trace.rounds) == 1
    assert not trace.dead_letter
    assert trace.messages and trace.total_tokens > 0
    assert trace.meta["rounds_executed"] == 1


def test_orchestrator_revise_loop_then_approve():
    fake = FakeRunner(passed=True)
    orch = _orchestrator(
        ScriptedLLMClient(['{"hypothesis":"h","steps":["fix"]}']),
        ScriptedLLMClient([
            _verdict_json("revise", 0.4, ["tighten fix"]),
            _verdict_json("approve", 0.9),
        ]),
        fake,
        settings=OrchestratorSettings(max_rounds=2),
    )
    trace = orch.run(_problem(), Strategy.S2)
    assert len(trace.rounds) == 2
    assert trace.approved
    # 第二轮 Executor 应收到 Critic 的 revise 建议（注入到题面 description）
    assert len(fake.seen_descriptions) == 2
    assert "[Critic]" in fake.seen_descriptions[1]
    assert "tighten fix" in fake.seen_descriptions[1]


def test_orchestrator_idempotency():
    fake = FakeRunner(passed=True)
    orch = _orchestrator(
        ScriptedLLMClient(['{"hypothesis":"h","steps":["fix"]}']),
        ScriptedLLMClient(['{"decision":"approve","confidence":0.9}']),
        fake,
    )
    t1 = orch.run(_problem(), Strategy.S2)
    t2 = orch.run(_problem(), Strategy.S2)
    assert t1.trace_id == t2.trace_id
    assert fake.calls == 1  # 第二次没再跑 Agent


def test_orchestrator_dead_letter_on_critic_false_positive():
    """Critic approve 但官方测试没过 → 必须落死信，不能当成功。"""
    orch = _orchestrator(
        ScriptedLLMClient(['{"hypothesis":"h","steps":["fix"]}']),
        ScriptedLLMClient(['{"decision":"approve","confidence":0.95,"reasons":["looks fine"]}']),
        FakeRunner(passed=False),
    )
    trace = orch.run(_problem(), Strategy.S2)
    assert trace.dead_letter
    assert not trace.approved
    assert "did not pass" in trace.dead_letter_reason
    assert len(orch.dead_letters) == 1


def test_orchestrator_token_budget_stops():
    orch = _orchestrator(
        ScriptedLLMClient(['{"hypothesis":"h","steps":["fix"]}']),
        ScriptedLLMClient(['{"decision":"revise","confidence":0.3}']),
        FakeRunner(passed=True),
        settings=OrchestratorSettings(max_rounds=5, token_budget=1),
    )
    trace = orch.run(_problem(), Strategy.S2)
    assert trace.meta["stop_reason"] == "token_budget"
    assert len(trace.rounds) == 0


def test_orchestrator_concurrency_limited():
    """信号量限制同时进入协作的任务数。"""
    active = 0
    peak = 0
    lock = threading.Lock()

    class SlowRunner(FakeRunner):
        def run(self, problem, strategy, **kw):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            try:
                time.sleep(0.05)
                return _trace(problem.problem_id, True)
            finally:
                with lock:
                    active -= 1

    orch = _orchestrator(
        ScriptedLLMClient(['{"hypothesis":"h","steps":["fix"]}'] * 6),
        ScriptedLLMClient(['{"decision":"approve","confidence":0.9}'] * 6),
        SlowRunner(),
        settings=OrchestratorSettings(max_concurrency=2),
    )
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        futures = [pool.submit(orch.run, _problem(f"p{i}"), Strategy.S2) for i in range(6)]
        list(futures)
    assert peak <= 2
