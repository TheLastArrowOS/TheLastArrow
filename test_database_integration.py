import os
import unittest
import uuid

try:
    import psycopg
except ImportError:
    psycopg = None


DEFAULT_DATABASE_URL = (
    "postgresql://thelastarrow:thelastarrow@localhost:54329/thelastarrow"
)


@unittest.skipUnless(psycopg, "psycopg is not installed")
class DatabaseTriggerIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.database_url = os.environ.get("DATABASE_URL", DEFAULT_DATABASE_URL)
        cls.conn = psycopg.connect(cls.database_url, autocommit=False)
        cls.conn.execute("SELECT 1")

    @classmethod
    def tearDownClass(cls):
        cls.conn.close()

    def setUp(self):
        self.conn.rollback()

    def insert_topic(self):
        topic_id = uuid.uuid4()
        self.conn.execute(
            """
            INSERT INTO topics (
              id, scan_id, rank, title, summary, recommended_angle,
              virality_heuristic, evergreen_score, search_demand, competition,
              risk_level, lead_urls, payload, schema_version
            ) VALUES (
              %s, %s, 1, 'Test topic', 'Summary', 'Angle',
              50, 50, 'medium', 'medium', 'low',
              ARRAY['https://nasa.gov/test'], '{}'::jsonb, '1.0.0'
            )
            """,
            (topic_id, uuid.uuid4()),
        )
        return topic_id

    def insert_run(self, topic_id):
        run_id = uuid.uuid4()
        self.conn.execute(
            """
            INSERT INTO runs (
              id, idempotency_key, topic_id, status, schema_version,
              brand_guide_version, budget_usd
            ) VALUES (
              %s, %s, %s, 'CREATED', '1.0.0', '1.0.0', 10
            )
            """,
            (run_id, f"test:{uuid.uuid4()}", topic_id),
        )
        return run_id

    def insert_package(self, run_id, revision):
        script_id = uuid.uuid4()
        package_id = uuid.uuid4()
        self.conn.execute(
            """
            INSERT INTO scripts (
              id, run_id, revision, payload, claim_ids, schema_version
            ) VALUES (%s, %s, %s, '{}'::jsonb, ARRAY[]::text[], '1.0.0')
            """,
            (script_id, run_id, revision),
        )
        self.conn.execute(
            """
            INSERT INTO publish_packages (
              id, run_id, script_id, revision, payload, schema_version
            ) VALUES (%s, %s, %s, %s, '{}'::jsonb, '1.0.0')
            """,
            (package_id, run_id, script_id, revision),
        )
        return script_id, package_id

    def add_passing_review(self, run_id, script_id, package_id, revision):
        self.conn.execute(
            """
            INSERT INTO brand_reviews (
              id, run_id, script_id, package_id, loop_number, status,
              reviewer_model, report, schema_version
            ) VALUES (
              %s, %s, %s, %s, 0, 'pass', 'test-model',
              '{}'::jsonb, '1.0.0'
            )
            """,
            (uuid.uuid4(), run_id, script_id, package_id),
        )

    def test_illegal_transition_is_rejected(self):
        topic_id = self.insert_topic()
        run_id = self.insert_run(topic_id)
        with self.assertRaises(psycopg.errors.RaiseException):
            self.conn.execute(
                "UPDATE runs SET status = 'PRODUCTION' WHERE id = %s",
                (run_id,),
            )

    def test_approval_requires_passing_review(self):
        topic_id = self.insert_topic()
        run_id = self.insert_run(topic_id)
        _, package_id = self.insert_package(run_id, 1)
        with self.assertRaises(psycopg.errors.RaiseException):
            self.conn.execute(
                """
                INSERT INTO approvals (
                  id, run_id, package_id, decision, decided_by
                ) VALUES (%s, %s, %s, 'approve', 'test-owner')
                """,
                (uuid.uuid4(), run_id, package_id),
            )

    def test_approved_requires_latest_package_approval(self):
        topic_id = self.insert_topic()
        run_id = self.insert_run(topic_id)

        script_id, package_id = self.insert_package(run_id, 1)
        self.add_passing_review(run_id, script_id, package_id, 1)
        self.conn.execute(
            """
            INSERT INTO approvals (
              id, run_id, package_id, decision, decided_by
            ) VALUES (%s, %s, %s, 'approve', 'test-owner')
            """,
            (uuid.uuid4(), run_id, package_id),
        )

        self.conn.execute(
            "UPDATE runs SET status = 'RESEARCH' WHERE id = %s",
            (run_id,),
        )
        self.conn.execute(
            "UPDATE runs SET status = 'DEEP_RESEARCH' WHERE id = %s",
            (run_id,),
        )
        self.conn.execute(
            "UPDATE runs SET status = 'PRODUCTION' WHERE id = %s",
            (run_id,),
        )
        self.conn.execute(
            "UPDATE runs SET status = 'GROWTH' WHERE id = %s",
            (run_id,),
        )
        self.conn.execute(
            "UPDATE runs SET status = 'GUARDIAN' WHERE id = %s",
            (run_id,),
        )
        self.conn.execute(
            "UPDATE runs SET status = 'AWAITING_HUMAN' WHERE id = %s",
            (run_id,),
        )
        self.conn.execute(
            "UPDATE runs SET status = 'APPROVED' WHERE id = %s",
            (run_id,),
        )

    def test_old_package_approval_does_not_approve_revision_two(self):
        topic_id = self.insert_topic()
        run_id = self.insert_run(topic_id)

        script_id, package_id = self.insert_package(run_id, 1)
        self.add_passing_review(run_id, script_id, package_id, 1)
        self.conn.execute(
            """
            INSERT INTO approvals (
              id, run_id, package_id, decision, decided_by
            ) VALUES (%s, %s, %s, 'approve', 'test-owner')
            """,
            (uuid.uuid4(), run_id, package_id),
        )
        self.insert_package(run_id, 2)

        for status in (
            "RESEARCH",
            "DEEP_RESEARCH",
            "PRODUCTION",
            "GROWTH",
            "GUARDIAN",
            "AWAITING_HUMAN",
        ):
            self.conn.execute(
                "UPDATE runs SET status = %s WHERE id = %s",
                (status, run_id),
            )

        with self.assertRaises(psycopg.errors.RaiseException):
            self.conn.execute(
                "UPDATE runs SET status = 'APPROVED' WHERE id = %s",
                (run_id,),
            )


if __name__ == "__main__":
    unittest.main()
