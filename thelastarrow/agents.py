"""Typed agent runner and mocked/real-provider adapters."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Callable
from uuid import UUID

from pydantic import BaseModel, ValidationError

from .enums import GuardianStatus, IssueCategory, RouteTo, RunStatus, Severity, StepStatus
from .models import (
    DeepResearchDraft,
    GuardianJudgment,
    GuardianReport,
    GrowthOutput,
    Issue,
    ProductionOutput,
    ResearchBrief,
    STEP_OUTPUT_MODEL,
    TopicScanOutput,
    build_claims,
)
from .tools import ResearchTools


class AgentEscalation(RuntimeError):
    pass


LLMAdapter = Callable[[str, dict[str, Any]], dict[str, Any]]


@dataclass(frozen=True)
class AgentTrace:
    step: RunStatus
    model: str
    prompt_version: str
    attempt: int
    status: StepStatus
    output: dict[str, Any] | None
    error: str | None = None


class TypedAgentRunner:
    """Schema-validates raw model output and escalates after two invalid retries."""

    def __init__(self, adapter: LLMAdapter):
        self.adapter = adapter

    def run(
        self,
        step: RunStatus,
        prompt: str,
        input_payload: dict[str, Any],
        model: str,
        prompt_version: str,
    ) -> tuple[BaseModel, list[AgentTrace]]:
        output_model = STEP_OUTPUT_MODEL[step]
        traces: list[AgentTrace] = []
        last_error: str | None = None
        for attempt in (1, 2, 3):
            messages = dict(input_payload)
            if last_error:
                messages["_validation_retry_errors"] = last_error
            try:
                raw = self.adapter(prompt, {"model": model, "prompt_version": prompt_version, **messages})
                parsed = output_model.model_validate(raw)
            except ValidationError as exc:
                last_error = str(exc)
                traces.append(AgentTrace(
                    step=step,
                    model=model,
                    prompt_version=prompt_version,
                    attempt=attempt,
                    status=StepStatus.INVALID_OUTPUT,
                    output=None,
                    error=last_error,
                ))
                if attempt == 3:
                    raise AgentEscalation(
                        f"{step.value} invalid output after two retries: {last_error}"
                    )
                continue
            except Exception as exc:
                traces.append(AgentTrace(
                    step=step,
                    model=model,
                    prompt_version=prompt_version,
                    attempt=attempt,
                    status=StepStatus.ERROR,
                    output=None,
                    error=str(exc),
                ))
                raise
            traces.append(AgentTrace(
                step=step,
                model=model,
                prompt_version=prompt_version,
                attempt=attempt,
                status=StepStatus.SUCCEEDED,
                output=parsed.model_dump(mode="json"),
            ))
            return parsed, traces
        raise AgentEscalation(f"{step.value} exhausted invalid-output retries")


class MockLLM:
    """Deterministic LLM for end-to-end tests and local traces."""

    def __call__(self, prompt: str, payload: dict[str, Any]) -> dict[str, Any]:
        model = payload["model"]
        if "research" in model:
            return {
                "summary": "A mock research brief.",
                "recommended_angle": "Explain the evidence.",
                "open_questions": [],
                "claims": [
                    {
                        "statement": "The test claim is 50 percent.",
                        "value": 50.0,
                        "unit": "percent",
                        "source_refs": [
                            {
                                "url": "https://www.nasa.gov/report",
                                "snippet": "could reach 50 percent",
                            }
                        ],
                    },
                    {
                        "statement": "The test projection is one scenario.",
                        "source_refs": [
                            {
                                "url": "https://www.nasa.gov/report",
                                "snippet": "The page also says the figure is a projection",
                            }
                        ],
                    },
                    {
                        "statement": "A second NASA page is not needed for this mock.",
                        "source_refs": [
                            {
                                "url": "https://www.nasa.gov/report",
                                "snippet": "could reach 50 percent",
                            }
                        ],
                    },
                    {
                        "statement": "The mock evidence is available in the fetched page.",
                        "source_refs": [
                            {
                                "url": "https://www.nasa.gov/report",
                                "snippet": "Global data-center demand",
                            }
                        ],
                    },
                    {
                        "statement": "The mock result should remain explicitly sourced.",
                        "source_refs": [
                            {
                                "url": "https://www.nasa.gov/report",
                                "snippet": "The page also says",
                            }
                        ],
                    },
                ],
            }
        if "production" in model:
            return {
                "working_title": "The Test",
                "logline": "A ledger-backed mock story.",
                "scenes": [
                    {
                        "scene": 1,
                        "kind": "factual",
                        "narration": "The result is 50 percent.",
                        "claim_ids": ["C001"],
                        "visuals": ["simple data chart"],
                        "duration_sec": 8,
                    }
                ],
            }
        if "growth" in model:
            titles = [
                {"text": "The result is 50 percent", "claim_ids": ["C001"]}
                if i == 0
                else {"text": ["The evidence behind the test", "Why the result matters",
                               "What the test reveals", "Inside the test scenario",
                               "The test in context", "What happens next",
                               "The key finding explained", "The test outcome",
                               "What the evidence shows", "A clear test analysis"][i - 1]}
                for i in range(10)
            ]
            thumbnails = [
                {
                    "concept": f"Test concept {i}",
                    "text_overlay": "50 percent" if i == 0 else "",
                    "visual_description": "A simple chart",
                    "claim_ids": ["C001"] if i == 0 else [],
                }
                for i in range(5)
            ]
            return {
                "titles": titles,
                "thumbnails": thumbnails,
                "selected_title_index": 0,
                "selected_thumbnail_index": 0,
                "description": "A ledger-backed test package.",
                "chapters": [
                    {"start_sec": 0, "title": "Start"},
                    {"start_sec": 30, "title": "Evidence"},
                    {"start_sec": 90, "title": "Conclusion"},
                ],
                "shorts_hooks": ["The test result is 50 percent."],
                "synthetic_media": {"required": False},
            }
        if "guardian" in model:
            return {
                "reviewer_notes": "Mock judgment passed.",
                "issues": [],
            }
        raise AgentEscalation("mock adapter cannot route model")


@dataclass(frozen=True)
class MockTopicResult:
    run_id: UUID
    fetch_log: FetchLog
    claims: list
    production: ProductionOutput
    growth: GrowthOutput
    guardian_report: GuardianReport
    traces: list[AgentTrace]


def load_prompt(agent: str, version: str = "v1") -> str:
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "prompts" / agent / f"{version}.md"
    return path.read_text(encoding="utf-8")


def run_mock_topic(topic: str = "AI data-center demand") -> MockTopicResult:
    """Run a complete topic with mock tools and models, for development and tracing."""
    run_id = UUID("12345678-1234-5678-1234-567812345678")
    research_tools = ResearchTools(
        search=lambda query: ["https://www.nasa.gov/report"],
        fetch_text=lambda url: "Global data-center demand could reach 50 percent growth. "
                               "The page also says the figure is a projection.",
    )
    research_tools.fetch("https://www.nasa.gov/report")
    runner = TypedAgentRunner(MockLLM())
    traces: list[AgentTrace] = []

    research_model = "mock/research-v1"
    research_draft, research_traces = runner.run(
        RunStatus.DEEP_RESEARCH,
        load_prompt("research"),
        {"topic": topic},
        research_model,
        "v1",
    )
    traces.extend(research_traces)
    draft_claims = build_claims(research_draft.claims, research_tools.fetch_log)
    research_brief = ResearchBrief(
        run_id=run_id,
        topic=topic,
        summary=research_draft.summary,
        recommended_angle=research_draft.recommended_angle,
        open_questions=research_draft.open_questions,
        claims=draft_claims,
    )

    production_model = "mock/production-v1"
    production, production_traces = runner.run(
        RunStatus.PRODUCTION,
        load_prompt("production"),
        {"research_brief": research_brief.model_dump(mode="json")},
        production_model,
        "v1",
    )
    traces.extend(production_traces)

    growth_model = "mock/growth-v1"
    growth, growth_traces = runner.run(
        RunStatus.GROWTH,
        load_prompt("growth"),
        {
            "research_brief": research_brief.model_dump(mode="json"),
            "production": production.model_dump(mode="json"),
        },
        growth_model,
        "v1",
    )
    traces.extend(growth_traces)

    guardian_model = "mock/guardian-v1"
    guardian, guardian_traces = runner.run(
        RunStatus.GUARDIAN,
        load_prompt("guardian"),
        {
            "production": production.model_dump(mode="json"),
            "growth": growth.model_dump(mode="json"),
            "claim_ids": sorted(research_brief.claim_index()),
        },
        guardian_model,
        "v1",
    )
    traces.extend(guardian_traces)

    from .guardian_rules import deterministic_guardian_rules
    rule_issues = deterministic_guardian_rules(
        production,
        growth,
        draft_claims,
    )
    report = GuardianReport(
        run_id=run_id,
        reviewer_model=guardian_model,
        script_revision=1,
        package_revision=1,
        rule_issues=rule_issues,
        judgment_issues=guardian.issues,
    )
    return MockTopicResult(
        run_id=run_id,
        fetch_log=research_tools.fetch_log,
        claims=draft_claims,
        production=production,
        growth=growth,
        guardian_report=report,
        traces=traces,
    )

