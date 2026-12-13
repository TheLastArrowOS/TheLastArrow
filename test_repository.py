import os
import unittest
import uuid
from decimal import Decimal
from datetime import datetime, timezone

try:
    import psycopg
except ImportError:
    psycopg = None

from thelastarrow.enums import ApprovalDecision, RunStatus, SceneKind, StepStatus
from thelastarrow.models import (
    Claim,
    Chapter,
    GuardianReport,
    ProductionOutput,
    Scene,
    Source,
    GrowthOutput,
    SyntheticMediaDeclaration,
    TitleOption,
    ThumbnailConcept,
    hash_content,
)
from thelastarrow.repository import (
    BudgetExceeded,
    TheLastArrowRepository,
)
from psycopg.errors import SerializationFailure


DEFAULT_DATABASE_URL = (
    "postgresql://thelastarrow:thelastarrow@localhost:54329/thelastarrow"
)


@unittest.skipUnless(psycopg, "psycopg is not installed")
class RepositoryIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.database_url = os.environ.get("DATABASE_URL", DEFAULT_DATABASE_URL)
        cls.conn = psycopg.connect(cls.database_url, autocommit=False)
        cls.repo = TheLastArrowRepository(cls.conn)

    @classmethod
    def tearDownClass(cls):
        cls.conn.close()

    def setUp(self):
        self.conn.rollback()
        self.run_id = None

    def make_run(self, budget="10"):
        topic_id = uuid.uuid4()
        self.conn.execute(
            """
            INSERT INTO topics (
              id, scan_id, rank, title, summary, recommended_angle,
              virality_heuristic, evergreen_score, search_demand, competition,
              risk_level, lead_urls, payload, schema_version
            ) VALUES (
              %s, %s, 1, 'Repository test', 'Summary', 'Angle',
              50, 50, 'medium', 'medium', 'low',
              ARRAY['https://nasa.gov/test'], '{}'::jsonb, '1.0.0'
            )
            """,
            (topic_id, uuid.uuid4()),
        )
        key = f"repository-test:{uuid.uuid4()}"
        run_id = self.repo.create_run(
            key,
            topic_id=topic_id,
            budget_usd=Decimal(budget),
        )
        self.run_id = run_id
        return run_id

    def test_idempotency_returns_same_run(self):
        topic_id = uuid.uuid4()
        self.conn.execute(
            """
            INSERT INTO topics (
              id, scan_id, rank, title, summary, recommended_angle,
              virality_heuristic, evergreen_score, search_demand, competition,
              risk_level, lead_urls, payload, schema_version
            ) VALUES (
              %s, %s, 1, 'Idempotency test', 'Summary', 'Angle',
              50, 50, 'medium', 'medium', 'low',
              ARRAY['https://nasa.gov/test'], '{}'::jsonb, '1.0.0'
            )
            """,
            (topic_id, uuid.uuid4()),
        )
        key = f"idempotency:{uuid.uuid4()}"
        first = self.repo.create_run(key, topic_id=topic_id, budget_usd=Decimal("10"))
        second = self.repo.create_run(key, topic_id=topic_id, budget_usd=Decimal("10"))
        self.assertEqual(first, second)

    def test_transition_wraps_transition_run(self):
        run_id = self.make_run()
        transitioned = self.repo.transition_run(run_id, RunStatus.RESEARCH)
        self.assertEqual(transitioned["status"], RunStatus.RESEARCH)
        self.assertEqual(transitioned["version"], 2)

    def test_transition_retries_sqlstate_40001(self):
        class Result:
            def __init__(self, row):
                self.row = row
            def fetchone(self):
                return self.row

        class FakeConnection:
            def __init__(self, run_id):
                self.run_id = run_id
                self.transition_attempts = 0
            def execute(self, query, params=None):
                normalized = " ".join(query.split())
                if "SELECT id, status, version, guardian_loops, budget_usd" in normalized:
                    return Result((
                        self.run_id,
                        "CREATED",
                        1,
                        0,
                        Decimal("10"),
                        Decimal("0"),
                        None,
                    ))
                if "FROM transition_run" in normalized:
                    self.transition_attempts += 1
                    if self.transition_attempts < 3:
                        raise SerializationFailure("optimistic lock conflict")
                    return Result((
                        self.run_id,
                        "RESEARCH",
                        2,
                        0,
                        None,
                    ))
                return Result(None)
            def commit(self):
                pass
            def rollback(self):
                pass

        run_id = uuid.uuid4()
        repo = TheLastArrowRepository(FakeConnection(run_id))
        result = repo.transition_run(run_id, RunStatus.RESEARCH)
        self.assertEqual(result["status"], RunStatus.RESEARCH)
        self.assertEqual(repo.connection.transition_attempts, 3)

    def test_step_audit_and_budget_cap(self):
        run_id = self.make_run(budget="0.01")
        prompt_id = self.repo.register_prompt(
            "research",
            "v1",
            "Research one assigned topic.",
        )
        self.assertIsNotNone(prompt_id)
        step_id = self.repo.start_step(
            run_id,
            RunStatus.RESEARCH,
            model="test/research-v1",
            prompt_version="v1",
            input_payload={"topic": "test"},
        )
        with self.assertRaises(BudgetExceeded):
            self.repo.finish_step(
                run_id,
                step_id,
                status=StepStatus.SUCCEEDED,
                output_payload={"ideas": []},
                error=None,
                tokens_in=100,
                tokens_out=100,
                cost_usd=Decimal("0.02"),
                latency_ms=10,
            )

    def test_store_claim_script_package_review_and_approval(self):
        run_id = self.make_run()
        prompt_id = self.repo.register_prompt(
            "production",
            "v1",
            "Write a script from claims.",
        )
        step_id = self.repo.start_step(
            run_id,
            RunStatus.PRODUCTION,
            model="test/production-v1",
            prompt_version="v1",
            input_payload={"claims": ["C001"]},
        )

        now = datetime(2026, 12, 13, 6, 0, tzinfo=timezone.utc)
        claim = Claim(
            claim_id="C001",
            statement="A test claim.",
            value=50.0,
            unit="percent",
            sources=[
                Source(
                    url="https://www.nasa.gov/report",
                    tier=1,
                    retrieved_at=now,
                    snippet="supporting evidence",
                    content_hash=hash_content("supporting evidence"),
                )
            ],
        )
        self.repo.store_claims(run_id, step_id, [claim])

        script = ProductionOutput(
            working_title="Test title",
            logline="Test logline",
            scenes=[
                Scene(
                    scene=1,
                    kind=SceneKind.FACTUAL,
                    narration="The figure is 50 percent.",
                    claim_ids=["C001"],
                    visuals=["data chart"],
                    duration_sec=8,
                )
            ],
        )
        script_id = self.repo.store_script(run_id, step_id, 1, script)

        package = GrowthOutput(
            titles=[TitleOption(text=f"Title option {i}") for i in range(10)],
            thumbnails=[
                ThumbnailConcept(concept=f"Concept {i}", visual_description="Simple chart")
                for i in range(5)
            ],
            selected_title_index=0,
            selected_thumbnail_index=0,
            description="A test description.",
            chapters=[
                Chapter(start_sec=0, title="Start"),
                Chapter(start_sec=30, title="Evidence"),
                Chapter(start_sec=90, title="Conclusion"),
            ],
            shorts_hooks=["Test hook"],
            synthetic_media=SyntheticMediaDeclaration(required=False),
        )
        package_id = self.repo.store_package(run_id, step_id, script_id, 1, package)

        report = GuardianReport(
            run_id=run_id,
            reviewer_model="test/guardian-v1",
            script_revision=1,
            package_revision=1,
        )
        review_id = self.repo.store_review(
            run_id,
            step_id,
            script_id,
            package_id,
            0,
            report,
            "test/guardian-v1",
        )
        self.assertIsNotNone(review_id)

        approval_id = self.repo.store_approval(
            run_id,
            package_id,
            ApprovalDecision.APPROVE,
            "test-owner",
        )
        self.assertIsNotNone(approval_id)


if __name__ == "__main__":
    unittest.main()
