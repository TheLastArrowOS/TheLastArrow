"""Plain-Python orchestration driven by the existing state machine."""

from __future__ import annotations

from dataclasses import dataclass
import os
import time
from typing import Callable
from uuid import UUID

from .agents import AgentEscalation, MockLLM, TypedAgentRunner, load_prompt
from .enums import (
    FailureKind,
    GuardianStatus,
    RunStatus,
)
from .guardian_rules import deterministic_guardian_rules
from .models import (
    GrowthOutput,
    GuardianJudgment,
    GuardianReport,
    ProductionOutput,
    ResearchBrief,
    build_claims,
)
from .repository import TheLastArrowRepository
from .state_machine import (
    MAX_GUARDIAN_LOOPS,
    backoff_seconds,
    guardian_target,
    should_retry,
)
from .tools import ResearchTools


KILL_SWITCH_ENV = "THELASTARROW_KILL_SWITCH"


class KillSwitchActive(RuntimeError):
    pass


class OrchestratorStopped(RuntimeError):
    pass


@dataclass(frozen=True)
class OrchestratorEvent:
    run_id: UUID
    event: str
    detail: str = ""


class TheLastArrowOrchestrator:
    def __init__(
        self,
        repository: TheLastArrowRepository,
        *,
        llm_adapter: Callable | None = None,
        search_tool: Callable[[str], list[str]] | None = None,
        fetch_tool: Callable[[str], str] | None = None,
    ):
        self.repository = repository
        self.llm_adapter = llm_adapter or MockLLM()
        self.runner = TypedAgentRunner(self.llm_adapter)
        self.search_tool = search_tool or (lambda query: [])
        self.fetch_tool = fetch_tool
        self.events: list[OrchestratorEvent] = []

    def kill_switch_active(self) -> bool:
        return os.getenv(KILL_SWITCH_ENV, "0").strip().lower() in {"1", "true", "yes", "on"}

    def set_kill_switch(self, active: bool) -> None:
        os.environ[KILL_SWITCH_ENV] = "1" if active else "0"

    def _pause_if_killed(self, run_id: UUID) -> None:
        if self.kill_switch_active():
            self.events.append(OrchestratorEvent(run_id, "kill_switch", "scheduler paused"))
            raise KillSwitchActive("TheLastArrow kill switch is active")

    def transition(self, run_id: UUID, target: RunStatus, error: str | None = None) -> dict:
        self._pause_if_killed(run_id)
        result = self.repository.transition_run(run_id, target, error=error)
        self.events.append(OrchestratorEvent(run_id, "transition", f"->{target.value}"))
        return result

    def escalate_tool_failure(
        self,
        run_id: UUID,
        failure: Exception,
        *,
        retries_used: int = 0,
    ) -> bool:
        if should_retry(FailureKind.TOOL_ERROR, retries_used):
            attempt = retries_used + 1
            time.sleep(backoff_seconds(attempt))
            self.events.append(
                OrchestratorEvent(run_id, "retry", f"tool_error attempt={attempt}")
            )
            return True
        self.transition(run_id, RunStatus.ESCALATED, error=str(failure))
        return False

    def guardian_route(
        self,
        run_id: UUID,
        report: GuardianReport,
        guardian_loops: int,
    ) -> RunStatus:
        blocking_routes = {issue.route_to for issue in report.blocking_issues}
        target = guardian_target(report.status, blocking_routes, guardian_loops)
        self.events.append(
            OrchestratorEvent(
                run_id,
                "guardian_route",
                f"{report.status.value}->{target.value}",
            )
        )
        return target

    def run_mock(
        self,
        run_id: UUID,
        topic: str = "AI data-center demand",
    ) -> dict:
        """Execute the mock happy path through the state-machine stages."""
        self._pause_if_killed(run_id)
        tools = ResearchTools(
            search=self.search_tool,
            fetch_text=self.fetch_tool,
        )
        if self.fetch_tool is None:
            raise OrchestratorStopped("no mock fetch tool configured")

        self.transition(run_id, RunStatus.RESEARCH)
        self.transition(run_id, RunStatus.DEEP_RESEARCH)

        research_draft, research_traces = self.runner.run(
            RunStatus.DEEP_RESEARCH,
            load_prompt("research"),
            {"topic": topic},
            "mock/research-v1",
            "v1",
        )
        fetch = tools.fetch("https://www.nasa.gov/report")
        claims = build_claims(research_draft.claims, tools.fetch_log)

        brief = ResearchBrief(
            run_id=run_id,
            topic=topic,
            summary=research_draft.summary,
            recommended_angle=research_draft.recommended_angle,
            open_questions=research_draft.open_questions,
            claims=claims,
        )

        self.transition(run_id, RunStatus.PRODUCTION)
        production, production_traces = self.runner.run(
            RunStatus.PRODUCTION,
            load_prompt("production"),
            {"research_brief": brief.model_dump(mode="json")},
            "mock/production-v1",
            "v1",
        )

        self.transition(run_id, RunStatus.GROWTH)
        growth, growth_traces = self.runner.run(
            RunStatus.GROWTH,
            load_prompt("growth"),
            {
                "research_brief": brief.model_dump(mode="json"),
                "production": production.model_dump(mode="json"),
            },
            "mock/growth-v1",
            "v1",
        )

        self.transition(run_id, RunStatus.GUARDIAN)
        guardian, guardian_traces = self.runner.run(
            RunStatus.GUARDIAN,
            load_prompt("guardian"),
            {
                "production": production.model_dump(mode="json"),
                "growth": growth.model_dump(mode="json"),
                "claim_ids": sorted(brief.claim_index()),
            },
            "mock/guardian-v1",
            "v1",
        )

        rule_issues = deterministic_guardian_rules(production, growth, claims)
        report = GuardianReport(
            run_id=run_id,
            reviewer_model="mock/guardian-v1",
            script_revision=1,
            package_revision=1,
            rule_issues=rule_issues,
            judgment_issues=guardian.issues,
        )
        current = self.repository.get_run(run_id)
        target = self.guardian_route(run_id, report, current["guardian_loops"])
        if target == RunStatus.AWAITING_HUMAN:
            self.transition(run_id, RunStatus.AWAITING_HUMAN)

        trace_items = []
        for trace in (
            *research_traces,
            *production_traces,
            *growth_traces,
            *guardian_traces,
        ):
            trace_items.append(
                trace.model_dump()
                if hasattr(trace, "model_dump")
                else trace.__dict__.copy()
            )

        return {
            "run_id": str(run_id),
            "claims": [claim.model_dump(mode="json") for claim in claims],
            "production": production.model_dump(mode="json"),
            "growth": growth.model_dump(mode="json"),
            "guardian": report.model_dump(mode="json"),
            "target": target.value,
            "events": [
                {"event": event.event, "detail": event.detail}
                for event in self.events
                if event.run_id == run_id
            ],
            "traces": trace_items,
        }
