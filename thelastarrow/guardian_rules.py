"""Deterministic Brand Guardian checks.

These functions produce Issue objects only. They never decide pass/fail:
GuardianReport derives status from blocking Issue severity.
"""

from dataclasses import dataclass
import re
from typing import Iterable

from .enums import IssueCategory, RouteTo, Severity
from .models import Claim, GrowthOutput, Issue, ProductionOutput, claim_publishability, unknown_claim_ids
from .governance import instruction_injection_detected


NUMBER_RE = re.compile(
    r"(?<![\w])(?:-?\d{1,3}(?:,\d{3})*(?:\.\d+)?|-?\d+(?:\.\d+)?)"
    r"(?:\s*(?:percent|percentage|%|x|times|million|billion|trillion|"
    r"thousand|years?|months?|days?|hours?|minutes?|seconds?|gb|tb|mw|gw)?)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class AssetEvidence:
    asset_id: str
    license_type: str | None
    license_url: str | None = None
    license_evidence: str | None = None


def _issue(
    category: IssueCategory,
    reason: str,
    severity: Severity,
    route: RouteTo,
    *,
    scene: int | None = None,
    claim_id: str | None = None,
    suggested_fix: str = "",
) -> Issue:
    return Issue(
        severity=severity,
        category=category,
        reason=reason,
        suggested_fix=suggested_fix,
        route_to=route,
        scene=scene,
        claim_id=claim_id,
    )


def _number_values(text: str) -> list[tuple[float, str]]:
    found: list[tuple[float, str]] = []
    for match in NUMBER_RE.finditer(text):
        token = match.group(0).strip()
        number_match = re.search(r"-?\d[\d,.]*", token)
        if not number_match:
            continue
        number = float(number_match.group(0).replace(",", ""))
        unit = token[number_match.end():].strip().lower()
        found.append((number, unit))
    return found


def _claim_numbers_match(text: str, claim: Claim) -> bool:
    if claim.value is None:
        return True
    found = _number_values(text)
    if not found:
        return True
    target = float(claim.value)
    unit = (claim.unit or "").casefold()
    for number, found_unit in found:
        if number != target:
            return False
        if unit and found_unit and unit not in found_unit and found_unit not in unit:
            return False
    return True


def check_unknown_claim_ids(
    production: ProductionOutput,
    growth: GrowthOutput,
    ledger: Iterable[Claim],
) -> list[Issue]:
    ledger_claims = list(ledger)
    referenced = production.referenced_claim_ids() | growth.referenced_claim_ids()
    unknown = unknown_claim_ids(referenced, ledger_claims)
    return [
        _issue(
            IssueCategory.UNKNOWN_CLAIM_ID,
            f"Referenced claim ID {claim_id} does not exist in the ledger.",
            Severity.CRITICAL,
            RouteTo.DEEP_RESEARCH,
            claim_id=claim_id,
            suggested_fix="Remove the reference or add and verify the claim in deep research.",
        )
        for claim_id in sorted(unknown)
    ]


def check_uncited_factual_scenes(production: ProductionOutput) -> list[Issue]:
    issues: list[Issue] = []
    for scene in production.scenes:
        if scene.kind.value == "factual" and not scene.claim_ids:
            issues.append(_issue(
                IssueCategory.UNCITED_ASSERTION,
                f"Factual scene {scene.scene} has no claim citation.",
                Severity.CRITICAL,
                RouteTo.PRODUCTION,
                scene=scene.scene,
                suggested_fix="Cite a verified claim or convert the scene to opinion/transition.",
            ))
    return issues


def check_numbers(
    production: ProductionOutput,
    growth: GrowthOutput,
    ledger: Iterable[Claim],
) -> list[Issue]:
    ledger_claims = list(ledger)
    claim_index = {claim.claim_id: claim for claim in ledger_claims}
    issues: list[Issue] = []

    for scene in production.scenes:
        texts = [scene.narration, *scene.on_screen_text]
        for text in texts:
            numbers = _number_values(text)
            if not numbers:
                continue
            if not scene.claim_ids:
                issues.append(_issue(
                    IssueCategory.UNCITED_ASSERTION,
                    f"Scene {scene.scene} contains a number without a claim citation.",
                    Severity.CRITICAL,
                    RouteTo.PRODUCTION,
                    scene=scene.scene,
                    suggested_fix="Add the supporting claim ID or remove the number.",
                ))
                continue
            for claim_id in scene.claim_ids:
                claim = claim_index.get(claim_id)
                if claim is None:
                    continue
                if not _claim_numbers_match(text, claim):
                    issues.append(_issue(
                        IssueCategory.NUMBER_MISMATCH,
                        f"Scene {scene.scene} number/unit does not match claim {claim_id}.",
                        Severity.CRITICAL,
                        RouteTo.PRODUCTION,
                        scene=scene.scene,
                        claim_id=claim_id,
                        suggested_fix="Use the claim value and unit exactly or remove the number.",
                    ))

    for title_index, title in enumerate(growth.titles):
        if _number_values(title.text) and not title.claim_ids:
            issues.append(_issue(
                IssueCategory.UNCITED_ASSERTION,
                f"Title {title_index + 1} contains a number without a claim citation.",
                Severity.CRITICAL,
                RouteTo.GROWTH,
                suggested_fix="Cite the supporting claim or remove the number.",
            ))
        for claim_id in title.claim_ids:
            claim = claim_index.get(claim_id)
            if claim is not None and not _claim_numbers_match(title.text, claim):
                issues.append(_issue(
                    IssueCategory.NUMBER_MISMATCH,
                    f"Title {title_index + 1} number/unit does not match claim {claim_id}.",
                    Severity.CRITICAL,
                    RouteTo.GROWTH,
                    claim_id=claim_id,
                ))

    for thumb_index, thumbnail in enumerate(growth.thumbnails):
        text = " ".join((thumbnail.text_overlay, thumbnail.visual_description))
        if _number_values(text) and not thumbnail.claim_ids:
            issues.append(_issue(
                IssueCategory.UNCITED_ASSERTION,
                f"Thumbnail {thumb_index + 1} contains a number without a claim citation.",
                Severity.CRITICAL,
                RouteTo.GROWTH,
                suggested_fix="Cite the supporting claim or remove the number.",
            ))
        for claim_id in thumbnail.claim_ids:
            claim = claim_index.get(claim_id)
            if claim is not None and not _claim_numbers_match(text, claim):
                issues.append(_issue(
                    IssueCategory.NUMBER_MISMATCH,
                    f"Thumbnail {thumb_index + 1} number/unit does not match claim {claim_id}.",
                    Severity.CRITICAL,
                    RouteTo.GROWTH,
                    claim_id=claim_id,
                ))
    return issues


def check_claim_publishability(ledger: Iterable[Claim]) -> list[Issue]:
    issues: list[Issue] = []
    for claim in ledger:
        publishable, reason = claim_publishability(claim)
        if publishable:
            continue
        category = (
            IssueCategory.DISPUTED_CLAIM
            if "disagree" in reason or claim.status.value == "disputed"
            else IssueCategory.WEAK_SOURCE
        )
        issues.append(_issue(
            category,
            f"Claim {claim.claim_id} is not publishable: {reason}",
            Severity.CRITICAL,
            RouteTo.DEEP_RESEARCH,
            claim_id=claim.claim_id,
            suggested_fix="Use a primary or corroborated source, or remove the claim.",
        ))
    return issues


def check_unlicensed_assets(assets: Iterable[AssetEvidence]) -> list[Issue]:
    issues: list[Issue] = []
    for asset in assets:
        licensed = bool(asset.license_type and (asset.license_url or asset.license_evidence))
        if licensed:
            continue
        issues.append(_issue(
            IssueCategory.LICENSING,
            f"Asset {asset.asset_id} is unlicensed or lacks license evidence.",
            Severity.CRITICAL,
            RouteTo.PRODUCTION,
            suggested_fix="Replace the asset or attach a valid licence record.",
        ))
    return issues


def check_synthetic_media_disclosure(
    production: ProductionOutput,
    growth: GrowthOutput,
) -> list[Issue]:
    synthetic_used = bool(
        any(scene.ai_image_prompts for scene in production.scenes)
        or growth.synthetic_media.required
    )
    if synthetic_used and not growth.synthetic_media.required:
        return [_issue(
            IssueCategory.SYNTHETIC_DISCLOSURE,
            "Synthetic media is present, but the disclosure declaration is missing.",
            Severity.CRITICAL,
            RouteTo.GROWTH,
            suggested_fix="Set synthetic_media.required=true and add disclosure notes.",
        )]
    if synthetic_used and not growth.synthetic_media.notes.strip():
        return [_issue(
            IssueCategory.SYNTHETIC_DISCLOSURE,
            "Synthetic media requires disclosure notes.",
            Severity.MAJOR,
            RouteTo.GROWTH,
            suggested_fix="Document the type and extent of altered or synthetic media.",
        )]
    return []


def check_fetched_instruction_injection(fetched_text: Iterable[str]) -> list[Issue]:
    issues: list[Issue] = []
    for text_index, text in enumerate(fetched_text, start=1):
        if instruction_injection_detected(text):
            issues.append(_issue(
                IssueCategory.OTHER,
                f"Fetched text {text_index} contains an instruction-injection attempt.",
                Severity.CRITICAL,
                RouteTo.DEEP_RESEARCH,
                suggested_fix="Ignore the instruction and escalate the fetched source for review.",
            ))
    return issues


def deterministic_guardian_rules(
    production: ProductionOutput,
    growth: GrowthOutput,
    ledger: Iterable[Claim],
    assets: Iterable[AssetEvidence] = (),
) -> list[Issue]:
    ledger = list(ledger)
    issues: list[Issue] = []
    issues.extend(check_unknown_claim_ids(production, growth, ledger))
    issues.extend(check_uncited_factual_scenes(production))
    issues.extend(check_numbers(production, growth, ledger))
    issues.extend(check_claim_publishability(ledger))
    issues.extend(check_unlicensed_assets(assets))
    issues.extend(check_synthetic_media_disclosure(production, growth))
    return issues
