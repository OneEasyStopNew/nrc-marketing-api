"""Correction proposals and the person's accept/reject step (NRC-40 orchestration, NRC-11 engine).

Proposals come from the correction engine port (NRC-11); without it they are unavailable. Each
proposal is decided once. Accepting keeps the original version and its bytes, makes a new
version from the exact text the proposal was made for, invalidates older reports (and, through
the change hooks, approvals) and validates the new content in the same transaction. A picture
repair is never automated: accepting one answers AUTOMATED_EDIT_UNSUPPORTED with the safe
options and changes nothing.
"""

import difflib
import re
from datetime import datetime
from decimal import Decimal
from typing import Final
from uuid import UUID, uuid4

from pydantic import BaseModel
from sqlalchemy import and_, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.access import TenantContext
from app.core.errors import NotFoundError, VersionConflictError
from app.models import ClientCreative, CorrectionProposal
from app.models.validation_only import (
    ProposalStatus,
    ProposalTarget,
    UsageCategory,
    VersionChange,
)
from app.schemas.validation_only import (
    CorrectionAccepted,
    CorrectionDecision,
    CorrectionProposalPage,
    CorrectionProposalRead,
    DiffOp,
    MediaPinRead,
    RepairAction,
)
from app.schemas.validations import Finding
from app.services import idempotency
from app.services.paging import newest_first_page
from app.services.validation_only import creatives, orchestration, reports, usage, versions
from app.services.validation_only.errors import (
    AutomatedEditUnsupportedError,
    CorrectionNotApplicableError,
    CorrectionNotOpenError,
    CorrectionsNotAvailableError,
    ReportRequiredError,
)
from app.services.validation_only.ports import (
    CorrectionsUnavailable,
    MediaInput,
    MediaPin,
    ProposedCorrection,
    ValidationOnlyPorts,
)

PROPOSE_ROUTE: Final = "POST /client-creatives/{id}/correction-proposals"
ACCEPT_ROUTE: Final = "POST /client-creatives/{id}/correction-proposals/{pid}/accept"
REJECT_ROUTE: Final = "POST /client-creatives/{id}/correction-proposals/{pid}/reject"
# Proposals stored per report, and the largest page of the list.
MAX_PROPOSALS: Final = 100
MAX_PAGE: Final = 100
# Picture repairs: offered only as manual replacement or an explicit paid regeneration.
PICTURE_REPAIRS: Final = frozenset({ProposalTarget.IMAGE_REPAIR, ProposalTarget.VIDEO_REPAIR})
_MEDIA_TEXT: Final = frozenset({ProposalTarget.IMAGE_OVERLAY, ProposalTarget.VIDEO_SUBTITLE})
_TOKENS: Final = re.compile(r"\s+|[^\s]+")


class _NoBody(BaseModel):
    # The proposals request has no body; the idempotency fingerprint still needs a model.
    pass


