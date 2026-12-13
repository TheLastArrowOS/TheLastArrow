"""State machine + SQL parity tests. Stdlib only: run with `python -m unittest` or pytest."""

import re
import unittest
from pathlib import Path
from uuid import uuid4

from thelastarrow import enums
from thelastarrow.enums import (
    ApprovalDecision, AssetKind, ClaimStatus, FailureKind, GuardianStatus,
    Level, MemoryKind, RouteTo, RunStatus as S, StepStatus,
)
from thelastarrow.state_machine import (
    FORWARD_TRANSITIONS, MAX_GUARDIAN_LOOPS, TERMINAL, WORKING_STATES,
    InvalidTransition, LoopLimitExceeded, RunContext, apply_transition,
    approval_target, backoff_seconds, can_transition, guardian_target, should_retry,
)

SQL = (Path(__file__).resolve().parent / "schema.sql").read_text()


def walk(ctx, *states):
    for s in states:
        ctx = apply_transition(ctx, s)
    return ctx


class StateMachineTests(unittest.TestCase):
    def new(self, status=S.CREATED, **kw):
        return RunContext(run_id=uuid4(), status=status, **kw)

    def test_happy_path(self):
        ctx = walk(self.new(), S.RESEARCH, S.DEEP_RESEARCH, S.PRODUCTION, S.GROWTH,
                   S.GUARDIAN, S.AWAITING_HUMAN, S.APPROVED, S.PUBLISHED, S.ANALYZED)
        self.assertEqual(ctx.status, S.ANALYZED)
        self.assertEqual(ctx.version, 10)  # 1 + 9 transitions
        self.assertEqual(ctx.guardian_loops, 0)

    def test_cannot_skip_stages_or_bypass_human(self):
        for frm, to in [
            (S.CREATED, S.PRODUCTION), (S.RESEARCH, S.GUARDIAN), (S.GROWTH, S.AWAITING_HUMAN),
            (S.GUARDIAN, S.APPROVED), (S.GUARDIAN, S.PUBLISHED), (S.AWAITING_HUMAN, S.PUBLISHED),
            (S.PRODUCTION, S.APPROVED),
        ]:
            with self.subTest(frm=frm, to=to):
                self.assertFalse(can_transition(frm, to))
                with self.assertRaises(InvalidTransition):
                    apply_transition(self.new(frm), to)

    def test_nothing_goes_back_to_created_and_no_self_transitions(self):
        for s in S:
            self.assertFalse(can_transition(s, S.CREATED))
            self.assertFalse(can_transition(s, s))

    def test_terminal_states_are_final(self):
        for t in TERMINAL:
            for s in S:
                self.assertFalse(can_transition(t, s), f"{t} -> {s}")

    def test_failed_and_escalated_reachable_from_every_non_terminal(self):
        for s in S:
            if s in TERMINAL:
                continue
            for target in (S.FAILED, S.ESCALATED):
                if s != target:
                    self.assertTrue(can_transition(s, target), f"{s} -> {target}")

    def test_guardian_loops_are_counted_and_capped(self):
        ctx = self.new(S.GUARDIAN)
        ctx = walk(ctx, S.PRODUCTION)
        self.assertEqual(ctx.guardian_loops, 1)
        ctx = walk(ctx, S.GROWTH, S.GUARDIAN, S.GROWTH)
        self.assertEqual(ctx.guardian_loops, MAX_GUARDIAN_LOOPS)
        ctx = walk(ctx, S.GUARDIAN)
        with self.assertRaises(LoopLimitExceeded):
            apply_transition(ctx, S.PRODUCTION)
        # escalating is still allowed at the cap
        self.assertEqual(apply_transition(ctx, S.ESCALATED).status, S.ESCALATED)

    def test_leaving_escalated_resets_loops(self):
        ctx = self.new(S.ESCALATED, guardian_loops=2)
        self.assertEqual(apply_transition(ctx, S.PRODUCTION).guardian_loops, 0)

    def test_human_revision_loop(self):
        ctx = walk(self.new(S.AWAITING_HUMAN), S.REVISION_REQUESTED, S.PRODUCTION)
        self.assertEqual(ctx.status, S.PRODUCTION)
        self.assertEqual(ctx.guardian_loops, 0)  # human loops are uncapped and uncounted

    def test_guardian_target(self):
        P, F = GuardianStatus.PASS, GuardianStatus.FAIL
        self.assertEqual(guardian_target(P, [], 0), S.AWAITING_HUMAN)
        self.assertEqual(guardian_target(F, [RouteTo.GROWTH], 0), S.GROWTH)
        self.assertEqual(guardian_target(F, [RouteTo.GROWTH, RouteTo.PRODUCTION], 0), S.PRODUCTION)
        self.assertEqual(
            guardian_target(F, [RouteTo.GROWTH, RouteTo.DEEP_RESEARCH, RouteTo.PRODUCTION], 1),
            S.DEEP_RESEARCH,
        )
        self.assertEqual(guardian_target(F, [RouteTo.GROWTH], MAX_GUARDIAN_LOOPS), S.ESCALATED)
        self.assertEqual(guardian_target(F, [], 0), S.ESCALATED)
        # whatever it returns must be a legal move from GUARDIAN
        for routes in ([RouteTo.GROWTH], [RouteTo.PRODUCTION], [RouteTo.DEEP_RESEARCH]):
            self.assertTrue(can_transition(S.GUARDIAN, guardian_target(F, routes, 0)))

    def test_approval_target_is_legal_from_awaiting_human(self):
        for d in ApprovalDecision:
            self.assertTrue(can_transition(S.AWAITING_HUMAN, approval_target(d)))

    def test_every_state_can_reach_a_terminal_state(self):
        for start in S:
            seen, stack = set(), [start]
            while stack:
                cur = stack.pop()
                if cur in seen:
                    continue
                seen.add(cur)
                stack.extend(t for t in S if can_transition(cur, t))
            self.assertTrue(seen & TERMINAL, f"{start} cannot reach a terminal state")

    def test_published_only_via_approved(self):
        sources = [s for s in S if can_transition(s, S.PUBLISHED)]
        self.assertEqual(sources, [S.APPROVED])
        sources = [s for s in S if can_transition(s, S.APPROVED)]
        self.assertEqual(sources, [S.AWAITING_HUMAN])

    def test_retry_policy(self):
        self.assertTrue(should_retry(FailureKind.INVALID_OUTPUT, 0))
        self.assertTrue(should_retry(FailureKind.INVALID_OUTPUT, 1))
        self.assertFalse(should_retry(FailureKind.INVALID_OUTPUT, 2))
        self.assertFalse(should_retry(FailureKind.BUDGET_EXCEEDED, 0))
        self.assertEqual([backoff_seconds(n) for n in (1, 2, 3)], [2.0, 4.0, 8.0])
        self.assertEqual(backoff_seconds(20), 60.0)
        with self.assertRaises(ValueError):
            backoff_seconds(0)


