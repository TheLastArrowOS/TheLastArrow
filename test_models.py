"""Contract tests. Require pydantic>=2.7 (skipped automatically if it is not installed)."""

import unittest
from datetime import datetime, timezone
from uuid import uuid4

from thelastarrow.enums import (  # stdlib-only, safe to import unconditionally
    ApprovalDecision, ClaimStatus, GuardianStatus, IssueCategory, RouteTo, SceneKind, Severity,
)

try:
    import pydantic  # noqa: F401
    HAVE_PYDANTIC = True
except ImportError:  # pragma: no cover
    HAVE_PYDANTIC = False

if HAVE_PYDANTIC:
    from pydantic import ValidationError
    from thelastarrow.models import (
        STEP_OUTPUT_MODEL, ApprovalRecord, Chapter, ClaimDraft, FetchLog, FetchRecord,
        GrowthOutput, GuardianJudgment, GuardianReport, Issue, LedgerError, ProductionOutput,
        Scene, SourceRef, SyntheticMediaDeclaration, ThumbnailConcept, TitleOption,
        Source, build_claims, classify_tier, derive_claim_status, hash_content,
        claim_publishability, unknown_claim_ids,
    )
    from thelastarrow.state_machine import WORKING_STATES

NOW = datetime(2026, 12, 13, 6, 0, tzinfo=timezone.utc)
PAGE_A = "Global data center electricity demand could double by 2030, the agency said."
PAGE_B = "Analysts expect data centre power use to roughly double by the end of the decade."


def src(url, tier):
    return Source(url=url, tier=tier, retrieved_at=NOW, snippet="x", content_hash=hash_content(url))


def log():
    return FetchLog([
        FetchRecord(url="https://www.iea.gov/report", retrieved_at=NOW, text=PAGE_A),
        FetchRecord(url="https://www.reuters.com/a", retrieved_at=NOW, text=PAGE_B),
    ])