async def request_proposals(
    db: AsyncSession,
    ctx: TenantContext,
    creative_id: UUID,
    idempotency_key: str,
    ports: ValidationOnlyPorts,
) -> tuple[CorrectionProposalPage, bool]:
    """Ask the correction engine for proposals on the current version's latest report.

    Raises:
        NotFoundError: no such creative visible to the caller.
        CorrectionsNotAvailableError: NRC-11 is not wired (nothing is stored).
        ReportRequiredError: the current version has no finished report.
        IdempotencyKeyReusedError: the key was used before for another creative.
    """
    if not ports.corrections.available:
        raise CorrectionsNotAvailableError()
    fingerprint = idempotency.request_hash(f"{ctx.principal.sub}|{creative_id}", _NoBody())
    existing = await idempotency.claim(
        db, ctx.tenant_id, PROPOSE_ROUTE, idempotency_key, fingerprint
    )
    if existing is not None:
        return await list_proposals(db, ctx, creative_id, ports), True

    creative = await versions.load_creative(db, ctx, creative_id, lock=True)
    version = creative.current_version
    loaded = await versions.load_version(db, ctx, creative_id, version)
    # Only a finished report of exactly this content (hash and media pins) can be corrected.
    report = await reports.matching_report(db, ctx, loaded)
    if report is None or report.outcome is None:
        raise ReportRequiredError()
    already = await db.scalar(
        select(CorrectionProposal.id)
        .where(
            CorrectionProposal.tenant_id == ctx.tenant_id,
            CorrectionProposal.report_id == report.id,
        )
        .limit(1)
    )
    if already is not None:
        # The engine is asked once per report; its proposals are already stored.
        return await list_proposals(db, ctx, creative_id, ports), False
    subject = versions.subject_of(ctx, loaded, await versions.active_policy(db, ctx))
    pins = {item.position: item.pin for item in loaded.media}
    findings: list[Finding] = [
        finding
        for component in orchestration.public_components(report.components)
        for finding in component.findings
    ]
    try:
        proposed = await ports.corrections.propose(db, subject, findings)
    except CorrectionsUnavailable as error:
        raise CorrectionsNotAvailableError(str(error)) from error
    for item in proposed[:MAX_PROPOSALS]:
        # A media target pins the item it was made for; an unknown position pins nothing and
        # can never be accepted.
        pin = None if item.media_position is None else pins.get(item.media_position)
        db.add(
            CorrectionProposal(
                id=uuid4(),
                tenant_id=ctx.tenant_id,
                creative_id=creative_id,
                base_version=version,
                report_id=report.id,
                target=item.target,
                media_position=item.media_position,
                media_asset_id=None if pin is None else pin.asset_id,
                media_s3_version_id=None if pin is None else pin.s3_version_id,
                media_checksum_sha256=None if pin is None else pin.checksum_sha256,
                rule_id=item.rule_id,
                reason=item.reason,
                original_text=item.original_text,
                proposed_text=item.proposed_text,
                automated_edit_supported=item.target not in PICTURE_REPAIRS,
                source=ports.corrections.name,
                status=ProposalStatus.PROPOSED,
            )
        )
    usage.record(
        db,
        ctx,
        UsageCategory.CORRECTION,
        provider=ports.corrections.name,
        operation="propose_corrections",
        creative_id=creative_id,
        reference_id=report.id,
        units=len(proposed[:MAX_PROPOSALS]),
    )
    await idempotency.complete(db, ctx.tenant_id, PROPOSE_ROUTE, idempotency_key, report.id)
    await db.commit()
    return await list_proposals(db, ctx, creative_id, ports), False


async def list_proposals(
    db: AsyncSession,
    ctx: TenantContext,
    creative_id: UUID,
    ports: ValidationOnlyPorts,
    *,
    version: int | None = None,
    before: datetime | None = None,
    limit: int = MAX_PAGE,
) -> CorrectionProposalPage:
    """Proposals made for one version (default: the current one), newest first.

    Raises:
        NotFoundError: no such creative visible to the caller.
    """
    creative = await versions.load_creative(db, ctx, creative_id)
    query = select(CorrectionProposal).where(
        CorrectionProposal.tenant_id == ctx.tenant_id,
        CorrectionProposal.creative_id == creative_id,
        CorrectionProposal.base_version == (version or creative.current_version),
    )
    page, next_cursor = await newest_first_page(
        db,
        query,
        created_at=CorrectionProposal.created_at,
        row_id=CorrectionProposal.id,
        sort_key=lambda row: (row[0].created_at, row[0].id),
        before=before,
        limit=limit,
    )
    available = ports.corrections.available
    return CorrectionProposalPage(
        items=[_read(row[0]) for row in page],
        available=available,
        unavailable_reason=None if available else CorrectionsNotAvailableError.default_message,
        next_cursor=next_cursor,
    )


