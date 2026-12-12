"""Ports of the validation-only orchestration (NRC-40).

The orchestration owns the flow (which components are mandatory, waiting, combining, blocking);
each validator, the correction engine and the generation handoff sit behind a Protocol here.
Validators are owned by NRC-7/8/9 and corrections by NRC-11; until one is wired, its
NotAvailable stand-in answers, and that always blocks readiness. Nothing here can turn a missing
or unreadable component into a PASS.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Protocol
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enums import Channel, Language, Outcome, PostFormat
from app.models.validation_only import ComponentKind, ComponentStatus, MediaKind, ProposalTarget
from app.schemas.policies import PolicyBundleRead
from app.schemas.tenancy import StudyFacts
from app.schemas.validation_only import MediaCheck, RuleOverride
from app.schemas.validations import CoverageGap, Finding, RuleResult
from app.services.approval_invalidations import ClientApprovalInvalidation


@dataclass(frozen=True, slots=True)
class MediaPin:
    """Exactly which stored object was checked: the upload, its S3 object version, its bytes.

    Two pins match only when all three are equal, so identical bytes in another upload or in
    another object version never match. A missing version (an unversioned bucket) matches only
    a missing version of the same asset and checksum, never a present one; content pinned that
    way is never ready for approval (STORAGE_VERSION_MISSING).
    """

    asset_id: UUID
    s3_version_id: str | None
    checksum_sha256: str


@dataclass(frozen=True, slots=True)
class MediaInput:
    position: int
    asset_id: UUID
    kind: MediaKind
    mime_type: str
    checksum_sha256: str
    # The S3 object version the asset was stored as; None when the bucket kept no version.
    s3_version_id: str | None

    @property
    def pin(self) -> MediaPin:
        return MediaPin(self.asset_id, self.s3_version_id, self.checksum_sha256)


@dataclass(frozen=True, slots=True)
class ValidationSubject:
    """Exactly what one report checks: one immutable version and the context pinned with it."""

    tenant_id: UUID
    creative_id: UUID
    version: int
    content_sha256: str
    actor: str
    language: Language
    channel: Channel
    post_format: PostFormat
    caption: str | None
    media: tuple[MediaInput, ...]
    study_id: UUID
    # None when the study has no approved snapshot (missing study context).
    study_snapshot_id: UUID | None
    study_snapshot_version: int | None
    study_facts: StudyFacts | None
    # None when the tenant has no active policy (missing rules).
    policy: PolicyBundleRead | None

    def has(self, kind: MediaKind) -> bool:
        return any(item.kind is kind for item in self.media)


@dataclass(frozen=True, slots=True)
class ComponentResult:
    component: ComponentKind
    status: ComponentStatus
    # Only for COMPLETED.
    outcome: Outcome | None = None
    detail: str | None = None
    waits_on: str | None = None
    rule_results: tuple[RuleResult, ...] = ()
    findings: tuple[Finding, ...] = ()
    coverage_gaps: tuple[CoverageGap, ...] = ()
    # Text the component read from the content (caption, OCR, transcript), for the components
    # that look across media. Never logged.
    extracted_text: str | None = None
    # What did the work, for the usage log (e.g. "nrc7-rules").
    provider: str | None = None
    # Each media item's own result (the image component: one per image).
    media_checks: tuple[MediaCheck, ...] = ()
    # The worker job checking it (the caption's model check, NRC-7) and the run it stored.
    job_id: UUID | None = None
    validation_run_id: UUID | None = None
    # Own rule results a recorded product decision overrode, with their findings (disclosures).
    overrides: tuple[RuleOverride, ...] = ()

    def __post_init__(self) -> None:
        if (self.status is ComponentStatus.COMPLETED) != (self.outcome is not None):
            raise ValueError("a component has an outcome exactly when it completed")


class ComponentValidator(Protocol):
    """One component of the combined report.

    earlier holds the results of components that ran before this one in the same report (the
    caption and media extractors run first). previous is this component's own last result when
    a report waiting on it is refreshed, so a job-based validator can look up its job.
    """

    @property
    def component(self) -> ComponentKind: ...

    async def check(
        self,
        db: AsyncSession,
        subject: ValidationSubject,
        earlier: Mapping[ComponentKind, ComponentResult],
        previous: ComponentResult | None,
    ) -> ComponentResult: ...


@dataclass(frozen=True, slots=True)
class NotAvailableValidator:
    """Stands in for a validator that is not built or not wired. Always blocks readiness."""

    component: ComponentKind
    waits_on: str
    detail: str

    async def check(
        self,
        db: AsyncSession,
        subject: ValidationSubject,
        earlier: Mapping[ComponentKind, ComponentResult],
        previous: ComponentResult | None,
    ) -> ComponentResult:
        return ComponentResult(
            component=self.component,
            status=ComponentStatus.NOT_AVAILABLE,
            detail=self.detail,
            waits_on=self.waits_on,
        )


@dataclass(frozen=True, slots=True)
class ProposedCorrection:
    target: ProposalTarget
    reason: str
    rule_id: str | None = None
    media_position: int | None = None
    # The whole text before and after (caption, overlay or subtitle text).
    original_text: str | None = None
    proposed_text: str | None = None


class CorrectionsUnavailable(Exception):
    """The correction engine cannot propose or apply anything (NRC-11 not wired)."""


class CorrectionEngine(Protocol):
    """NRC-11: constrained copy/overlay/subtitle corrections. Never repairs the picture itself."""

    @property
    def name(self) -> str: ...

    @property
    def available(self) -> bool: ...

    async def propose(
        self,
        db: AsyncSession,
        subject: ValidationSubject,
        findings: Sequence[Finding],
    ) -> list[ProposedCorrection]:
        """Proposals for the findings of one report. Raises CorrectionsUnavailable."""
        ...

    async def apply_to_media(
        self, db: AsyncSession, subject: ValidationSubject, correction: ProposedCorrection
    ) -> UUID:
        """Render an accepted overlay/subtitle text into a new asset; returns its id.

        Raises CorrectionsUnavailable when it cannot (the caller offers manual replacement).
        """
        ...


@dataclass(frozen=True, slots=True)
class UnavailableCorrectionEngine:
    name: str = "unavailable"
    available: bool = False
    reason: str = (
        "Correction proposals come from NRC-11, which is not wired to validation-only content."
    )

    async def propose(
        self,
        db: AsyncSession,
        subject: ValidationSubject,
        findings: Sequence[Finding],
    ) -> list[ProposedCorrection]:
        raise CorrectionsUnavailable(self.reason)

    async def apply_to_media(
        self, db: AsyncSession, subject: ValidationSubject, correction: ProposedCorrection
    ) -> UUID:
        raise CorrectionsUnavailable(self.reason)


class ContentChangeHook(Protocol):
    """Told, inside the change's own transaction, that a newer version replaced older ones.

    This is where NRC-12 records CONTENT_CHANGED for approvals of older versions (its
    approval_invalidations.record_content_change), once its approvals cover these creatives.
    """

    async def content_changed(
        self, db: AsyncSession, tenant_id: UUID, creative_id: UUID, new_version: int
    ) -> None: ...


@dataclass(frozen=True, slots=True)
class RegenerationHandoffRequest:
    tenant_id: UUID
    creative_id: UUID
    version: int
    media_position: int
    # The exact stored object being replaced (upload, object version, bytes).
    media: MediaPin
    prompt: str
    accepted_estimate_max_usd: Decimal
    actor: str


class RegenerationUnavailable(Exception):
    """No generation handoff is wired; nothing was started and nothing was charged."""


class RegenerationHandoff(Protocol):
    """Starts a paid generation after an explicit, confirmed opt-in. Returns its job id."""

    @property
    def available(self) -> bool: ...

    async def start(self, db: AsyncSession, request: RegenerationHandoffRequest) -> UUID: ...


@dataclass(frozen=True, slots=True)
class UnavailableRegenerationHandoff:
    available: bool = False
    reason: str = (
        "Starting a generation from validation-only content is not wired yet; use manual "
        "replacement."
    )

    async def start(self, db: AsyncSession, request: RegenerationHandoffRequest) -> UUID:
        raise RegenerationUnavailable(self.reason)


@dataclass(frozen=True, slots=True)
class ValidationOnlyPorts:
    """Everything the orchestration depends on, built per request (tests swap in fakes)."""

    validators: Mapping[ComponentKind, ComponentValidator]
    corrections: CorrectionEngine = field(default_factory=UnavailableCorrectionEngine)
    regeneration: RegenerationHandoff = field(default_factory=UnavailableRegenerationHandoff)
    # NRC-12 approvals of older versions go stale in the edit's transaction (NRC-40 approvals).
    change_hooks: Sequence[ContentChangeHook] = (ClientApprovalInvalidation(),)