@unittest.skipUnless(HAVE_PYDANTIC, "pydantic not installed")
class LedgerTests(unittest.TestCase):
    def test_status_derivation(self):
        d = derive_claim_status
        self.assertEqual(d([]), ClaimStatus.UNVERIFIED)
        self.assertEqual(d([src("https://blog.example.com/x", 3)]), ClaimStatus.UNVERIFIED)
        self.assertEqual(d([src("https://nasa.gov/a", 1)]), ClaimStatus.SINGLE_SOURCE)
        self.assertEqual(d([src("https://nasa.gov/a", 1), src("https://nasa.gov/b", 1)]), ClaimStatus.SINGLE_SOURCE)
        self.assertEqual(d([src("https://nasa.gov/a", 1), src("https://reuters.com/b", 2)]), ClaimStatus.VERIFIED)
        self.assertEqual(
            d([src("https://nasa.gov/a", 1), src("https://reuters.com/b", 2)], sources_disagree=True),
            ClaimStatus.DISPUTED,
        )

    def test_tiers_by_domain(self):
        self.assertEqual(classify_tier("https://www.nasa.gov/x"), 1)
        self.assertEqual(classify_tier("https://data.worldbank.org/x"), 1)
        self.assertEqual(classify_tier("https://www.reuters.com/x"), 2)
        self.assertEqual(classify_tier("https://random-blog.example/x"), 3)
        self.assertEqual(classify_tier("https://evilnasa.gov.example.com/x"), 3)

    def test_build_claims_ok(self):
        draft = ClaimDraft(
            statement="Data-center power demand may double by 2030.", value=2.0, unit="x", as_of="2030",
            source_refs=[
                SourceRef(url="https://iea.gov/report/", snippet="could double by 2030"),
                SourceRef(url="https://www.reuters.com/a", snippet="roughly   DOUBLE by the end"),
            ],
        )
        # iea.gov is not in the log under that host (www.), so only www.iea.gov was fetched
        with self.assertRaises(LedgerError):
            build_claims([draft], log())
        draft.source_refs[0].url = "https://www.iea.gov/report"
        [claim] = build_claims([draft], log(), start_index=14)
        self.assertEqual(claim.claim_id, "C014")
        self.assertEqual(claim.status, ClaimStatus.VERIFIED)
        self.assertEqual({s.tier for s in claim.sources}, {1, 2})
        self.assertEqual(claim.sources[0].content_hash, hash_content(PAGE_A))

    def test_build_claims_rejects_fabricated_evidence_and_reports_all_errors(self):
        drafts = [
            ClaimDraft(statement="a", source_refs=[SourceRef(url="https://never-fetched.com/x", snippet="s")]),
            ClaimDraft(statement="b", source_refs=[SourceRef(url="https://www.iea.gov/report", snippet="not on the page")]),
        ]
        with self.assertRaises(LedgerError) as cm:
            build_claims(drafts, log())
        msg = str(cm.exception)
        self.assertIn("never fetched", msg)
        self.assertIn("snippet not found", msg)

    def test_value_requires_unit_and_llm_cannot_set_status(self):
        s = src("https://nasa.gov/a", 1)
        with self.assertRaises(ValidationError):
            from thelastarrow.models import Claim
            Claim(claim_id="C001", statement="x", value=1.0, sources=[s])
        from thelastarrow.models import Claim
        c = Claim(claim_id="C001", statement="x", sources=[s], status=ClaimStatus.VERIFIED)
        self.assertEqual(c.status, ClaimStatus.SINGLE_SOURCE)  # overridden by derivation

    def test_publishability_policy(self):
        from thelastarrow.models import Claim
        one_t1 = Claim(claim_id="C001", statement="x", sources=[src("https://nasa.gov/a", 1)])
        one_t2 = Claim(claim_id="C002", statement="x", sources=[src("https://reuters.com/a", 2)])
        contested = Claim(claim_id="C003", statement="x", contested=True, sources=[src("https://nasa.gov/a", 1)])
        self.assertTrue(claim_publishability(one_t1)[0])
        self.assertFalse(claim_publishability(one_t2)[0])
        self.assertFalse(claim_publishability(contested)[0])

    def test_unknown_claim_ids(self):
        from thelastarrow.models import Claim
        c = Claim(claim_id="C001", statement="x", sources=[src("https://nasa.gov/a", 1)])
        self.assertEqual(unknown_claim_ids(["C001", "C099"], [c]), {"C099"})


def scene(n, kind=SceneKind.FACTUAL, claims=("C001",)):
    return dict(scene=n, kind=kind, narration="text", claim_ids=list(claims), visuals=["server racks"], duration_sec=8)


@unittest.skipUnless(HAVE_PYDANTIC, "pydantic not installed")
class ProductionTests(unittest.TestCase):
    def test_factual_scene_needs_claim(self):
        with self.assertRaises(ValidationError):
            Scene(**scene(1, claims=()))
        Scene(**scene(1, kind=SceneKind.HOOK, claims=()))

    def test_scenes_must_be_sequential(self):
        ok = ProductionOutput(working_title="t", logline="l", scenes=[scene(1), scene(2)])
        self.assertEqual(ok.total_runtime_sec, 16)
        self.assertEqual(ok.referenced_claim_ids(), {"C001"})
        with self.assertRaises(ValidationError):
            ProductionOutput(working_title="t", logline="l", scenes=[scene(1), scene(3)])

    def test_extra_fields_rejected(self):
        with self.assertRaises(ValidationError):
            Scene(**scene(1), invented_field="x")

    def test_major_version_mismatch_rejected(self):
        with self.assertRaises(ValidationError):
            ProductionOutput(schema_version="2.0.0", working_title="t", logline="l", scenes=[scene(1)])