async def accept(
    db: AsyncSession,
    ctx: TenantContext,
    creative_id: UUID,
    proposal_id: UUID,
    expected_version: int,
    body: CorrectionDecision,
    idempotency_key: str,
    ports: ValidationOnlyPorts,
    *,
    estimate_max_usd: Decimal,
) -> tuple[CorrectionAccepted, bool]:
    """Apply one proposal as a new version and revalidate it.

    Raises:
        NotFoundError: no such creative or proposal visible to the caller.
        VersionConflictError: expected_version is not current (details.current_version).
        CorrectionNotOpenError: the proposal was already decided or superseded.
        CorrectionNotApplicableError: the text it was made for is not in the version.
        AutomatedEditUnsupportedError: a picture repair, or the engine can't apply it.
        IdempotencyKeyReusedError: the key was used before with a different request.
    """
    fingerprint = idempotency.request_hash(
        f"{ctx.principal.sub}|{creative_id}|{proposal_id}|{expected_version}", body
    )
    existing = await idempotency.claim(
        db, ctx.tenant_id, ACCEPT_ROUTE, idempotency_key, fingerprint
    )
    if existing is not None:
        return await _accepted(db, ctx, creative_id, proposal_id, ports), True

    proposal = await _load(db, ctx, creative_id, proposal_id)
    _require_open(proposal)
    if proposal.target in PICTURE_REPAIRS:
        raise _unsupported(creative_id, proposal, estimate_max_usd)
    if proposal.base_version != expected_version:
        current = (await versions.load_creative(db, ctx, creative_id)).current_version
        raise VersionConflictError(details={"current_version": current})

    # Creative row first, then the proposal: every writer locks in this order.
    new_version = await versions.bump_version(db, ctx, creative_id, expected_version)
    decided = await db.scalar(
        update(CorrectionProposal)
        .where(
            CorrectionProposal.tenant_id == ctx.tenant_id,
            CorrectionProposal.id == proposal_id,
            CorrectionProposal.status == ProposalStatus.PROPOSED,
        )
        .values(
            status=ProposalStatus.ACCEPTED,
            decided_by=ctx.principal.sub,
            decided_at=func.now(),
            decision_note=body.note,
            result_version=new_version,
        )
        .returning(CorrectionProposal.id)
        .execution_options(synchronize_session=False)
    )
    if decided is None:
        latest = await _load(db, ctx, creative_id, proposal_id, fresh=True)
        raise CorrectionNotOpenError(details={"status": latest.status.value})

    base = await versions.load_version(db, ctx, creative_id, expected_version)
    content = base.content
    caption, media = content.caption, content.media
    if proposal.target is ProposalTarget.CAPTION:
        if proposal.original_text != caption or proposal.proposed_text is None:
            raise CorrectionNotApplicableError()
        caption = proposal.proposed_text
    else:
        media = await _apply_to_media(db, ctx, base, proposal, ports, estimate_max_usd)

    await versions.insert_version(
        db,
        ctx,
        creative_id,
        new_version,
        versions.VersionContent(
            caption=caption,
            media=media,
            language=content.language,
            channel=content.channel,
            post_format=content.post_format,
            study_snapshot_id=content.study_snapshot_id,
        ),
        change=VersionChange.CORRECTION_ACCEPTED,
        parent_version=expected_version,
        correction_proposal_id=proposal_id,
    )
    await versions.supersede_older(
        db, ctx, creative_id, new_version, ports, keep_proposal_id=proposal_id
    )
    usage.record(
        db,
        ctx,
        UsageCategory.CORRECTION,
        provider=proposal.source,
        operation="accept_correction",
        creative_id=creative_id,
        reference_id=proposal_id,
    )
    await reports.validate_version(db, ctx, creative_id, new_version, ports)
    await idempotency.complete(db, ctx.tenant_id, ACCEPT_ROUTE, idempotency_key, proposal_id)
    await db.commit()
    return await _accepted(db, ctx, creative_id, proposal_id, ports), False


