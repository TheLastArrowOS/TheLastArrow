"""PostgreSQL persistence for TheLastArrow OS.

This module uses the existing SQL schema and transition_run contract. It
contains no DDL or contract changes.
"""

from __future__ import annotations

from decimal import Decimal
import hashlib
import time
from typing import Any
from uuid import UUID

import psycopg
from psycopg.errors import SerializationFailure

from .enums import ApprovalDecision, RunStatus, StepStatus
from .models import (
    Claim,
    GrowthOutput,
    GuardianReport,
    ProductionOutput,
)


MAX_TRANSITION_RETRIES = 5


class PersistenceError(RuntimeError):
    pass


class IdempotencyConflict(PersistenceError):
    pass


class BudgetExceeded(PersistenceError):
    pass


class StateTransitionConflict(PersistenceError):
    pass


class TheLastArrowRepository:
    def __init__(self, connection: psycopg.Connection[Any]):
        self.connection = connection

    def create_run(
        self,
        idempotency_key: str,
        *,
        topic_id: UUID | None,
        budget_usd: Decimal,
        brand_guide_version: str = "1.0.0",
    ) -> UUID:
        """Create a run once; retries return the original run ID."""
        row = self.connection.execute(
            """
            INSERT INTO runs (
              idempotency_key, topic_id, status, schema_version,
              brand_guide_version, budget_usd
            ) VALUES (
              %s, %s, 'CREATED', '1.0.0', %s, %s
            )
            ON CONFLICT (idempotency_key) DO NOTHING
            RETURNING id
            """,
            (idempotency_key, topic_id, brand_guide_version, budget_usd),
        ).fetchone()
        self.connection.commit()
        if row:
            return UUID(str(row[0]))
        existing = self.connection.execute(
            "SELECT id FROM runs WHERE idempotency_key = %s",
            (idempotency_key,),
        ).fetchone()
        if not existing:
            raise IdempotencyConflict("idempotency key exists but run cannot be found")
        return UUID(str(existing[0]))

    def register_prompt(
        self,
        agent: str,
        version: str,
        content: str,
        *,
        git_commit: str | None = None,
    ) -> UUID:
        if agent not in {"ceo", "research", "production", "growth", "guardian"}:
            raise PersistenceError(f"unknown prompt agent {agent}")
        content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
        row = self.connection.execute(
            """
            INSERT INTO prompt_versions (
              agent, version, content, content_sha256, git_commit
            ) VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (agent, version) DO UPDATE SET
              content = EXCLUDED.content,
              content_sha256 = EXCLUDED.content_sha256,
              git_commit = EXCLUDED.git_commit
            RETURNING id
            """,
            (agent, version, content, content_hash, git_commit),
        ).fetchone()
        self.connection.commit()
        if not row:
            raise PersistenceError("prompt could not be registered")
        return UUID(str(row[0]))

    def get_run(self, run_id: UUID) -> dict[str, Any]:
        row = self.connection.execute(
            """
            SELECT id, status, version, guardian_loops, budget_usd, cost_usd, last_error
            FROM runs WHERE id = %s
            """,
            (run_id,),
        ).fetchone()
        if not row:
            raise PersistenceError(f"run {run_id} does not exist")
        return {
            "id": UUID(str(row[0])),
            "status": RunStatus(row[1]),
            "version": row[2],
            "guardian_loops": row[3],
            "budget_usd": Decimal(str(row[4])),
            "cost_usd": Decimal(str(row[5])),
            "last_error": row[6],
        }

    def transition_run(
        self,
        run_id: UUID,
        target: RunStatus,
        *,
        error: str | None = None,
    ) -> dict[str, Any]:
        """Call transition_run and retry SQLSTATE 40001 on optimistic-lock conflict."""
        delay = 0.05
        for attempt in range(MAX_TRANSITION_RETRIES):
            try:
                self.connection.execute("BEGIN")
                current = self.get_run(run_id)
                row = self.connection.execute(
                    """
                    SELECT r.id, r.status, r.version, r.guardian_loops, r.last_error
                    FROM transition_run(%s, %s, %s::run_status, %s) AS r
                    """,
                    (run_id, current["version"], target.value, error),
                ).fetchone()
                self.connection.commit()
                if not row:
                    raise StateTransitionConflict("transition_run returned no run")
                return {
                    "id": UUID(str(row[0])),
                    "status": RunStatus(row[1]),
                    "version": row[2],
                    "guardian_loops": row[3],
                    "last_error": row[4],
                }
            except SerializationFailure:
                self.connection.rollback()
                if attempt == MAX_TRANSITION_RETRIES - 1:
                    raise StateTransitionConflict(
                        "optimistic-lock conflict persisted after retries"
                    )
                time.sleep(delay)
                delay = min(delay * 2, 1.0)
            except Exception:
                self.connection.rollback()
                raise
        raise StateTransitionConflict("transition_run retry budget exhausted")

    def start_step(
        self,
        run_id: UUID,
        step: RunStatus,
        *,
        model: str,
        prompt_version: str,
        input_payload: dict[str, Any],
    ) -> UUID:
        if not model.strip():
            raise PersistenceError("model must be an exact pinned model ID")
        if not prompt_version.strip():
            raise PersistenceError("prompt_version is required")
        agent_by_step = {
            RunStatus.RESEARCH: "research",
            RunStatus.DEEP_RESEARCH: "research",
            RunStatus.PRODUCTION: "production",
            RunStatus.GROWTH: "growth",
            RunStatus.GUARDIAN: "guardian",
        }
        prompt_row = self.connection.execute(
            "SELECT id FROM prompt_versions WHERE agent = %s AND version = %s",
            (agent_by_step[step], prompt_version),
        ).fetchone()
        prompt_version_id = prompt_row[0] if prompt_row else None
        row = self.connection.execute(
            """
            INSERT INTO run_steps (
              run_id, step, attempt, status, model, prompt_version_id,
              schema_version, input
            ) VALUES (
              %s, %s,
              (SELECT COUNT(*) + 1 FROM run_steps WHERE run_id = %s AND step = %s),
              'RUNNING', %s, %s, '1.0.0', %s::jsonb
            )
            RETURNING id
            """,
            (
                run_id,
                step.value,
                run_id,
                step.value,
                model,
                prompt_version_id,
                psycopg.types.json.Jsonb(input_payload),
            ),
        ).fetchone()
        self.connection.commit()
        if not row:
            raise PersistenceError("run step could not be created")
        return UUID(str(row[0]))

    def finish_step(
        self,
        run_id: UUID,
        step_id: UUID,
        *,
        status: StepStatus,
        output_payload: dict[str, Any] | None,
        error: str | None,
        tokens_in: int | None,
        tokens_out: int | None,
        cost_usd: Decimal,
        latency_ms: int | None,
    ) -> None:
        if cost_usd < 0:
            raise PersistenceError("cost_usd cannot be negative")
        current = self.get_run(run_id)
        projected = current["cost_usd"] + cost_usd
        if projected > current["budget_usd"]:
            raise BudgetExceeded(
                f"run {run_id} would exceed budget "
                f"{current['budget_usd']} with cost {projected}"
            )
        self.connection.execute(
            """
            UPDATE run_steps
               SET status = %s,
                   output = %s::jsonb,
                   error = %s,
                   tokens_in = %s,
                   tokens_out = %s,
                   cost_usd = %s,
                   latency_ms = %s,
                   finished_at = now()
             WHERE id = %s AND run_id = %s
            """,
            (
                status.value,
                psycopg.types.json.Jsonb(output_payload) if output_payload is not None else None,
                error,
                tokens_in,
                tokens_out,
                cost_usd,
                latency_ms,
                step_id,
                run_id,
            ),
        )
        self.connection.commit()

    def store_claims(self, run_id: UUID, step_id: UUID, claims: list[Claim]) -> None:
        for claim in claims:
            self.connection.execute(
                """
                UPDATE claim_ledger
                   SET superseded_at = COALESCE(superseded_at, now())
                 WHERE run_id = %s AND claim_id = %s
                """,
                (run_id, claim.claim_id),
            )
            row = self.connection.execute(
                """
                INSERT INTO claim_ledger (
                  run_id, step_id, claim_id, statement, value, unit, as_of,
                  contested, sources_disagree, status, schema_version,
                  superseded_at
                ) VALUES (
                  %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NULL
                )
                ON CONFLICT (run_id, claim_id) DO UPDATE SET
                  step_id = EXCLUDED.step_id,
                  statement = EXCLUDED.statement,
                  value = EXCLUDED.value,
                  unit = EXCLUDED.unit,
                  as_of = EXCLUDED.as_of,
                  contested = EXCLUDED.contested,
                  sources_disagree = EXCLUDED.sources_disagree,
                  status = EXCLUDED.status,
                  schema_version = EXCLUDED.schema_version,
                  superseded_at = NULL
                RETURNING id
                """,
                (
                    run_id,
                    step_id,
                    claim.claim_id,
                    claim.statement,
                    claim.value,
                    claim.unit,
                    claim.as_of,
                    claim.contested,
                    claim.sources_disagree,
                    claim.status.value,
                    "1.0.0",
                ),
            ).fetchone()
            if not row:
                raise PersistenceError("claim could not be stored")
            claim_pk = row[0]
            self.connection.execute(
                "DELETE FROM claim_sources WHERE claim_pk = %s",
                (claim_pk,),
            )
            for source in claim.sources:
                self.connection.execute(
                    """
                    INSERT INTO claim_sources (
                      claim_pk, url, domain, tier, retrieved_at, snippet, content_hash
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        claim_pk,
                        source.url,
                        source.domain,
                        source.tier,
                        source.retrieved_at,
                        source.snippet,
                        source.content_hash,
                    ),
                )
        self.connection.commit()

    def store_script(
        self,
        run_id: UUID,
        step_id: UUID,
        revision: int,
        script: ProductionOutput,
    ) -> UUID:
        row = self.connection.execute(
            """
            INSERT INTO scripts (
              run_id, step_id, revision, payload, claim_ids, schema_version
            ) VALUES (
              %s, %s, %s, %s::jsonb, %s, '1.0.0'
            )
            ON CONFLICT (run_id, revision) DO UPDATE SET
              step_id = EXCLUDED.step_id,
              payload = EXCLUDED.payload,
              claim_ids = EXCLUDED.claim_ids,
              schema_version = EXCLUDED.schema_version
            RETURNING id
            """,
            (
                run_id,
                step_id,
                revision,
                psycopg.types.json.Jsonb(script.model_dump(mode="json")),
                sorted(script.referenced_claim_ids()),
            ),
        ).fetchone()
        self.connection.commit()
        if not row:
            raise PersistenceError("script could not be stored")
        return UUID(str(row[0]))

    def store_package(
        self,
        run_id: UUID,
        step_id: UUID,
        script_id: UUID,
        revision: int,
        package: GrowthOutput,
    ) -> UUID:
        row = self.connection.execute(
            """
            INSERT INTO publish_packages (
              run_id, step_id, script_id, revision, payload, schema_version
            ) VALUES (
              %s, %s, %s, %s, %s::jsonb, '1.0.0'
            )
            ON CONFLICT (run_id, revision) DO UPDATE SET
              step_id = EXCLUDED.step_id,
              script_id = EXCLUDED.script_id,
              payload = EXCLUDED.payload,
              schema_version = EXCLUDED.schema_version
            RETURNING id
            """,
            (
                run_id,
                step_id,
                script_id,
                revision,
                psycopg.types.json.Jsonb(package.model_dump(mode="json")),
            ),
        ).fetchone()
        self.connection.commit()
        if not row:
            raise PersistenceError("publish package could not be stored")
        return UUID(str(row[0]))

    def store_review(
        self,
        run_id: UUID,
        step_id: UUID,
        script_id: UUID,
        package_id: UUID,
        loop_number: int,
        report: GuardianReport,
        reviewer_model: str,
    ) -> UUID:
        row = self.connection.execute(
            """
            INSERT INTO brand_reviews (
              run_id, step_id, script_id, package_id, loop_number, status,
              reviewer_model, report, schema_version
            ) VALUES (
              %s, %s, %s, %s, %s, %s, %s, %s::jsonb, '1.0.0'
            )
            RETURNING id
            """,
            (
                run_id,
                step_id,
                script_id,
                package_id,
                loop_number,
                report.status.value,
                reviewer_model,
                psycopg.types.json.Jsonb(report.model_dump(mode="json")),
            ),
        ).fetchone()
        self.connection.commit()
        if not row:
            raise PersistenceError("review could not be stored")
        return UUID(str(row[0]))

    def store_approval(
        self,
        run_id: UUID,
        package_id: UUID,
        decision: ApprovalDecision,
        decided_by: str,
        notes: str = "",
        revise_from: RunStatus | None = None,
    ) -> UUID:
        row = self.connection.execute(
            """
            INSERT INTO approvals (
              run_id, package_id, decision, decided_by, notes, revise_from
            ) VALUES (%s, %s, %s, %s, %s, %s)
            RETURNING id
            """,
            (
                run_id,
                package_id,
                decision.value,
                decided_by,
                notes,
                revise_from.value if revise_from else None,
            ),
        ).fetchone()
        self.connection.commit()
        if not row:
            raise PersistenceError("approval could not be stored")
        return UUID(str(row[0]))
