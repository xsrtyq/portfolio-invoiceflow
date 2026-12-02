"""Manual and safe-auto routing using deterministic domain inputs only."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from app.domain.duplicates import DuplicateDisposition, DuplicateFinding, DuplicateResolution, disposition_is_current
from app.domain.validation import ValidationResult


class ProcessingMode(StrEnum):
    MANUAL = "manual"
    SAFE_AUTO = "safe_auto"


class ReviewRoute(StrEnum):
    REVIEW_REQUIRED = "review_required"
    APPROVED_AUTO = "approved_auto"


@dataclass(frozen=True)
class ProviderPolicy:
    version: str
    enabled: bool

    @property
    def is_enabled_versioned(self) -> bool:
        return self.enabled and bool(self.version.strip())


@dataclass(frozen=True)
class RoutingInput:
    mode: ProcessingMode
    validation: ValidationResult
    provider_policy: ProviderPolicy | None = None
    duplicate_finding: DuplicateFinding | None = None
    duplicate_disposition: DuplicateDisposition | None = None


@dataclass(frozen=True)
class RoutingDecision:
    route: ReviewRoute
    reason_codes: tuple[str, ...]
    policy_version: str | None = None


def _duplicate_blocks(routing: RoutingInput) -> bool:
    finding = routing.duplicate_finding
    if finding is None or not finding.is_possible_duplicate:
        return False
    disposition = routing.duplicate_disposition
    return not (
        disposition_is_current(disposition, finding)
        and disposition is not None
        and disposition.resolution is DuplicateResolution.MARK_DISTINCT
    )


def route_invoice(routing: RoutingInput) -> RoutingDecision:
    """Route without accepting provider confidence as an approval override."""
    reasons: list[str] = []
    if routing.validation.has_blocking_finding:
        reasons.append("blocking_validation_finding")
    if not routing.validation.required_evidence_complete:
        reasons.append("missing_required_evidence")
    if _duplicate_blocks(routing):
        reasons.append("possible_duplicate")

    if routing.mode is ProcessingMode.MANUAL:
        if not reasons:
            reasons.append("manual_mode")
        return RoutingDecision(ReviewRoute.REVIEW_REQUIRED, tuple(reasons))

    policy = routing.provider_policy
    if policy is None or not policy.is_enabled_versioned:
        reasons.append("provider_policy_not_enabled")
    if reasons:
        return RoutingDecision(ReviewRoute.REVIEW_REQUIRED, tuple(reasons))
    return RoutingDecision(ReviewRoute.APPROVED_AUTO, (), policy.version)
