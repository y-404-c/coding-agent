from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request

from codingagent.api.schemas import (
    CollabRequest,
    CollabResponse,
    HealthResponse,
    JobAccepted,
    JobSummary,
    ProblemDetail,
    ProblemSummary,
    RunRequest,
    RunSummary,
)
from codingagent.domain.enums import Strategy
from codingagent.domain.models import RunTrace
from codingagent.eval.metrics import compute_metrics

router = APIRouter()


def _container(request: Request):
    return request.app.state.container


def _summary(trace: RunTrace) -> RunSummary:
    return RunSummary(
        run_id=trace.run_id,
        strategy=trace.strategy.value,
        problem_id=trace.problem_id,
        passed=trace.passed,
        error_category=trace.error_category.value,
        total_tokens=trace.total_tokens,
        total_steps=trace.total_steps,
        attempts=len(trace.attempts),
        stop_reason=str(trace.meta.get("final_stop_reason", "")),
    )


@router.get("/healthz", response_model=HealthResponse)
def health(request: Request) -> HealthResponse:
    container = _container(request)
    counts = container.repository.counts()
    return HealthResponse(
        status="ok",
        model=container.settings.llm.model,
        dataset_problems=len(container.problems),
        runs_total=counts["total"],
        job_backend=container.job_store.backend,
    )


@router.get("/problems", response_model=list[ProblemSummary])
def list_problems(request: Request) -> list[ProblemSummary]:
    container = _container(request)
    return [
        ProblemSummary(
            problem_id=problem.problem_id,
            function_name=problem.function_name,
            entry_path=problem.entry_path,
            line_count=problem.line_count,
            description=problem.description,
        )
        for problem in container.problems
    ]


@router.get("/problems/{problem_id}", response_model=ProblemDetail)
def get_problem(problem_id: str, request: Request) -> ProblemDetail:
    container = _container(request)
    try:
        problem = container.problem(problem_id)
    except Exception as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return ProblemDetail(
        problem_id=problem.problem_id,
        function_name=problem.function_name,
        entry_path=problem.entry_path,
        line_count=problem.line_count,
        description=problem.description,
        buggy_code=problem.buggy_code,
        test_code=problem.test_code,
    )


@router.post("/runs")
def create_run(payload: RunRequest, request: Request) -> dict:
    container = _container(request)
    try:
        trace = container.run(payload.problem_id, Strategy(payload.strategy), payload.repeat_index)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return trace.model_dump(mode="json")


@router.get("/runs")
def list_runs(
    request: Request, strategy: str | None = None, limit: int = 20
) -> list[RunSummary]:
    container = _container(request)
    traces = container.repository.list_traces(strategy=strategy, limit=limit)
    return [_summary(trace) for trace in traces]


@router.get("/runs/{run_id}")
def get_run(run_id: str, request: Request) -> dict:
    container = _container(request)
    trace = container.repository.get(run_id)
    if trace is None:
        raise HTTPException(status_code=404, detail="run 不存在")
    return trace.model_dump(mode="json")


@router.get("/metrics")
def metrics(request: Request, strategy: str | None = None) -> dict:
    container = _container(request)
    traces = container.repository.list_traces(strategy=strategy)
    computed = compute_metrics(traces)
    return {
        name: {
            "runs": item.runs,
            "pass_at_1": item.pass_at_1,
            "pass_at_2": item.pass_at_2,
            "avg_tokens": item.avg_tokens,
            "avg_steps": item.avg_steps,
            "localization_top1": item.localization_top1,
            "localization_top3": item.localization_top3,
            "failure_distribution": item.failure_distribution,
        }
        for name, item in computed.items()
    }


# --------------------------------------------------------------------- multi-agent collaboration
def _collab_summary(trace, cached: bool = False) -> CollabResponse:
    return CollabResponse(
        trace_id=trace.trace_id,
        problem_id=trace.problem_id,
        strategy=trace.strategy,
        approved=trace.approved,
        final_decision=trace.final_decision,
        rounds=len(trace.rounds),
        reviews=len(trace.reviews),
        total_tokens=trace.total_tokens,
        dead_letter=trace.dead_letter,
        cached=cached,
    )


@router.post("/collab", response_model=CollabResponse)
def collaborate(payload: CollabRequest, request: Request) -> CollabResponse:
    """多 Agent 协作修复：Planner → Executor → Critic 条件边回环。

    同 (题目, 策略) 重入返回缓存结果（幂等），不重复消耗模型 token。
    """
    container = _container(request)
    known = {p.problem_id for p in container.problems}
    if payload.problem_id not in known:
        raise HTTPException(status_code=404, detail=f"未知题目: {payload.problem_id}")
    was_cached = container.orchestrator.cached(payload.problem_id, payload.strategy) is not None
    trace = container.orchestrator.run(container.problem(payload.problem_id), payload.strategy)
    return _collab_summary(trace, cached=was_cached)


# --------------------------------------------------------------------------- async jobs
@router.post("/jobs", response_model=JobAccepted, status_code=202)
def submit_job(payload: RunRequest, request: Request) -> JobAccepted:
    """提交异步任务，立即返回 job_id；长任务在后台线程池执行。"""

    container = _container(request)
    known = {problem.problem_id for problem in container.problems}
    if payload.problem_id not in known:
        raise HTTPException(status_code=404, detail=f"未知题目: {payload.problem_id}")
    job = container.executor.submit(
        payload.problem_id, payload.strategy.value, payload.repeat_index
    )
    return JobAccepted(
        job_id=job.job_id,
        status=job.status.value,
        poll_url=f"/jobs/{job.job_id}",
    )


@router.get("/jobs", response_model=list[JobSummary])
def list_jobs(request: Request, limit: int = 50) -> list[JobSummary]:
    container = _container(request)
    return [JobSummary(**job.summary()) for job in container.job_store.list(limit=limit)]


@router.get("/jobs/{job_id}")
def get_job(job_id: str, request: Request) -> dict:
    """轮询任务状态；终态时 result 字段带完整 trace。"""

    container = _container(request)
    job = container.job_store.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="job 不存在")
    payload = job.summary()
    if job.status.terminal:
        payload["result"] = job.result
    return payload