def growth(**over):
    base = dict(
        titles=[dict(text=f"Title {i}") for i in range(10)],
        thumbnails=[dict(concept="c", visual_description="v") for _ in range(5)],
        selected_title_index=0, selected_thumbnail_index=0, description="d",
        chapters=[dict(start_sec=0, title="a"), dict(start_sec=30, title="b"), dict(start_sec=90, title="c")],
        shorts_hooks=["h"], synthetic_media=dict(required=False),
    )
    base.update(over)
    return base


@unittest.skipUnless(HAVE_PYDANTIC, "pydantic not installed")
class GrowthTests(unittest.TestCase):
    def test_valid(self):
        GrowthOutput(**growth())

    def test_bad_inputs(self):
        for name, over in {
            "title index": dict(selected_title_index=10),
            "thumb index": dict(selected_thumbnail_index=5),
            "chapter 0": dict(chapters=[dict(start_sec=5, title="a"), dict(start_sec=30, title="b"), dict(start_sec=90, title="c")]),
            "chapter gap": dict(chapters=[dict(start_sec=0, title="a"), dict(start_sec=5, title="b"), dict(start_sec=90, title="c")]),
            "tags": dict(tags=["x" * 60] * 10),
            "title len": dict(titles=[dict(text="x" * 101)] * 10),
        }.items():
            with self.subTest(name), self.assertRaises(ValidationError):
                GrowthOutput(**growth(**over))


def issue(sev, cat=IssueCategory.NO_CORROBORATION, route=RouteTo.DEEP_RESEARCH):
    return Issue(severity=sev, category=cat, reason="r", route_to=route)


@unittest.skipUnless(HAVE_PYDANTIC, "pydantic not installed")
class GuardianTests(unittest.TestCase):
    def report(self, rule=(), judg=()):
        return GuardianReport(run_id=uuid4(), reviewer_model="m", script_revision=1, package_revision=1,
                              rule_issues=list(rule), judgment_issues=list(judg))

    def test_status_is_derived_never_declared(self):
        self.assertEqual(self.report().status, GuardianStatus.PASS)
        self.assertEqual(self.report([issue(Severity.MINOR)]).status, GuardianStatus.PASS)
        self.assertEqual(self.report([issue(Severity.MAJOR)]).status, GuardianStatus.FAIL)
        self.assertEqual(self.report(judg=[issue(Severity.CRITICAL, IssueCategory.DEFAMATION, RouteTo.PRODUCTION)]).status,
                         GuardianStatus.FAIL)
        forced = GuardianReport(run_id=uuid4(), reviewer_model="m", script_revision=1, package_revision=1,
                                rule_issues=[issue(Severity.CRITICAL)], status="pass")
        self.assertEqual(forced.status, GuardianStatus.FAIL)

    def test_llm_cannot_raise_rule_categories(self):
        with self.assertRaises(ValidationError):
            GuardianJudgment(issues=[issue(Severity.MAJOR, IssueCategory.NO_CORROBORATION)])
        GuardianJudgment(issues=[issue(Severity.MAJOR, IssueCategory.TONE, RouteTo.PRODUCTION)])


@unittest.skipUnless(HAVE_PYDANTIC, "pydantic not installed")
class MiscTests(unittest.TestCase):
    def test_revision_requires_target(self):
        base = dict(run_id=uuid4(), package_id=uuid4(), decided_by="me")
        ApprovalRecord(**base, decision=ApprovalDecision.APPROVE)
        ApprovalRecord(**base, decision=ApprovalDecision.REQUEST_REVISION, revise_from=RouteTo.PRODUCTION)
        with self.assertRaises(ValidationError):
            ApprovalRecord(**base, decision=ApprovalDecision.REQUEST_REVISION)
        with self.assertRaises(ValidationError):
            ApprovalRecord(**base, decision=ApprovalDecision.APPROVE, revise_from=RouteTo.GROWTH)

    def test_every_working_state_has_an_output_model(self):
        self.assertEqual(set(STEP_OUTPUT_MODEL), set(WORKING_STATES))


if __name__ == "__main__":
    unittest.main()
