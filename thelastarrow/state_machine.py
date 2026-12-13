"""Run state machine. Stdlib only.

Mirrors the DB-level enforcement in schema.sql (run_transitions table,
enforce_run_transition trigger, transition_run function). tests/test_foundation.py
checks the two stay identical.

Happy path:
  CREATED -> RESEARCH -> DEEP_RESEARCH -> PRODUCTION -> GROWTH -> GUARDIAN
          -> AWAITING_HUMAN -> APPROVED -> PUBLISHED -> ANALYZED

Loops:
  GUARDIAN --fail--> DEEP_RESEARCH | PRODUCTION | GROWTH   (max MAX_GUARDIAN_LOOPS)
  AWAITING_HUMAN --revise--> REVISION_REQUESTED -> DEEP_RESEARCH | PRODUCTION | GROWTH
  any non-terminal --> FAILED | ESCALATED;  ESCALATED --human resume--> a working state
"""

from collections.abc import Iterable
from dataclasses import dataclass, replace
from uuid import UUID

from .enums import ApprovalDecision, FailureKind, GuardianStatus, RouteTo, RunStatus

S = RunStatus

MAX_GUARDIAN_LOOPS = 2  # keep in sync with CHECK on runs.guardian_loops
RETRY_LIMITS: dict[FailureKind, int] = {
    FailureKind.INVALID_OUTPUT: 2,  # malformed JSON / schema failure
    FailureKind.TOOL_ERROR: 4,  # API / network errors (with backoff)
    FailureKind.BUDGET_EXCEEDED: 0,  # never retry; escalate
}

TERMINAL: frozenset[RunStatus] = frozenset({S.ANALYZED, S.REJECTED, S.FAILED})
UNIVERSAL_TARGETS: frozenset[RunStatus] = frozenset({S.FAILED, S.ESCALATED})
WORKING_STATES: tuple[RunStatus, ...] = (
    S.RESEARCH,
    S.DEEP_RESEARCH,
    S.PRODUCTION,
    S.GROWTH,
    S.GUARDIAN,
)
GUARDIAN_LOOP_TARGETS: frozenset[RunStatus] = frozenset(
    {S.DEEP_RESEARCH, S.PRODUCTION, S.GROWTH}
)

# Explicit edges. FAILED / ESCALATED from any non-terminal state are implicit
# (UNIVERSAL_TARGETS) so they are not repeated here or in the SQL seed.
FORWARD_TRANSITIONS: dict[RunStatus, frozenset[RunStatus]] = {
    S.CREATED: frozenset({S.RESEARCH}),
    S.RESEARCH: frozenset({S.DEEP_RESEARCH}),
    S.DEEP_RESEARCH: frozenset({S.PRODUCTION}),
    S.PRODUCTION: frozenset({S.GROWTH}),
    S.GROWTH: frozenset({S.GUARDIAN}),
    S.GUARDIAN: frozenset({S.AWAITING_HUMAN, S.DEEP_RESEARCH, S.PRODUCTION, S.GROWTH}),
    S.AWAITING_HUMAN: frozenset({S.APPROVED, S.REVISION_REQUESTED, S.REJECTED}),
    S.REVISION_REQUESTED: frozenset({S.DEEP_RESEARCH, S.PRODUCTION, S.GROWTH}),
    S.APPROVED: frozenset({S.PUBLISHED}),
    S.PUBLISHED: frozenset({S.ANALYZED}),
    S.ESCALATED: frozenset(WORKING_STATES),  # a human resumes the run
}


class InvalidTransition(Exception):
    pass


class LoopLimitExceeded(InvalidTransition):
    pass


@dataclass(frozen=True)
class RunContext:
    run_id: UUID
    status: RunStatus = S.CREATED
    version: int = 1  # optimistic-lock counter (runs.version)
    guardian_loops: int = 0


def can_transition(frm: RunStatus, to: RunStatus) -> bool:
    if frm in TERMINAL or frm == to:
        return False
    return to in UNIVERSAL_TARGETS or to in FORWARD_TRANSITIONS.get(frm, frozenset())


def apply_transition(ctx: RunContext, to: RunStatus) -> RunContext:
    """Pure function: returns the next context or raises. Same rules as the SQL function."""
    if not can_transition(ctx.status, to):
        raise InvalidTransition(f"{ctx.status.value} -> {to.value} is not allowed")
    loops = ctx.guardian_loops
    if ctx.status == S.ESCALATED:
        loops = 0  # a human intervened; give the run a fresh loop budget
    elif ctx.status == S.GUARDIAN and to in GUARDIAN_LOOP_TARGETS:
        if loops >= MAX_GUARDIAN_LOOPS:
            raise LoopLimitExceeded(
                f"guardian loop limit ({MAX_GUARDIAN_LOOPS}) reached; escalate instead"
            )
        loops += 1
    return replace(ctx, status=to, version=ctx.version + 1, guardian_loops=loops)


_UPSTREAM_FIRST = (RouteTo.DEEP_RESEARCH, RouteTo.PRODUCTION, RouteTo.GROWTH)


def guardian_target(
    guardian_status: GuardianStatus,
    blocking_routes: Iterable[RouteTo],
    guardian_loops: int,
) -> RunStatus:
    """Where the run goes after a Guardian review.

    Fixes go to the most upstream stage any blocking issue points at, because
    everything downstream of it must be regenerated anyway.
    """
    if guardian_status == GuardianStatus.PASS:
        return S.AWAITING_HUMAN
    if guardian_loops >= MAX_GUARDIAN_LOOPS:
        return S.ESCALATED
    routes = set(blocking_routes)
    for route in _UPSTREAM_FIRST:
        if route in routes:
            return RunStatus(route.value)
    return S.ESCALATED  # failed with no routable issue: a human should look


def approval_target(decision: ApprovalDecision) -> RunStatus:
    return {
        ApprovalDecision.APPROVE: S.APPROVED,
        ApprovalDecision.REQUEST_REVISION: S.REVISION_REQUESTED,
        ApprovalDecision.REJECT: S.REJECTED,
    }[decision]


def should_retry(kind: FailureKind, retries_used: int) -> bool:
    return retries_used < RETRY_LIMITS[kind]


def backoff_seconds(attempt: int, base: float = 2.0, cap: float = 60.0) -> float:
    """Exponential backoff for TOOL_ERROR retries; callers add jitter."""
    if attempt < 1:
        raise ValueError("attempt starts at 1")
    return min(cap, base * 2 ** (attempt - 1))
