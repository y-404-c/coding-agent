from __future__ import annotations

from fastapi.testclient import TestClient

from codingagent.api.app import create_app
from codingagent.jobs import JobExecutor, MemoryJobStore


def _client(settings, tmp_path) -> TestClient:
    local = settings.model_copy(deep=True)
    local.eval.db_path = tmp_path / "api-jobs.db"
    return TestClient(create_app(local))


def test_health_reports_job_backend(settings, tmp_path):
    client = _client(settings, tmp_path)
    body = client.get("/healthz").json()
    assert body["status"] == "ok"
    assert body["job_backend"] in ("memory", "redis")


def test_submit_poll_and_list_jobs(settings, tmp_path, monkeypatch):
    client = _client(settings, tmp_path)
    container = client.app.state.container

    # 用假执行器替换真实 Agent，避免测试里调用模型
    store = MemoryJobStore()
    calls: list[tuple[str, str, int]] = []

    def fake_runner(problem_id: str, strategy: str, repeat_index: int) -> dict:
        calls.append((problem_id, strategy, repeat_index))
        return {"problem_id": problem_id, "passed": True}

    container.job_store = store
    container._executor = JobExecutor(runner=fake_runner, store=store, max_workers=1)

    response = client.post(
        "/jobs", json={"problem_id": "bitcount", "strategy": "S2", "repeat_index": 0}
    )
    assert response.status_code == 202
    accepted = response.json()
    assert accepted["status"] == "queued"
    assert accepted["poll_url"].startswith("/jobs/")

    job_id = accepted["job_id"]
    for _ in range(100):
        detail = client.get(f"/jobs/{job_id}").json()
        if detail["status"] in ("succeeded", "failed"):
            break
        import time

        time.sleep(0.02)

    assert detail["status"] == "succeeded"
    assert detail["result"]["passed"] is True
    assert calls == [("bitcount", "S2", 0)]

    listing = client.get("/jobs").json()
    assert any(item["job_id"] == job_id for item in listing)
    assert "result" not in listing[0]  # 列表不返回完整 trace

    container._executor.shutdown()


def test_submit_unknown_problem_returns_404(settings, tmp_path):
    client = _client(settings, tmp_path)
    response = client.post("/jobs", json={"problem_id": "nope", "strategy": "S2"})
    assert response.status_code == 404


def test_get_missing_job_returns_404(settings, tmp_path):
    client = _client(settings, tmp_path)
    assert client.get("/jobs/does-not-exist").status_code == 404


def test_failed_job_exposes_error(settings, tmp_path, monkeypatch):
    client = _client(settings, tmp_path)
    container = client.app.state.container
    store = MemoryJobStore()

    def broken(problem_id: str, strategy: str, repeat_index: int) -> dict:
        raise ValueError("boom")

    container.job_store = store
    container._executor = JobExecutor(runner=broken, store=store, max_workers=1)

    job_id = client.post(
        "/jobs", json={"problem_id": "bitcount", "strategy": "S2"}
    ).json()["job_id"]

    for _ in range(100):
        detail = client.get(f"/jobs/{job_id}").json()
        if detail["status"] in ("succeeded", "failed"):
            break
        import time

        time.sleep(0.02)

    assert detail["status"] == "failed"
    assert "boom" in detail["error"]
    container._executor.shutdown()
