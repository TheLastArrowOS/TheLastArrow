"""TheLastArrow OS contracts (schema v1).

Design rules
------------
1. LLMs emit *drafts*; code derives everything checkable.
   - ClaimDraft  -> Claim            (tier, hash, status, IDs assigned in code)
   - GuardianJudgment + rule issues -> GuardianReport (pass/fail derived)
2. LLM output never contains IDs the system owns (run_id, claim_id on new claims).
   The only IDs an LLM writes are references to claims already in the ledger.
3. extra="forbid" everywhere: invented fields fail validation and trigger a retry.
4. Every stored payload carries schema_version; a major-version mismatch is rejected.
"""

import hashlib
import re
from collections.abc import Iterable, Mapping
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any
from urllib.parse import urlparse, urlunparse
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .enums import (
    JUDGMENT_CATEGORIES,
    ApprovalDecision,
    ClaimStatus,
    GuardianStatus,
    IssueCategory,
    Level,
    RouteTo,
    RunStatus,
    SceneKind,
    Severity,
    StepStatus,
)

SCHEMA_VERSION = "1.0.0"

ClaimId = Annotated[str, Field(pattern=r"^C\d{3,}$")]
Score = Annotated[int, Field(ge=0, le=100)]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Payload(Contract):
    """Base for every top-level stored / handed-off document."""

    schema_version: str = SCHEMA_VERSION

    @field_validator("schema_version")
    @classmethod
    def _same_major(cls, v: str) -> str:
        if v.split(".")[0] != SCHEMA_VERSION.split(".")[0]:
            raise ValueError(f"unsupported schema major version {v!r} (expected {SCHEMA_VERSION})")
        return v


# --------------------------------------------------------------------------- #
# URL + source helpers
# --------------------------------------------------------------------------- #

# Edit these registries to match your editorial standards. Tier is decided by
# DOMAIN in code, never by the LLM.
#   1 = primary / authoritative (governments, intergovernmental bodies, filings, peer-reviewed)
#   2 = reputable secondary (wire services, major outlets, preprints, company announcements)
#   3 = everything else (blogs, social, aggregators, unknown)
TIER_1_SUFFIXES = (".gov", ".gov.uk", ".gov.in", ".europa.eu", ".mil")
TIER_1_DOMAINS = frozenset(
    {
        "who.int", "un.org", "imf.org", "worldbank.org", "oecd.org", "esa.int",
        "nasa.gov", "sec.gov", "nature.com", "science.org", "thelancet.com", "nejm.org",
    }
)
TIER_2_DOMAINS = frozenset(
    {
        "reuters.com", "apnews.com", "bloomberg.com", "ft.com", "wsj.com", "nytimes.com",
        "bbc.com", "bbc.co.uk", "economist.com", "arxiv.org", "ssrn.com",
        "openai.com", "anthropic.com", "deepmind.google",
    }
)


def normalize_url(url: str) -> str:
    p = urlparse(url.strip())
    if p.scheme.lower() not in ("http", "https") or not p.netloc:
        raise ValueError(f"not an http(s) URL: {url!r}")
    path = p.path.rstrip("/") or "/"
    return urlunparse((p.scheme.lower(), p.netloc.lower(), path, p.params, p.query, ""))


def hostname(url: str) -> str:
    return (urlparse(url).hostname or "").removeprefix("www.")


def registrable_domain(host: str) -> str:
    """Approximate eTLD+1. Good enough for 'are these two sources the same site?'.

    Limitation: syndicated/wire copy (e.g. an AP story republished by a newspaper)
    looks independent here but is not. Treat corroboration as necessary, not sufficient.
    """
    labels = host.split(".")
    if len(labels) >= 3 and len(labels[-1]) == 2 and labels[-2] in {"co", "com", "gov", "org", "ac", "net"}:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def _domain_match(host: str, domain: str) -> bool:
    return host == domain or host.endswith("." + domain)


def classify_tier(url: str) -> int:
    host = hostname(url)
    if host.endswith(TIER_1_SUFFIXES) or any(_domain_match(host, d) for d in TIER_1_DOMAINS):
        return 1
    if any(_domain_match(host, d) for d in TIER_2_DOMAINS):
        return 2
    return 3