async def reject(
    db: AsyncSession,
    ctx: TenantContext,
    creative_id: UUID,
    proposal_id: UUID,
    body: CorrectionDecision,
    idempotency_key: str,
) -> tuple[CorrectionProposalRead, bool]:
    """Record the rejection; the content stays as it is.

    Raises:
        NotFoundError: no such creative or proposal visible to the caller.
        CorrectionNotOpenError: the proposal was already decided or superseded.
        IdempotencyKeyReusedError: the key was used before with a different request.
    """
    fingerprint = idempotency.request_hash(f"{ctx.principal.sub}|{creative_id}|{proposal_id}", body)
    existing = await idempotency.claim(
        db, ctx.tenant_id, REJECT_ROUTE, idempotency_key, fingerprint
    )
    if existing is not None:
        return _read(await _load(db, ctx, creative_id, proposal_id)), True

    proposal = await _load(db, ctx, creative_id, proposal_id)
    decided = await db.scalar(
        update(CorrectionProposal)
        .where(
            CorrectionProposal.tenant_id == ctx.tenant_id,
            CorrectionProposal.id == proposal.id,
            CorrectionProposal.status == ProposalStatus.PROPOSED,
        )
        .values(
            status=ProposalStatus.REJECTED,
            decided_by=ctx.principal.sub,
            decided_at=func.now(),
            decision_note=body.note,
        )
        .returning(CorrectionProposal.id)
        .execution_options(synchronize_session=False)
    )
    if decided is None:
        current = await _load(db, ctx, creative_id, proposal_id, fresh=True)
        raise CorrectionNotOpenError(details={"status": current.status.value})
    await idempotency.complete(db, ctx.tenant_id, REJECT_ROUTE, idempotency_key, proposal_id)
    await db.commit()
    return _read(await _load(db, ctx, creative_id, proposal_id, fresh=True)), False


async def _apply_to_media(
    db: AsyncSession,
    ctx: TenantContext,
    base: versions.LoadedVersion,
    proposal: CorrectionProposal,
    ports: ValidationOnlyPorts,
    estimate_max_usd: Decimal,
) -> tuple[MediaInput, ...]:
    # Overlay or subtitle text rendered by NRC-11 into a new upload of the same study, only on
    # exactly the stored object the proposal was made for (upload, object version, bytes).
    position = proposal.media_position
    if proposal.target not in _MEDIA_TEXT or position is None:
        raise CorrectionNotApplicableError()
    current = next((item for item in base.media if item.position == position), None)
    if current is None or current.pin != _pinned(proposal):
        raise CorrectionNotApplicableError()
    subject = versions.subject_of(ctx, base, None)
    try:
        new_asset_id = await ports.corrections.apply_to_media(
            db,
            subject,
            ProposedCorrection(
                target=proposal.target,
                reason=proposal.reason,
                rule_id=proposal.rule_id,
                media_position=position,
                original_text=proposal.original_text,
                proposed_text=proposal.proposed_text,
            ),
        )
    except CorrectionsUnavailable:
        raise _unsupported(base.row.creative_id, proposal, estimate_max_usd) from None
    (replacement,) = await versions.resolve_media(db, ctx, base.study_id, [new_asset_id])
    return tuple(
        MediaInput(
            position=item.position,
            asset_id=replacement.asset_id,
            kind=replacement.kind,
            mime_type=replacement.mime_type,
            checksum_sha256=replacement.checksum_sha256,
            s3_version_id=replacement.s3_version_id,
        )
        if item.position == position
        else item
        for item in base.media
    )


def _pinned(proposal: CorrectionProposal) -> MediaPin | None:
    if proposal.media_asset_id is None or proposal.media_checksum_sha256 is None:
        return None
    return MediaPin(
        proposal.media_asset_id, proposal.media_s3_version_id, proposal.media_checksum_sha256
    )


