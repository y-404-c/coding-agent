from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


class JobStatus(str, Enum):
    """任务状态机：queued -> running -> succeeded / failed。"""

    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"

    @property
    def terminal(self) -> bool:
        return self in (JobStatus.SUCCEEDED, JobStatus.FAILED)


def _now() -> datetime:
    return datetime.now(timezone.utc)


class JobRecord(BaseModel):
    """一次异步 Agent 运行的可序列化状态，落 Redis 或内存。"""

    job_id: str
    status: JobStatus = JobStatus.QUEUED
    problem_id: str
    strategy: str
    repeat_index: int = 0
    created_at: datetime = Field(default_factory=_now)
    started_at: datetime | None = None
    finished_at: datetime | None = None
    result: dict[str, Any] | None = None
    error: str | None = None
    worker: str = ""

    def summary(self) -> dict[str, Any]:
        """轮询接口返回摘要，避免把完整 trace 塞进列表。"""

        return {
            "job_id": self.job_id,
            "status": self.status.value,
            "problem_id": self.problem_id,
            "strategy": self.strategy,
            "repeat_index": self.repeat_index,
            "created_at": self.created_at.isoformat(),
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "finished_at": self.finished_at.isoformat() if self.finished_at else None,
            "error": self.error,
            "worker": self.worker,
        }