def hash_content(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- #
# Fetch log (tool layer) -> evidence the ledger can be checked against
# --------------------------------------------------------------------------- #


class FetchRecord(Contract):
    """What the fetch tool actually retrieved. Written by code, never by an LLM."""

    url: str
    retrieved_at: datetime
    text: str

    @field_validator("url")
    @classmethod
    def _url(cls, v: str) -> str:
        return normalize_url(v)

    @field_validator("retrieved_at")
    @classmethod
    def _aware(cls, v: datetime) -> datetime:
        if v.tzinfo is None:
            raise ValueError("retrieved_at must be timezone-aware")
        return v

    @property
    def content_hash(self) -> str:
        return hash_content(self.text)


class FetchLog:
    """In-memory map of pages fetched during a research step."""

    def __init__(self, records: Iterable[FetchRecord] = ()):
        self._by_url: dict[str, FetchRecord] = {}
        for r in records:
            self.add(r)

    def add(self, record: FetchRecord) -> None:
        self._by_url[record.url] = record

    def get(self, url: str) -> FetchRecord | None:
        try:
            return self._by_url.get(normalize_url(url))
        except ValueError:
            return None


# --------------------------------------------------------------------------- #
# Claim ledger
# --------------------------------------------------------------------------- #


class Source(Contract):
    url: str
    tier: int = Field(ge=1, le=3)
    retrieved_at: datetime
    snippet: str = Field(min_length=1, max_length=600)
    content_hash: str = Field(pattern=r"^[0-9a-f]{64}$")

    @field_validator("url")
    @classmethod
    def _url(cls, v: str) -> str:
        return normalize_url(v)

    @field_validator("retrieved_at")
    @classmethod
    def _aware(cls, v: datetime) -> datetime:
        if v.tzinfo is None:
            raise ValueError("retrieved_at must be timezone-aware")
        return v

    @property
    def domain(self) -> str:
        return registrable_domain(hostname(self.url))


def derive_claim_status(sources: list[Source], *, sources_disagree: bool = False) -> ClaimStatus:
    """Deterministic. No LLM-reported confidence involved."""
    if not sources:
        return ClaimStatus.UNVERIFIED
    if sources_disagree:
        return ClaimStatus.DISPUTED
    if min(s.tier for s in sources) == 3:
        return ClaimStatus.UNVERIFIED
    if len({s.domain for s in sources}) >= 2:
        return ClaimStatus.VERIFIED
    return ClaimStatus.SINGLE_SOURCE


class Claim(Contract):
    claim_id: ClaimId
    statement: str = Field(min_length=1)
    value: float | None = None  # structured so narration numbers can be checked
    unit: str | None = None
    as_of: str | None = None  # "2030", "Q3 2025", "2026-01-15"
    contested: bool = False  # topic is politically/scientifically contested
    sources_disagree: bool = False
    sources: list[Source] = Field(min_length=1)
    status: ClaimStatus = ClaimStatus.UNVERIFIED  # always recomputed below

    @model_validator(mode="after")
    def _derive(self) -> "Claim":
        if self.value is not None and not self.unit:
            raise ValueError("unit is required when value is set")
        self.status = derive_claim_status(self.sources, sources_disagree=self.sources_disagree)
        return self

    @property
    def best_tier(self) -> int:
        return min(s.tier for s in self.sources)


def claim_publishability(claim: Claim) -> tuple[bool, str]:
    """Policy used by Guardian's deterministic rules. Returns (ok, reason_if_not)."""
    if claim.status == ClaimStatus.DISPUTED:
        return False, "sources disagree; cannot be stated as fact"
    if claim.status == ClaimStatus.UNVERIFIED:
        return False, "no source above tier 3"
    if claim.status == ClaimStatus.SINGLE_SOURCE and (claim.contested or claim.best_tier > 1):
        return False, "needs a second independent source (contested or non-primary)"
    return True, ""


class SourceRef(Contract):
    """What the research LLM emits for each source: a URL it fetched + a verbatim snippet."""

    url: str
    snippet: str = Field(min_length=1, max_length=600)


class ClaimDraft(Contract):
    statement: str = Field(min_length=1)
    value: float | None = None
    unit: str | None = None
    as_of: str | None = None
    contested: bool = False
    sources_disagree: bool = False
    source_refs: list[SourceRef] = Field(min_length=1)


class LedgerError(ValueError):
    """Raised with *all* problems found, so one retry prompt can fix them together."""


def _norm_text(s: str) -> str:
    return " ".join(s.split()).casefold()


def build_claims(drafts: list[ClaimDraft], fetched: FetchLog, *, start_index: int = 1) -> list[Claim]:
    """Turn LLM drafts into ledger claims.

    Rejects any source URL that was not actually fetched, and any snippet that does
    not appear verbatim (whitespace/case-insensitive) in the fetched page. This is
    what stops fabricated URLs and fabricated evidence.
    """
    claims: list[Claim] = []
    errors: list[str] = []
    for i, d in enumerate(drafts, start_index):
        label = f"draft #{i - start_index + 1} ({d.statement[:50]!r})"
        sources: list[Source] = []
        seen: set[str] = set()
        for ref in d.source_refs:
            rec = fetched.get(ref.url)
            if rec is None:
                errors.append(f"{label}: URL was never fetched: {ref.url}")
                continue
            if rec.url in seen:
                continue
            if _norm_text(ref.snippet) not in _norm_text(rec.text):
                errors.append(f"{label}: snippet not found in fetched page {rec.url}")
                continue
            seen.add(rec.url)
            sources.append(
                Source(
                    url=rec.url,
                    tier=classify_tier(rec.url),
                    retrieved_at=rec.retrieved_at,
                    snippet=ref.snippet,
                    content_hash=rec.content_hash,
                )
            )
        if not sources:
            errors.append(f"{label}: no valid sources remain")
            continue
        claims.append(
            Claim(
                claim_id=f"C{i:03d}",
                statement=d.statement,
                value=d.value,
                unit=d.unit,
                as_of=d.as_of,
                contested=d.contested,
                sources_disagree=d.sources_disagree,
                sources=sources,
            )
        )
    if errors:
        raise LedgerError("; ".join(errors))
    return claims


def unknown_claim_ids(referenced: Iterable[str], ledger: Iterable[Claim]) -> set[str]:
    return set(referenced) - {c.claim_id for c in ledger}


# --------------------------------------------------------------------------- #
# Stage 1: topic scan (RESEARCH)
# --------------------------------------------------------------------------- #


class TopicIdea(Contract):
    title: str = Field(min_length=1)
    summary: str = Field(min_length=1)
    recommended_angle: str = Field(min_length=1)
    virality_heuristic: Score  # a heuristic; recalibrate against your own analytics
    evergreen_score: Score
    search_demand: Level
    competition: Level
    risk_level: Level
    lead_urls: list[str] = Field(min_length=1)  # leads only; not evidence


class TopicScanOutput(Payload):
    ideas: list[TopicIdea] = Field(min_length=5, max_length=30)


# --------------------------------------------------------------------------- #
# Stage 2: deep research (DEEP_RESEARCH)
# --------------------------------------------------------------------------- #


class DeepResearchDraft(Payload):
    """LLM output. Claims are drafts; build_claims() turns them into ledger rows."""

    summary: str = Field(min_length=1)
    recommended_angle: str = Field(min_length=1)
    open_questions: list[str] = []
    claims: list[ClaimDraft] = Field(min_length=5)


class ResearchBrief(Payload):
    """What downstream agents receive. Built by code from DeepResearchDraft + ledger."""

    run_id: UUID
    topic: str
    summary: str
    recommended_angle: str
    open_questions: list[str] = []
    claims: list[Claim] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique_ids(self) -> "ResearchBrief":
        ids = [c.claim_id for c in self.claims]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate claim_id in brief")
        return self

    def claim_index(self) -> dict[str, Claim]:
        return {c.claim_id: c for c in self.claims}


# --------------------------------------------------------------------------- #
# Stage 3: production (PRODUCTION)
# --------------------------------------------------------------------------- #


class Scene(Contract):
    scene: int = Field(ge=1)
    kind: SceneKind
    narration: str = Field(min_length=1)
    claim_ids: list[ClaimId] = []
    on_screen_text: list[str] = []
    visuals: list[str] = Field(min_length=1)
    b_roll_keywords: list[str] = []
    ai_image_prompts: list[str] = []
    editing_notes: str = ""
    duration_sec: float = Field(gt=0)  # voice-over timing
    asset_ids: list[UUID] = []  # rows in `assets` (licensed footage / music)

    @model_validator(mode="after")
    def _factual_scenes_cite(self) -> "Scene":
        if self.kind == SceneKind.FACTUAL and not self.claim_ids:
            raise ValueError(f"scene {self.scene}: factual scenes must cite at least one claim_id")
        if len(self.claim_ids) != len(set(self.claim_ids)):
            raise ValueError(f"scene {self.scene}: duplicate claim_ids")
        return self


class ProductionOutput(Payload):
    working_title: str = Field(min_length=1)
    logline: str = Field(min_length=1)
    scenes: list[Scene] = Field(min_length=1)

    @model_validator(mode="after")
    def _sequential(self) -> "ProductionOutput":
        nums = [s.scene for s in self.scenes]
        if nums != list(range(1, len(nums) + 1)):
            raise ValueError("scene numbers must run 1..n in order")
        return self

    @property
    def total_runtime_sec(self) -> float:
        return sum(s.duration_sec for s in self.scenes)

    def referenced_claim_ids(self) -> set[str]:
        return {cid for s in self.scenes for cid in s.claim_ids}


# --------------------------------------------------------------------------- #
# Stage 4: growth / packaging (GROWTH)
# --------------------------------------------------------------------------- #


class TitleOption(Contract):
    text: str = Field(min_length=1, max_length=100)  # YouTube title limit
    rationale: str = ""
    claim_ids: list[ClaimId] = []  # titles that state a fact must cite it


class ThumbnailConcept(Contract):
    concept: str = Field(min_length=1)
    text_overlay: str = Field(default="", max_length=40)
    visual_description: str = Field(min_length=1)
    emotion: str = ""
    claim_ids: list[ClaimId] = []


class Chapter(Contract):
    start_sec: int = Field(ge=0)
    title: str = Field(min_length=1, max_length=100)


class SyntheticMediaDeclaration(Contract):
    """Drives YouTube's altered/synthetic-content disclosure. Guardian verifies it."""

    required: bool
    notes: str = ""


class GrowthOutput(Payload):
    # Counts are lower than the "20 titles / 10 thumbnails" spec to avoid pointless
    # retries when a model returns 18. Tune to taste.
    titles: list[TitleOption] = Field(min_length=10, max_length=30)
    thumbnails: list[ThumbnailConcept] = Field(min_length=5, max_length=15)
    selected_title_index: int = Field(ge=0)
    selected_thumbnail_index: int = Field(ge=0)
    description: str = Field(min_length=1, max_length=5000)
    tags: list[str] = []
    chapters: list[Chapter] = Field(min_length=3)
    pinned_comment: str = ""
    suggested_publish_at: datetime | None = None
    community_post: str = ""
    shorts_hooks: list[str] = Field(min_length=1, max_length=10)
    synthetic_media: SyntheticMediaDeclaration

    @model_validator(mode="after")
    def _consistency(self) -> "GrowthOutput":
        if self.selected_title_index >= len(self.titles):
            raise ValueError("selected_title_index out of range")
        if self.selected_thumbnail_index >= len(self.thumbnails):
            raise ValueError("selected_thumbnail_index out of range")
        if self.tags and sum(len(t) for t in self.tags) + len(self.tags) - 1 > 500:
            raise ValueError("tags exceed YouTube's 500-character total")
        if self.chapters[0].start_sec != 0:
            raise ValueError("first chapter must start at 0")
        for prev, cur in zip(self.chapters, self.chapters[1:]):
            if cur.start_sec - prev.start_sec < 10:
                raise ValueError("chapters must be strictly ascending and at least 10s apart")
        return self

    def referenced_claim_ids(self) -> set[str]:
        ids = {cid for t in self.titles for cid in t.claim_ids}
        ids |= {cid for t in self.thumbnails for cid in t.claim_ids}
        return ids


# --------------------------------------------------------------------------- #
# Stage 5: Brand Guardian (GUARDIAN)
# --------------------------------------------------------------------------- #


class Issue(Contract):
    severity: Severity
    category: IssueCategory
    reason: str = Field(min_length=1)
    suggested_fix: str = ""
    route_to: RouteTo
    scene: int | None = None
    claim_id: ClaimId | None = None


class GuardianJudgment(Payload):
    """LLM output: judgment calls only. Fact/number/source checks are code (guardian rules)."""

    reviewer_notes: str = ""
    issues: list[Issue] = []

    @model_validator(mode="after")
    def _judgment_only(self) -> "GuardianJudgment":
        bad = [i.category.value for i in self.issues if i.category not in JUDGMENT_CATEGORIES]
        if bad:
            raise ValueError(f"LLM reviewer may not raise rule categories: {sorted(set(bad))}")
        return self


class GuardianReport(Payload):
    """Stored report. status is derived; the LLM never decides pass/fail."""

    run_id: UUID
    reviewer_model: str
    script_revision: int = Field(ge=1)
    package_revision: int = Field(ge=1)
    rule_issues: list[Issue] = []
    judgment_issues: list[Issue] = []
    status: GuardianStatus = GuardianStatus.PASS  # always recomputed below

    @model_validator(mode="after")
    def _derive(self) -> "GuardianReport":
        self.status = GuardianStatus.FAIL if self.blocking_issues else GuardianStatus.PASS
        return self

    @property
    def issues(self) -> list[Issue]:
        return [*self.rule_issues, *self.judgment_issues]

    @property
    def blocking_issues(self) -> list[Issue]:
        return [i for i in self.issues if i.severity in (Severity.CRITICAL, Severity.MAJOR)]


# --------------------------------------------------------------------------- #
# Human approval, analytics, audit
# --------------------------------------------------------------------------- #


class ApprovalRecord(Contract):
    run_id: UUID
    package_id: UUID
    decision: ApprovalDecision
    decided_by: str = Field(min_length=1)
    notes: str = ""
    revise_from: RouteTo | None = None

    @model_validator(mode="after")
    def _revise_target(self) -> "ApprovalRecord":
        wants = self.decision == ApprovalDecision.REQUEST_REVISION
        if wants != (self.revise_from is not None):
            raise ValueError("revise_from is required for, and only for, request_revision")
        return self


class ChannelBaseline(Contract):
    """Historical medians from the channel_baseline view. Shown on the approval card
    instead of invented CTR / watch-time predictions."""

    n_videos: int = Field(ge=0)
    median_ctr: float | None = None
    median_avd_sec: float | None = None


class ApprovalCard(Contract):
    run_id: UUID
    topic: str
    selected_title: str
    guardian_status: GuardianStatus
    minor_issues: list[Issue] = []
    claims_total: int
    claims_verified: int
    baseline: ChannelBaseline | None = None  # context, not a forecast


class AnalyticsSnapshot(Contract):
    youtube_video_id: str
    snapshot_date: date
    impressions: int = Field(ge=0)
    ctr: float = Field(ge=0, le=1)
    views: int = Field(ge=0)
    watch_time_minutes: float = Field(ge=0)
    avg_view_duration_sec: float = Field(ge=0)
    avg_view_pct: float = Field(ge=0, le=100)
    rpm: float | None = None
    subs_gained: int = 0
    returning_viewers: int | None = None
    retention_curve: list[float] | None = None


class StepRecord(Contract):
    """One row of run_steps: the audit trail for every agent call."""

    run_id: UUID
    step: RunStatus
    attempt: int = Field(ge=1)
    status: StepStatus
    model: str
    prompt_version: str
    schema_version: str = SCHEMA_VERSION
    input: dict[str, Any]
    output: dict[str, Any] | None = None
    error: str | None = None
    tokens_in: int | None = None
    tokens_out: int | None = None
    cost_usd: Decimal = Decimal("0")
    latency_ms: int | None = None


# Which model validates each step's raw LLM output.
STEP_OUTPUT_MODEL: Mapping[RunStatus, type[Payload]] = {
    RunStatus.RESEARCH: TopicScanOutput,
    RunStatus.DEEP_RESEARCH: DeepResearchDraft,
    RunStatus.PRODUCTION: ProductionOutput,
    RunStatus.GROWTH: GrowthOutput,
    RunStatus.GUARDIAN: GuardianJudgment,
}