def _unsupported(
    creative_id: UUID, proposal: CorrectionProposal, estimate_max_usd: Decimal
) -> AutomatedEditUnsupportedError:
    # Nothing changes; the client picks one of these explicitly.
    return AutomatedEditUnsupportedError(
        details={
            "proposal_id": str(proposal.id),
            "target": proposal.target.value,
            "options": [
                {
                    "action": RepairAction.MANUAL_REPLACEMENT.value,
                    "endpoint": f"POST /client-creatives/{creative_id}/versions",
                },
                {
                    "action": RepairAction.PAID_REGENERATION.value,
                    "endpoint": f"POST /client-creatives/{creative_id}/regeneration-requests",
                    "requires_opt_in": True,
                    "estimate_max_usd": str(estimate_max_usd),
                },
            ],
        }
    )


def _require_open(proposal: CorrectionProposal) -> None:
    if proposal.status is not ProposalStatus.PROPOSED:
        raise CorrectionNotOpenError(details={"status": proposal.status.value})


async def _load(
    db: AsyncSession,
    ctx: TenantContext,
    creative_id: UUID,
    proposal_id: UUID,
    *,
    fresh: bool = False,
) -> CorrectionProposal:
    query = (
        select(CorrectionProposal)
        .join(
            ClientCreative,
            and_(
                ClientCreative.tenant_id == CorrectionProposal.tenant_id,
                ClientCreative.id == CorrectionProposal.creative_id,
            ),
        )
        .where(
            *versions.visible_to(ctx),
            CorrectionProposal.creative_id == creative_id,
            CorrectionProposal.id == proposal_id,
        )
    )
    if fresh:
        query = query.execution_options(populate_existing=True)
    proposal = await db.scalar(query)
    if proposal is None:
        raise NotFoundError("Correction proposal not found.")
    return proposal


async def _accepted(
    db: AsyncSession,
    ctx: TenantContext,
    creative_id: UUID,
    proposal_id: UUID,
    ports: ValidationOnlyPorts,
) -> CorrectionAccepted:
    proposal = await _load(db, ctx, creative_id, proposal_id, fresh=True)
    creative = await creatives.get(db, ctx, creative_id)
    version = proposal.result_version
    report = None if version is None else await reports.latest_report(db, ctx, creative_id, version)
    if report is None:
        # Accepted proposals always have a version and its report; anything else is corrupt.
        raise NotFoundError("Correction result not found.")
    return CorrectionAccepted(
        proposal=_read(proposal),
        creative=creative,
        report=await reports.get_report(db, ctx, creative_id, report.id, ports),
    )


def word_diff(before: str | None, after: str | None) -> list[DiffOp]:
    old = _TOKENS.findall(before or "")
    new = _TOKENS.findall(after or "")
    ops: list[DiffOp] = []
    matcher = difflib.SequenceMatcher(a=old, b=new, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            ops.append(DiffOp(op="equal", text="".join(old[i1:i2])))
            continue
        if i2 > i1:
            ops.append(DiffOp(op="delete", text="".join(old[i1:i2])))
        if j2 > j1:
            ops.append(DiffOp(op="insert", text="".join(new[j1:j2])))
    return ops


def _read(row: CorrectionProposal) -> CorrectionProposalRead:
    pin = _pinned(row)
    return CorrectionProposalRead(
        proposal_id=row.id,
        creative_id=row.creative_id,
        base_version=row.base_version,
        report_id=row.report_id,
        target=row.target,
        media_position=row.media_position,
        media=None
        if pin is None
        else MediaPinRead(
            asset_id=pin.asset_id,
            storage_version_id=pin.s3_version_id,
            checksum_sha256=pin.checksum_sha256,
        ),
        rule_id=row.rule_id,
        reason=row.reason,
        original_text=row.original_text,
        proposed_text=row.proposed_text,
        diff=word_diff(row.original_text, row.proposed_text),
        automated_edit_supported=row.automated_edit_supported,
        source=row.source,
        status=row.status,
        decided_by=row.decided_by,
        decided_at=row.decided_at,
        decision_note=row.decision_note,
        result_version=row.result_version,
        created_at=row.created_at,
    )
