from __future__ import annotations

import threading
from abc import ABC, abstractmethod

from codingagent.config import RedisSettings

from .models import JobRecord


class JobStore(ABC):
    """任务状态存储抽象。Redis 与内存实现共享同一套接口。"""

    @abstractmethod
    def save(self, job: JobRecord) -> None:
        """新建或覆盖一个任务。"""

    @abstractmethod
    def get(self, job_id: str) -> JobRecord | None:
        """按 id 读取任务。"""

    @abstractmethod
    def list(self, limit: int = 50) -> list[JobRecord]:
        """按创建时间倒序列出任务。"""

    @property
    @abstractmethod
    def backend(self) -> str:
        """后端标识，供 /healthz 暴露。"""


class MemoryJobStore(JobStore):
    """进程内存储：单实例足够，进程重启后任务丢失，适合测试与本地开发。"""

    def __init__(self) -> None:
        self._jobs: dict[str, JobRecord] = {}
        self._seq: dict[str, int] = {}
        self._counter = 0
        self._lock = threading.RLock()

    def save(self, job: JobRecord) -> None:
        with self._lock:
            if job.job_id not in self._jobs:
                self._counter += 1
                self._seq[job.job_id] = self._counter
            self._jobs[job.job_id] = job

    def get(self, job_id: str) -> JobRecord | None:
        with self._lock:
            job = self._jobs.get(job_id)
            return job.model_copy(deep=True) if job else None

    def list(self, limit: int = 50) -> list[JobRecord]:
        with self._lock:
            # 同微秒创建时按插入序倒序，保证排序稳定。
            jobs = sorted(
                self._jobs.values(),
                key=lambda j: (j.created_at, self._seq[j.job_id]),
                reverse=True,
            )
            return [job.model_copy(deep=True) for job in jobs[:limit]]

    @property
    def backend(self) -> str:
        return "memory"


class RedisJobStore(JobStore):
    """Redis 存储：JSON 值 + TTL，跨进程可查，重启容器不丢在途任务状态。"""

    def __init__(self, redis_client, settings: RedisSettings) -> None:
        self._client = redis_client
        self._prefix = settings.job_prefix
        self._ttl = settings.job_ttl_s

    def _key(self, job_id: str) -> str:
        return f"{self._prefix}{job_id}"

    def save(self, job: JobRecord) -> None:
        self._client.setex(
            self._key(job.job_id), self._ttl, job.model_dump_json()
        )

    def get(self, job_id: str) -> JobRecord | None:
        raw = self._client.get(self._key(job_id))
        if raw is None:
            return None
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        return JobRecord.model_validate_json(raw)

    def list(self, limit: int = 50) -> list[JobRecord]:
        pattern = f"{self._prefix}*"
        keys = self._client.keys(pattern)
        if not keys:
            return []
        values = self._client.mget(keys)
        jobs: list[JobRecord] = []
        for raw in values:
            if raw is None:
                continue
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8")
            try:
                jobs.append(JobRecord.model_validate_json(raw))
            except Exception:
                # 一个损坏的 key 不能让整个列表接口 500
                continue
        jobs.sort(key=lambda j: j.created_at, reverse=True)
        return jobs[:limit]

    @property
    def backend(self) -> str:
        return "redis"


def build_job_store(settings: RedisSettings) -> JobStore:
    """探测 Redis：连得上用它，连不上静默降级到内存，保证离线可跑。"""

    try:
        import redis  # type: ignore[import-not-found]
    except ImportError:
        return MemoryJobStore()

    try:
        client = redis.Redis.from_url(
            settings.url,
            socket_connect_timeout=settings.connect_timeout_s,
            socket_timeout=settings.connect_timeout_s,
            decode_responses=False,
        )
        client.ping()
    except Exception:
        return MemoryJobStore()

    return RedisJobStore(client, settings)
