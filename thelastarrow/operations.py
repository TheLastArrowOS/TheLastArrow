"""Approval, analytics, memory, and tracing operations."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
import os
from typing import Any
from uuid import UUID

import psycopg

from .enums import ApprovalDecision, MemoryKind, RunStatus
from .models import ApprovalRecord, AnalyticsSnapshot, ChannelBaseline


class OperationError(RuntimeError):
    pass


@dataclass(frozen=True)
class ApprovalCardView:
    run_id: UUID
    topic: str
    selected_title: str
    guardian_status: str
    guardian_issues: list[dict[str, Any]]
    claims_total: int
    claims_verified: int
    diff_from_previous_revision: dict[str, Any]
    baseline: ChannelBaseline | None


class OperationsRepository:
    def __init__(self, connection: psycopg.Connection[Any]):
        self.connection = connection

    def list_runs(self) -> list[dict[str, Any]]:
        rows = self.connection.execute(
            """
            SELECT r.id, r.status, r.version, r.guardian_loops,
                   r.budget_usd, r.cost_usd, r.updated_at,
                   COALESCE(t.title, '')
              FROM runs r
              LEFT JOIN topics t ON t.id = r.topic_id
             ORDER BY r.updated_at DESC
            """
        ).fetchall()
        return [
            {
                "run_id": str(row[0]),
                "status": row[1],
                "version": row[2],
                "guardian_loops": row[3],
                "budget_usd": str(row[4]),
                "cost_usd": str(row[5]),
                "updated_at": row[6].isoformat(),
                "topic": row[7],
            }
            for row in rows
        ]

    def approval_card(self, run_id: UUID) -> ApprovalCardView:
        run = self.connection.execute(
            """
            SELECT r.id, COALESCE(t.title, '')
              FROM runs r LEFT JOIN topics t ON t.id = r.topic_id
             WHERE r.id = %s
            """,
            (run_id,),
        ).fetchone()
        if not run:
            raise OperationError("run not found")

        package = self.connection.execute(
            """
            SELECT pp.id, pp.revision, pp.payload, pp.script_id
              FROM publish_packages pp
             WHERE pp.run_id = %s
             ORDER BY pp.revision DESC
             LIMIT 1
            """,
            (run_id,),
        ).fetchone()
        if not package:
            raise OperationError("run has no publish package")

        package_id, revision, payload, script_id = package
        review = self.connection.execute(
            """
            SELECT status, report
              FROM brand_reviews
             WHERE package_id = %s
             ORDER BY created_at DESC
             LIMIT 1
            """,
            (package_id,),
        ).fetchone()
        guardian_status = review[0] if review else "pending"
        report = review[1] if review else {}
        issues = report.get("rule_issues", []) + report.get("judgment_issues", [])

        claim_rows = self.connection.execute(
            """
            SELECT status
              FROM claim_ledger
             WHERE run_id = %s AND superseded_at IS NULL
            """,
            (run_id,),
        ).fetchall()
        claims_total = len(claim_rows)
        claims_verified = sum(1 for row in claim_rows if row[0] == "verified")

        previous = self.connection.execute(
            """
            SELECT payload
              FROM publish_packages
             WHERE run_id = %s AND revision < %s
             ORDER BY revision DESC
             LIMIT 1
            """,
            (run_id, revision),
        ).fetchone()
        diff = {}
        if previous:
            previous_payload = previous[0]
            diff = {
                "previous_revision": revision - 1,
                "title_changed": previous_payload.get("titles") != payload.get("titles"),
                "description_changed": previous_payload.get("description") != payload.get("description"),
                "payload_changed": previous_payload != payload,
            }
        else:
            diff = {
                "previous_revision": None,
                "title_changed": True,
                "description_changed": True,
                "payload_changed": True,
            }

        baseline_row = self.connection.execute(
            "SELECT n_videos, median_ctr, median_avd_sec FROM channel_baseline"
        ).fetchone()
        baseline = None
        if baseline_row:
            baseline = ChannelBaseline(
                n_videos=baseline_row[0],
                median_ctr=baseline_row[1],
                median_avd_sec=baseline_row[2],
            )

        selected_index = payload.get("selected_title_index", 0)
        titles = payload.get("titles", [])
        selected_title = (
            titles[selected_index].get("text", "")
            if selected_index < len(titles)
            else ""
        )
        return ApprovalCardView(
            run_id=run[0],
            topic=run[1],
            selected_title=selected_title,
            guardian_status=guardian_status,
            guardian_issues=issues,
            claims_total=claims_total,
            claims_verified=claims_verified,
            diff_from_previous_revision=diff,
            baseline=baseline,
        )

    def approve(
        self,
        run_id: UUID,
        package_id: UUID,
        decision: ApprovalDecision,
        decided_by: str,
        notes: str = "",
        revise_from: RunStatus | None = None,
    ) -> UUID:
        record = ApprovalRecord(
            run_id=run_id,
            package_id=package_id,
            decision=decision,
            decided_by=decided_by,
            notes=notes,
            revise_from=revise_from,
        )
        row = self.connection.execute(
            """
            INSERT INTO approvals (
              run_id, package_id, decision, decided_by, notes, revise_from
            ) VALUES (%s, %s, %s, %s, %s, %s)
            RETURNING id
            """,
            (
                record.run_id,
                record.package_id,
                record.decision.value,
                record.decided_by,
                record.notes,
                record.revise_from.value if record.revise_from else None,
            ),
        ).fetchone()
        self.connection.commit()
        if not row:
            raise OperationError("approval could not be stored")
        return row[0]

    def store_analytics(self, snapshot: AnalyticsSnapshot) -> UUID:
        row = self.connection.execute(
            """
            INSERT INTO analytics (
              youtube_video_id, snapshot_date, impressions, ctr, views,
              watch_time_minutes, avg_view_duration_sec, avg_view_pct,
              rpm, subs_gained, returning_viewers, retention_curve
            ) VALUES (
              %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
            )
            ON CONFLICT (youtube_video_id, snapshot_date) DO UPDATE SET
              impressions = EXCLUDED.impressions,
              ctr = EXCLUDED.ctr,
              views = EXCLUDED.views,
              watch_time_minutes = EXCLUDED.watch_time_minutes,
              avg_view_duration_sec = EXCLUDED.avg_view_duration_sec,
              avg_view_pct = EXCLUDED.avg_view_pct,
              rpm = EXCLUDED.rpm,
              subs_gained = EXCLUDED.subs_gained,
              returning_viewers = EXCLUDED.returning_viewers,
              retention_curve = EXCLUDED.retention_curve
            RETURNING id
            """,
            (
                snapshot.youtube_video_id,
                snapshot.snapshot_date,
                snapshot.impressions,
                snapshot.ctr,
                snapshot.views,
                snapshot.watch_time_minutes,
                snapshot.avg_view_duration_sec,
                snapshot.avg_view_pct,
                snapshot.rpm,
                snapshot.subs_gained,
                snapshot.returning_viewers,
                snapshot.retention_curve,
            ),
        ).fetchone()
        self.connection.commit()
        if not row:
            raise OperationError("analytics snapshot could not be stored")
        return row[0]

    def write_memory(
        self,
        kind: MemoryKind,
        text: str,
        *,
        run_id: UUID | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> UUID:
        row = self.connection.execute(
            """
            INSERT INTO memory_items (
              kind, run_id, text, metadata, schema_version
            ) VALUES (%s, %s, %s, %s::jsonb, '1.0.0')
            RETURNING id
            """,
            (
                kind.value,
                run_id,
                text,
                psycopg.types.json.Jsonb(metadata or {}),
            ),
        ).fetchone()
        self.connection.commit()
        if not row:
            raise OperationError("memory item could not be written")
        return row[0]
