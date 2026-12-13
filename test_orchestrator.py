import os
import unittest
from uuid import uuid4

from thelastarrow.agents import MockLLM
from thelastarrow.enums import GuardianStatus, RouteTo, RunStatus
from thelastarrow.models import GuardianReport, Issue, Severity
from thelastarrow.orchestrator import (
    KILL_SWITCH_ENV,
    KillSwitchActive,
    TheLastArrowOrchestrator,
)
from thelastarrow.state_machine import MAX_GUARDIAN_LOOPS, backoff_seconds


class InMemoryRepository:
    def __init__(self):
        self.runs = {}

    def create_run(self, run_id):
        self.runs[run_id] = {
            "id": run_id,
            "status": RunStatus.CREATED,
            "version": 1,
            "guardian_loops": 0,
        }

    def get_run(self, run_id):
        return self.runs[run_id]

    def transition_run(self, run_id, target, *, error=None):
        row = self.runs[run_id]
        row["status"] = target
        row["version"] += 1
        if row["status"] == RunStatus.ESCALATED:
            row["guardian_loops"] = 0
        row["last_error"] = error
        return row


class OrchestratorTests(unittest.TestCase):
    def setUp(self):
        os.environ[KILL_SWITCH_ENV] = "0"
        self.repo = InMemoryRepository()
        self.run_id = uuid4()
        self.repo.create_run(self.run_id)

    def tearDown(self):
        os.environ[KILL_SWITCH_ENV] = "0"

    def orchestrator(self):
        return TheLastArrowOrchestrator(
            self.repo,
            llm_adapter=MockLLM(),
            search_tool=lambda query: ["https://www.nasa.gov/report"],
            fetch_tool=lambda url: (
                "Global data-center demand could reach 50 percent growth. "
                "The page also says the figure is a projection."
            ),
        )

    def test_kill_switch_pauses_every_run(self):
        orchestrator = self.orchestrator()
        orchestrator.set_kill_switch(True)
        with self.assertRaises(KillSwitchActive):
            orchestrator.run_mock(self.run_id)

    def test_mock_happy_path_reaches_awaiting_human(self):
        result = self.orchestrator().run_mock(self.run_id)
        self.assertEqual(result["target"], "AWAITING_HUMAN")
        event_details = [event["detail"] for event in result["events"]]
        self.assertIn("->RESEARCH", event_details)
        self.assertEqual(len(result["traces"]), 4)

    def test_guardian_pass_routes_to_human(self):
        report = GuardianReport(
            run_id=self.run_id,
            reviewer_model="mock/guardian-v1",
            script_revision=1,
            package_revision=1,
        )
        target = self.orchestrator().guardian_route(
            self.run_id,
            report,
            0,
        )
        self.assertEqual(target, RunStatus.AWAITING_HUMAN)

    def test_guardian_fail_routes_upstream_and_caps_loops(self):
        issue = Issue(
            severity=Severity.MAJOR,
            category=__import__(
                "thelastarrow.enums", fromlist=["IssueCategory"]
            ).IssueCategory.CLICKBAIT,
            reason="The title is overstated.",
            route_to=RouteTo.GROWTH,
        )
        report = GuardianReport(
            run_id=self.run_id,
            reviewer_model="mock/guardian-v1",
            script_revision=1,
            package_revision=1,
            judgment_issues=[issue],
        )
        target = self.orchestrator().guardian_route(
            self.run_id,
            report,
            0,
        )
        self.assertEqual(target, RunStatus.GROWTH)
        escalated = self.orchestrator().guardian_route(
            self.run_id,
            report,
            MAX_GUARDIAN_LOOPS,
        )
        self.assertEqual(escalated, RunStatus.ESCALATED)

    def test_tool_backoff_is_bounded_and_incremental(self):
        self.assertEqual([backoff_seconds(n) for n in (1, 2, 3)], [2.0, 4.0, 8.0])
        self.assertEqual(backoff_seconds(20), 60.0)


if __name__ == "__main__":
    unittest.main()
