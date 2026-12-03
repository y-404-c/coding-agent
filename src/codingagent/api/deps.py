from __future__ import annotations

from dataclasses import dataclass, field

from codingagent.agent.loop import AgentRunner
from codingagent.config import Settings
from codingagent.context import build_context_builder
from codingagent.context.base import ContextBuilder
from codingagent.dataset import QuixBugsDataset
from codingagent.domain.enums import Strategy
from codingagent.domain.models import Problem, RunTrace
from codingagent.jobs import JobExecutor, JobStore, MemoryJobStore, build_job_store
from codingagent.llm import LLMClient, build_llm
from codingagent.multiagent import (
    CriticRole,
    ExecutorRole,
    MultiAgentOrchestrator,
    PlannerRole,
)
from codingagent.storage import TraceRepository
from codingagent.tools import ToolRegistry, build_default_registry


@dataclass
class Container:
    """进程级依赖容器：数据集、LLM、策略构造器只初始化一次。"""

    settings: Settings
    dataset: QuixBugsDataset
    repository: TraceRepository
    tools: ToolRegistry
    support_files: dict[str, str]
    problems: list[Problem]
    job_store: JobStore = field(default_factory=MemoryJobStore)
    builders: dict[Strategy, ContextBuilder] = field(default_factory=dict)
    _llm: LLMClient | None = None
    _executor: JobExecutor | None = None
    _orchestrator: MultiAgentOrchestrator | None = None

    @classmethod
    def build(cls, settings: Settings) -> Container:
        dataset = QuixBugsDataset(
            settings.dataset.root,
            source_url=settings.dataset.source_url,
            auto_fetch=settings.dataset.auto_fetch,
        )
        problems = dataset.load_all()
        return cls(
            settings=settings,
            dataset=dataset,
            repository=TraceRepository(settings.eval.db_path),
            tools=build_default_registry(),
            support_files=dataset.support_files(),
            problems=problems,
            job_store=build_job_store(settings.redis),
        )

    @property
    def llm(self) -> LLMClient:
        if self._llm is None:
            self._llm = build_llm(self.settings.llm)
        return self._llm

    @property
    def executor(self) -> JobExecutor:
        if self._executor is None:
            self._executor = JobExecutor(
                runner=self._run_job,
                store=self.job_store,
                max_workers=2,
            )
        return self._executor

    @property
    def orchestrator(self) -> MultiAgentOrchestrator:
        """多 Agent 协作编排器：Planner/Executor/Critic 复用同一 LLM 与 Runner。"""
        if self._orchestrator is None:
            planner = PlannerRole(self.llm)
            critic = CriticRole(self.llm)
            # Executor 每次 execute 时构造一个绑定本 Container 依赖的 AgentRunner，
            # 复用既有 ReAct 循环，不重写执行逻辑。
            container = self

            class _BoundRunner:
                def run(self, problem, strategy, **kw):  # type: ignore[no-untyped-def]
                    runner = AgentRunner(
                        llm=container.llm,
                        settings=container.settings,
                        builder=container.builder(Strategy(str(strategy))),
                        tools=container.tools,
                        support_files=container.support_files,
                    )
                    return runner.run(problem, strategy, **kw)

            self._orchestrator = MultiAgentOrchestrator(
                planner=planner,
                executor=ExecutorRole(_BoundRunner()),
                critic=critic,
            )
        return self._orchestrator

    def _run_job(self, problem_id: str, strategy: str, repeat_index: int) -> dict:
        """后台线程入口：复用同步 run，把 trace 序列化成任务结果。"""

        trace = self.run(problem_id, Strategy(strategy), repeat_index)
        return trace.model_dump(mode="json")

    def builder(self, strategy: Strategy) -> ContextBuilder:
        if strategy not in self.builders:
            self.builders[strategy] = build_context_builder(strategy, self.problems)
        return self.builders[strategy]

    def problem(self, problem_id: str) -> Problem:
        return self.dataset.load(problem_id)

    def run(self, problem_id: str, strategy: Strategy, repeat_index: int = 0) -> RunTrace:
        runner = AgentRunner(
            llm=self.llm,
            settings=self.settings,
            builder=self.builder(strategy),
            tools=self.tools,
            support_files=self.support_files,
        )
        trace = runner.run(
            self.problem(problem_id),
            strategy,
            repeat_index=repeat_index,
            config_hash="api",
        )
        self.repository.save(trace)
        return trace
