"""FastAPI approval service."""

from __future__ import annotations

from contextlib import asynccontextmanager
import os
from typing import Any
from uuid import UUID

import psycopg
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from .enums import ApprovalDecision, RunStatus
from .operations import OperationsRepository


class ApprovalRequest(BaseModel):
    package_id: UUID
    decided_by: str = Field(min_length=1)
    notes: str = ""
    revise_from: RunStatus | None = None


def create_app(database_url: str | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.connection = None
        yield
        if app.state.connection is not None:
            app.state.connection.close()

    app = FastAPI(
        title="TheLastArrow Approval Service",
        version="1.0.0",
        lifespan=lifespan,
    )

    def operations() -> OperationsRepository:
        url = database_url or os.getenv("DATABASE_URL")
        if not url:
            raise HTTPException(status_code=503, detail="DATABASE_URL is not configured")
        if app.state.connection is None:
            app.state.connection = psycopg.connect(url)
        return OperationsRepository(app.state.connection)

    @app.get("/runs")
    def list_runs():
        try:
            return operations().list_runs()
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @app.get("/runs/{run_id}/approval-card")
    def approval_card(run_id: UUID):
        try:
            card = operations().approval_card(run_id)
            return {
                "run_id": str(card.run_id),
                "topic": card.topic,
                "selected_title": card.selected_title,
                "guardian_status": card.guardian_status,
                "guardian_issues": card.guardian_issues,
                "claims_total": card.claims_total,
                "claims_verified": card.claims_verified,
                "diff_from_previous_revision": card.diff_from_previous_revision,
                "baseline": (
                    card.baseline.model_dump(mode="json")
                    if card.baseline is not None
                    else None
                ),
            }
        except Exception as exc:
            if "run not found" in str(exc) or "no publish package" in str(exc):
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @app.post("/runs/{run_id}/approve")
    def approve(run_id: UUID, request: ApprovalRequest):
        try:
            approval_id = operations().approve(
                run_id,
                request.package_id,
                ApprovalDecision.APPROVE,
                request.decided_by,
                request.notes,
                request.revise_from,
            )
            return {"approval_id": str(approval_id)}
        except Exception as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/runs/{run_id}/request-revision")
    def request_revision(run_id: UUID, request: ApprovalRequest):
        if request.revise_from not in {
            RunStatus.DEEP_RESEARCH,
            RunStatus.PRODUCTION,
            RunStatus.GROWTH,
        }:
            raise HTTPException(
                status_code=422,
                detail="revise_from must be DEEP_RESEARCH, PRODUCTION, or GROWTH",
            )
        try:
            approval_id = operations().approve(
                run_id,
                request.package_id,
                ApprovalDecision.REQUEST_REVISION,
                request.decided_by,
                request.notes,
                request.revise_from,
            )
            return {"approval_id": str(approval_id)}
        except Exception as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/runs/{run_id}/reject")
    def reject(run_id: UUID, request: ApprovalRequest):
        try:
            approval_id = operations().approve(
                run_id,
                request.package_id,
                ApprovalDecision.REJECT,
                request.decided_by,
                request.notes,
                None,
            )
            return {"approval_id": str(approval_id)}
        except Exception as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    return app