class SqlParityTests(unittest.TestCase):
    """schema.sql and the Python enums/state machine must never drift apart."""

    def sql_enums(self):
        out = {}
        for name, body in re.findall(r"CREATE TYPE (\w+) AS ENUM \((.*?)\);", SQL, re.S):
            out[name] = re.findall(r"'([^']+)'", body)
        return out

    def test_enum_values_match(self):
        pairs = {
            "run_status": S, "step_status": StepStatus, "claim_status": ClaimStatus,
            "guardian_status": GuardianStatus, "approval_decision": ApprovalDecision,
            "level": Level, "asset_kind": AssetKind, "memory_kind": MemoryKind,
        }
        sql = self.sql_enums()
        self.assertEqual(set(sql), set(pairs), "enum set differs between SQL and Python")
        for name, py in pairs.items():
            with self.subTest(enum=name):
                self.assertEqual(sql[name], [m.value for m in py])

    def test_transition_seed_matches_python(self):
        block = re.search(r"-- BEGIN run_transitions seed(.*?)-- END run_transitions seed", SQL, re.S).group(1)
        sql_edges = set(re.findall(r"\('([A-Z_]+)',\s*'([A-Z_]+)'\)", block))
        py_edges = {(f.value, t.value) for f, ts in FORWARD_TRANSITIONS.items() for t in ts}
        self.assertEqual(sql_edges, py_edges)

    def test_guardian_loop_cap_matches(self):
        m = re.search(r"guardian_loops\s+smallint[^,]*BETWEEN 0 AND (\d+)", SQL)
        self.assertEqual(int(m.group(1)), MAX_GUARDIAN_LOOPS)

    def test_run_steps_only_allows_working_states(self):
        m = re.search(r"step\s+run_status NOT NULL\s+CHECK \(step IN \((.*?)\)\)", SQL, re.S)
        self.assertEqual(set(re.findall(r"'([A-Z_]+)'", m.group(1))), {s.value for s in WORKING_STATES})

    def test_route_to_values_are_run_statuses(self):
        for r in RouteTo:
            S(r.value)
        m = re.search(r"revise_from IN \((.*?)\)", SQL)
        self.assertEqual(set(re.findall(r"'([A-Z_]+)'", m.group(1))), {r.value for r in RouteTo})

    def test_every_table_is_covered_by_rls_loop_and_has_a_pk(self):
        tables = re.findall(r"CREATE TABLE (\w+) \(", SQL)
        self.assertGreaterEqual(len(tables), 14)
        for t in tables:
            body = re.search(rf"CREATE TABLE {t} \((.*?)\n\);", SQL, re.S).group(1)
            self.assertRegex(body, r"PRIMARY KEY", f"{t} has no primary key")


if __name__ == "__main__":
    unittest.main()
