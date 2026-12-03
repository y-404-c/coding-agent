"""多 Agent 协作 API 测试：验证 /collab 路由与幂等缓存，不调真实模型。"""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi.testclient import TestClient

from codingagent.api.app import create_app
from codingagent.api.deps import Container
from codingagent.domain.enums import Strategy
from codingagent.domain.models import Problem, RunTrace
from codingagent.llm.scripted import ScriptedLLMClient
from codingagent.multiagent import CriticRole, ExecutorRole, MultiAgentOrchestrator, PlannerRole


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


def _client(monkeypatch) -> TestClient:
    """构造一个把 orchestrator 换成脚本化版本的 app，避免真实模型调用。"""
    app = create_app()

    class FakeRunner:
        def run(self, problem, strategy, **kw):
            return RunTrace(
                run_id="fake",
                strategy=Strategy(str(strategy)),
                problem_id=problem.problem_id,
                passed=True,
                total_tokens=50,
                total_steps=3,
                started_at=datetime.now(timezone.utc),
            )

    scripted = ScriptedLLMClient(
        [
            '{"hypothesis":"h","steps":["fix"]}',
            '{"decision":"approve","confidence":0.9,"reasons":["ok"]}',
        ]
    )
    orchestrator = MultiAgentOrchestrator(
        planner=PlannerRole(scripted),
        executor=ExecutorRole(FakeRunner()),
        critic=CriticRole(scripted),
    )
    app.state.container._orchestrator = orchestrator
    return TestClient(app)


def test_collab_endpoint_and_idempotency(monkeypatch):
    client = _client(monkeypatch)
    # 让 container.problem 返回自造题，不依赖数据集文件
    container: Container = client.app.state.container
    container.problem = lambda pid: _problem(pid)  # type: ignore[method-assign]
    container.problems = [_problem()]

    r1 = client.post("/collab", json={"problem_id": "bitcount", "strategy": "S2"})
    assert r1.status_code == 200
    body = r1.json()
    assert body["problem_id"] == "bitcount"
    assert body["approved"] is True
    assert body["final_decision"] == "approve"
    assert body["rounds"] == 1
    assert body["cached"] is False

    r2 = client.post("/collab", json={"problem_id": "bitcount", "strategy": "S2"})
    assert r2.status_code == 200
    assert r2.json()["cached"] is True
    assert r2.json()["trace_id"] == body["trace_id"]


def test_collab_unknown_problem(monkeypatch):
    client = _client(monkeypatch)
    container: Container = client.app.state.container
    container.problems = [_problem()]
    r = client.post("/collab", json={"problem_id": "nope", "strategy": "S2"})
    assert r.status_code == 404
