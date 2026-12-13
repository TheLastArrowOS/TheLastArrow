import os
import unittest
from datetime import date
from uuid import uuid4

from fastapi.testclient import TestClient

from thelastarrow.api import create_app
from thelastarrow.analytics import YouTubeAnalyticsJob
from thelastarrow.enums import MemoryKind


class FakeOperations:
    def __init__(self):
        self.snapshots = []
        self.memory = []

    def store_analytics(self, snapshot):
        self.snapshots.append(snapshot)
        return uuid4()

    def write_memory(self, kind, text, *, run_id=None, metadata=None):
        self.memory.append((kind, text, run_id, metadata))
        return uuid4()


class AnalyticsTests(unittest.TestCase):
    def test_nightly_job_stores_only_aggregate_analytics_and_memory(self):
        operations = FakeOperations()
        job = YouTubeAnalyticsJob(
            operations,
            fetch_rows=lambda snapshot_date: [
                {
                    "youtube_video_id": "video-1",
                    "impressions": 1000,
                    "ctr": 0.05,
                    "views": 500,
                    "watch_time_minutes": 500,
                    "avg_view_duration_sec": 60,
                    "avg_view_pct": 45,
                    "subs_gained": 3,
                }
            ],
        )
        count = job.run(date(2026, 12, 13))
        self.assertEqual(count, 1)
        self.assertEqual(len(operations.snapshots), 1)
        self.assertEqual(operations.snapshots[0].youtube_video_id, "video-1")
        self.assertEqual(len(operations.memory), 1)
        self.assertEqual(operations.memory[0][0], MemoryKind.AUDIENCE_INTEREST)


class ApiShapeTests(unittest.TestCase):
    def test_app_exposes_required_routes(self):
        app = create_app(database_url="postgresql://unused")
        paths = {route.path for route in app.routes}
        self.assertIn("/runs", paths)
        self.assertIn("/runs/{run_id}/approval-card", paths)
        self.assertIn("/runs/{run_id}/approve", paths)
        self.assertIn("/runs/{run_id}/request-revision", paths)
        self.assertIn("/runs/{run_id}/reject", paths)


if __name__ == "__main__":
    unittest.main()
