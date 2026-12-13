"""Shared enums. Stdlib only, so the state machine has no third-party imports.

Every enum that is also a Postgres enum type is mirrored in schema.sql;
tests/test_foundation.py fails if the two drift apart.
"""

from enum import Enum


class RunStatus(str, Enum):
    CREATED = "CREATED"
    RESEARCH = "RESEARCH"
    DEEP_RESEARCH = "DEEP_RESEARCH"
    PRODUCTION = "PRODUCTION"
    GROWTH = "GROWTH"
    GUARDIAN = "GUARDIAN"
    AWAITING_HUMAN = "AWAITING_HUMAN"
    REVISION_REQUESTED = "REVISION_REQUESTED"
    APPROVED = "APPROVED"
    PUBLISHED = "PUBLISHED"
    ANALYZED = "ANALYZED"
    REJECTED = "REJECTED"
    FAILED = "FAILED"
    ESCALATED = "ESCALATED"


class StepStatus(str, Enum):
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    INVALID_OUTPUT = "INVALID_OUTPUT"  # failed schema validation -> retryable
    ERROR = "ERROR"  # tool / API / timeout failure


class ClaimStatus(str, Enum):
    VERIFIED = "verified"
    SINGLE_SOURCE = "single_source"
    DISPUTED = "disputed"
    UNVERIFIED = "unverified"


class GuardianStatus(str, Enum):
    PASS = "pass"
    FAIL = "fail"


class Severity(str, Enum):
    CRITICAL = "critical"
    MAJOR = "major"
    MINOR = "minor"
    INFO = "info"


class IssueCategory(str, Enum):
    # Produced by deterministic rules in code
    UNKNOWN_CLAIM_ID = "unknown_claim_id"
    UNCITED_ASSERTION = "uncited_assertion"
    WEAK_SOURCE = "weak_source"
    NO_CORROBORATION = "no_corroboration"
    DISPUTED_CLAIM = "disputed_claim"
    NUMBER_MISMATCH = "number_mismatch"
    LICENSING = "licensing"
    SYNTHETIC_DISCLOSURE = "synthetic_disclosure"
    # Produced by the LLM reviewer (judgment calls)
    TONE = "tone"
    DEFAMATION = "defamation"
    CLICKBAIT = "clickbait"
    BRAND = "brand"
    OTHER = "other"


JUDGMENT_CATEGORIES = frozenset(
    {
        IssueCategory.TONE,
        IssueCategory.DEFAMATION,
        IssueCategory.CLICKBAIT,
        IssueCategory.BRAND,
        IssueCategory.OTHER,
    }
)


class RouteTo(str, Enum):
    """Where a Guardian failure sends the run. Values match RunStatus names."""

    DEEP_RESEARCH = "DEEP_RESEARCH"
    PRODUCTION = "PRODUCTION"
    GROWTH = "GROWTH"


class ApprovalDecision(str, Enum):
    APPROVE = "approve"
    REQUEST_REVISION = "request_revision"
    REJECT = "reject"


class Level(str, Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class SceneKind(str, Enum):
    FACTUAL = "factual"  # must cite at least one claim
    HOOK = "hook"
    TRANSITION = "transition"
    OPINION = "opinion"
    OUTRO = "outro"


class AssetKind(str, Enum):
    STOCK_FOOTAGE = "stock_footage"
    MUSIC = "music"
    IMAGE = "image"
    FONT = "font"
    SFX = "sfx"
    OTHER = "other"


class MemoryKind(str, Enum):
    PUBLISHED_TOPIC = "published_topic"
    TITLE_PATTERN = "title_pattern"
    THUMBNAIL_WINNER = "thumbnail_winner"
    AUDIENCE_INTEREST = "audience_interest"
    COMPETITOR_UPLOAD = "competitor_upload"
    SEASONAL_TREND = "seasonal_trend"


class FailureKind(str, Enum):
    INVALID_OUTPUT = "invalid_output"
    TOOL_ERROR = "tool_error"
    BUDGET_EXCEEDED = "budget_exceeded"
