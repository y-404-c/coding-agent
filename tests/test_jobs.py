from __future__ import annotations

import time

from codingagent.config import RedisSettings
from codingagent.jobs import JobExecutor, JobStatus, MemoryJobStore, build_job_store
from codingagent.jobs.models import JobRecord


def test_memory_store_roundtrip():
    store = MemoryJobStore()
    job = JobRecord(job_id="j1", problem_id="bitcount", strategy="S2")
    assert store.get("j1") is None
    store.save(job)

    loaded = store.get("j1")
    assert loaded is not None
    assert loaded.problem_id == "bitcount"
    assert loaded.status is JobStatus.QUEUED

    job.status = JobStatus.SUCCEEDED
    job.result = {"passed": True}
    store.save(job)
    assert store.get("j1").status is JobStatus.SUCCEEDED  # type: ignore[union-attr]
    assert store.backend == "memory"


def test_memory_store_returns_copy():
    """存储返回深拷贝，调用方改状态不会污染队列。"""

    store = MemoryJobStore()
    store.save(JobRecord(job_id="j2", problem_id="bitcount", strategy="S2"))
    loaded = store.get("j2")
    assert loaded is not None
    loaded.status = JobStatus.FAILED
    assert store.get("j2").status is JobStatus.QUEUED  # type: ignore[union-attr]


def test_store_lists_newest_first():
    store = MemoryJobStore()
    for i in range(3):
        store.save(JobRecord(job_id=f"j{i}", problem_id="bitcount", strategy="S2"))
    assert [job.job_id for job in store.list(limit=2)] == ["j2", "j1"]


def test_executor_success_path():
    store = MemoryJobStore()

    def runner(problem_id: str, strategy: str, repeat_index: int) -> dict:
        return {"problem_id": problem_id, "strategy": strategy, "passed": True}

    executor = JobExecutor(runner=runner, store=store, max_workers=1)
    job = executor.submit("bitcount", "S2")
    assert job.status is JobStatus.QUEUED

    for _ in range(100):
        final = store.get(job.job_id)
        assert final is not None
        if final.status.terminal:
            break
        time.sleep(0.02)

    assert final.status is JobStatus.SUCCEEDED
    assert final.result == {"problem_id": "bitcount", "strategy": "S2", "passed": True}
    assert final.started_at is not None
    assert final.finished_at is not None
    assert final.worker
    executor.shutdown()


def test_executor_failure_records_error():
    store = MemoryJobStore()

    def broken(problem_id: str, strategy: str, repeat_index: int) -> dict:
        raise RuntimeError("模型调用失败")

    executor = JobExecutor(runner=broken, store=store, max_workers=1)
    job = executor.submit("bitcount", "S2")

    for _ in range(100):
        final = store.get(job.job_id)
        assert final is not None
        if final.status.terminal:
            break
        time.sleep(0.02)

    assert final.status is JobStatus.FAILED
    assert "RuntimeError" in (final.error or "")
    assert final.finished_at is not None
    executor.shutdown()


def test_redis_unreachable_falls_back_to_memory():
    """Redis 不可达时静默降级，保证离线与测试环境可用。"""

    settings = RedisSettings(
        url="redis://127.0.0.1:6399/0", connect_timeout_s=0.2
    )
    store = build_job_store(settings)
    assert isinstance(store, MemoryJobStore)
