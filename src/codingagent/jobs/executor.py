from __future__ import annotations

import socket
import threading
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from .models import JobRecord, JobStatus
from .store import JobStore

# Runner 签名：problem_id, strategy, repeat_index -> 可序列化的 trace dict
Runner = Callable[[str, str, int], dict]


class JobExecutor:
    """后台线程池跑 Agent，状态即时写回 JobStore 供轮询。

    用线程池而不是 asyncio：AgentRunner 内部是同步的沙箱子进程调用，
    asyncio.to_thread 也要落到线程池，这里直接在边界处卸载更简单。
    """

    def __init__(self, runner: Runner, store: JobStore, max_workers: int = 2) -> None:
        self._runner = runner
        self._store = store
        self._pool = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="ca-job")
        self._worker_id = f"{socket.gethostname()}-{uuid.uuid4().hex[:6]}"
        self._shutdown = threading.Lock()

    def submit(self, problem_id: str, strategy: str, repeat_index: int = 0) -> JobRecord:
        job = JobRecord(
            job_id=uuid.uuid4().hex,
            problem_id=problem_id,
            strategy=strategy,
            repeat_index=repeat_index,
        )
        self._store.save(job)
        # 先做副本再提交：后台线程原地改的是它自己那份，返回的这份保持 queued。
        returned = job.model_copy(deep=True)
        self._pool.submit(self._execute, job, problem_id, strategy, repeat_index)
        return returned

    def _execute(self, job: JobRecord, problem_id: str, strategy: str, repeat_index: int) -> None:
        job.status = JobStatus.RUNNING
        job.started_at = datetime.now(timezone.utc)
        job.worker = self._worker_id
        self._store.save(job)
        try:
            result = self._runner(problem_id, strategy, repeat_index)
            job.result = result
            job.status = JobStatus.SUCCEEDED
        except Exception as exc:  # 任务失败必须落状态，不能只打日志
            job.error = f"{type(exc).__name__}: {exc}"
            job.status = JobStatus.FAILED
        finally:
            job.finished_at = datetime.now(timezone.utc)
            self._store.save(job)

    def shutdown(self, wait: bool = True) -> None:
        with self._shutdown:
            self._pool.shutdown(wait=wait)
