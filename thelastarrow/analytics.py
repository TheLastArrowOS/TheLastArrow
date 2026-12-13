"""Nightly YouTube Analytics ingestion.

This module accepts an injected fetch function. It does not contain credentials
and does not turn external responses into automatic memory or editorial truth.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date
from typing import Any

from .models import AnalyticsSnapshot
from .operations import OperationsRepository
from .enums import MemoryKind


class YouTubeAnalyticsJob:
    def __init__(
        self,
        operations: OperationsRepository,
        fetch_rows: Callable[[date], list[dict[str, Any]]],
    ):
        self.operations = operations
        self.fetch_rows = fetch_rows

    def run(self, snapshot_date: date) -> int:
        count = 0
        for row in self.fetch_rows(snapshot_date):
            snapshot = AnalyticsSnapshot(
                youtube_video_id=row["youtube_video_id"],
                snapshot_date=snapshot_date,
                impressions=row["impressions"],
                ctr=row["ctr"],
                views=row["views"],
                watch_time_minutes=row["watch_time_minutes"],
                avg_view_duration_sec=row["avg_view_duration_sec"],
                avg_view_pct=row["avg_view_pct"],
                rpm=row.get("rpm"),
                subs_gained=row.get("subs_gained", 0),
                returning_viewers=row.get("returning_viewers"),
                retention_curve=row.get("retention_curve"),
            )
            self.operations.store_analytics(snapshot)
            self.operations.write_memory(
                MemoryKind.AUDIENCE_INTEREST,
                f"Analytics snapshot recorded for {snapshot.youtube_video_id}.",
                metadata={
                    "source": "youtube_analytics",
                    "snapshot_date": snapshot_date.isoformat(),
                    "youtube_video_id": snapshot.youtube_video_id,
                },
            )
            count += 1
        return count
