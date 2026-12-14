"""Human approval decisions (NRC-12): record them, show the history, reconcile and guard dispatch.

A decision is bound to one creative version through the manifest's SHA-256. The server rebuilds
the manifest under a row lock on the creative (FOR UPDATE) and a shared lock on its study
(app.services.study_locks), so an edit or a study closure either happens before the decision
(the decision then sees it and is refused) or waits until it is committed (and then invalidates
it). Approvals are never updated: staleness is computed when read and recorded as
approval_invalidations by the edit, the next decision, the reconcile and the dispatch guard.

The creative is a generated one (creatives) or a validation-only one (client_creatives, NRC-40):
the same decisions, history, invalidation and dispatch guard cover both. A validation-only
version is judged on its validation report (app.services.approval_gate_client).

NRC-68: one decision may cover up to 10 channel accounts (approval-manifest-v2). Each must be one
the reviewer could approve for alone, the draft must fit each account's network, and the active
policy must have no rule only for a network the draft was not checked against.
"""

from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from types import MappingProxyType
from typing import Final, Self
from uuid import UUID, uuid4

from sqlalchemy import ColumnElement, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.access import Capability, TenantContext
from app.core.errors import (
    AdDetailsConflictError,
    ApprovalManifestMismatchError,
    ApprovalNotAllowedError,
    ApprovalNotFreshError,
    ApprovalPlacementMismatchError,
    ApprovalPlacementMissingError,
    DecisionConflictError,
    FieldValidationError,
    NotFoundError,
    SelfApprovalError,
)
from app.models import (
    Approval,
    ApprovalInvalidation,
    ChannelAccount,
    ClientCreative,
    Creative,
    PolicyNode,
    PolicyRuleRecord,
)
from app.models.channel_accounts import AccountChannel
from app.models.enums import (
    ApprovalDecision,
    Channel,
    CreativeKind,
    InvalidationSource,
    PostFormat,
    StaleReason,
)
from app.schemas.approvals import (
    Adjudication,
    ApprovalBlocker,
    ApprovalCreate,
    ApprovalHistory,
    ApprovalInvalidationRead,
    ApprovalManifest,
    ApprovalManifestRead,
    ApprovalRead,
    ApprovalState,
    BlockerCode,
    EffectiveApproval,
    GapAcknowledgement,
    GapAcknowledgementCreate,
    IrbApproval,
    NextAction,
    PermissionPolicy,
    RequiredAdjudication,
    RequiredGapAcknowledgement,
    ReviewIrbFlag,
)
from app.services import idempotency, irb_flag, tenancy
from app.services.account_access import visible_accounts
from app.services.approval_gate import (
    Evaluation,
    StateLoader,
    VersionState,
    account_blockers,
    channel_rule_blocker,
    evaluate,
    manifest_sha256,
    placement_blockers,
    stale_findings,
    with_channel_accounts,
)
from app.services.approval_gate_client import client_version_state, report_irb_flags
from app.services.approval_invalidations import StaleFinding, record, record_many
from app.services.approval_placement import (
    CROSS_NETWORK_FORMATS,
    DispatchPlacement,
    placement_refusal,
)
from app.services.channel_accounts import PUBLISHABLE
from app.services.creative_owners import owner_columns, owner_of
from app.services.creatives import visible_to
from app.services.study_locks import share_study_lock
from app.services.validation_only import versions as client_versions

DECIDE_ROUTE: Final = "POST /approvals"
# Gap acknowledgements are stored in the approval's adjudications column next to the rule
# adjudications, each marked with this, so no schema change was needed. Items without the marker
# are rule adjudications (every approval stored before NRC-12's gap acknowledgements).
_ITEM_KEY: Final = "item"
_GAP_ITEM: Final = "coverage_gap"
# A required item of one validation run: (run id, rule id or gap id).
type _ItemKey = tuple[UUID, str]
IRB_DATE_IN_FUTURE: Final = "irb_date_in_future"
RECONCILE_BATCH: Final = 200
_REASON_ORDER: Final = tuple(StaleReason)
_STATE_BY_DECISION: Final[Mapping[ApprovalDecision, ApprovalState]] = MappingProxyType(
    {
        ApprovalDecision.REJECT: ApprovalState.REJECTED,
        ApprovalDecision.REQUEST_CHANGES: ApprovalState.CHANGES_REQUESTED,
    }
)


@dataclass(frozen=True, slots=True)
class ApprovalRules:
    # From settings (APPROVAL_VALIDITY_DAYS, APPROVAL_REQUIRE_SEPARATION).
    validity_days: int
    require_separation: bool


@dataclass(frozen=True, slots=True)
class DispatchClearance:
    """What the dispatch may publish: exactly the approved version, media and placement.

    Satisfies NRC-14's ApprovalClearance port (app.services.publication_approval), including
    NRC-32's asset_ids: every approved media item in the approved order, one item for an image
    post and none for text. asset_id is the first of them. post_format is the approved one
    (manifest placement): NRC-14 publishes only content types it covers.
    """

    approval_id: UUID
    creative_id: UUID
    creative_version: int
    manifest_sha256: str
    asset_id: UUID | None
    asset_ids: tuple[UUID, ...]
    placement: DispatchPlacement
    post_format: PostFormat
    # Which creative creative_id names (a validation-only one since NRC-40).
    creative_kind: CreativeKind = CreativeKind.CREATIVE

    @classmethod
    def of(
        cls, approval: Approval, manifest: ApprovalManifest, account_id: UUID | None = None
    ) -> Self:
        # placement is the approved one for account_id (the account the dispatch goes to).
        # A carousel or multi-photo post (NRC-32) clears its images in the approved order.
        if manifest.assets:
            asset_ids = tuple(asset.asset_id for asset in manifest.assets)
        else:
            asset_ids = () if manifest.asset is None else (manifest.asset.asset_id,)
        owner = owner_of(approval)
        return cls(
            approval_id=approval.id,
            creative_id=owner.creative_id,
            creative_version=owner.version,
            creative_kind=owner.kind,
            manifest_sha256=approval.manifest_sha256,
            asset_id=asset_ids[0] if asset_ids else None,
            asset_ids=asset_ids,
            placement=DispatchPlacement.approved(manifest.placement, account_id),
            post_format=manifest.placement.post_format,
        )


def utc_now() -> datetime:
    return datetime.now(tz=UTC)


def _decisions_of(kind: CreativeKind, creative_id: UUID) -> ColumnElement[bool]:
    if kind is CreativeKind.CLIENT_CREATIVE:
        return Approval.client_creative_id == creative_id
    return Approval.creative_id == creative_id


def review_date(now: datetime) -> date:
    # The review date of a decision: the UTC calendar date it is recorded at.
    return now.astimezone(UTC).date()


@dataclass(frozen=True, slots=True)
class _AdDetails:
    # A decision's post-for-ad answer and IRB details, as sent (trimmed) or as recorded.

    post_for_ad: bool
    irb_reference: str | None = None
    irb_board_name: str | None = None
    irb_approval_date: date | None = None
    irb_note: str | None = None

    @classmethod
    def of_request(cls, body: ApprovalCreate) -> Self:
        irb = body.irb
        if irb is None:
            return cls(body.post_for_ad)
        return cls(body.post_for_ad, irb.reference, irb.board_name, irb.approval_date, irb.note)

    @classmethod
    def of_row(cls, approval: Approval) -> Self:
        return cls(
            approval.post_for_ad,
            approval.irb_reference,
            approval.irb_board_name,
            approval.irb_approval_date,
            approval.irb_note,
        )

    def irb(self) -> IrbApproval | None:
        details = (self.irb_reference, self.irb_board_name, self.irb_approval_date, self.irb_note)
        if all(value is None for value in details):
            return None
        return IrbApproval(
            reference=self.irb_reference,
            board_name=self.irb_board_name,
            approval_date=self.irb_approval_date,
            note=self.irb_note,
        )

    def as_details(self) -> dict[str, object]:
        irb = self.irb()
        return {
            "post_for_ad": self.post_for_ad,
            "irb": None if irb is None else irb.model_dump(mode="json"),
        }


@dataclass(frozen=True, slots=True)
class _Creative:
    current_version: int
    study_id: UUID


async def get_manifest(
    db: AsyncSession,
    ctx: TenantContext,
    creative_id: UUID,
    version: int | None,
    now: datetime,
    *,
    channel_account_ids: Sequence[UUID] = (),
    kind: CreativeKind = CreativeKind.CREATIVE,
) -> ApprovalManifestRead:
    """The manifest a reviewer approves for the chosen channel accounts (one, or up to 10 with
    NRC-68), its hash, and what blocks approving it (PLACEMENT_MISSING without an account).

    Raises:
        NotFoundError: no such creative or version visible to the caller, or a channel account
            the caller can't use (see _channel_accounts).
    """
    creative = await _visible_creative(db, ctx, kind, creative_id)
    state = await _version_state(
        db,
        StateLoader(db, ctx.tenant_id),
        kind,
        creative_id,
        creative.current_version if version is None else version,
    )
    accounts = await _channel_accounts(
        db, ctx, channel_account_ids, state.manifest.placement.channel
    )
    state = with_channel_accounts(state, accounts)
    evaluation = await _decision_gate(db, ctx.tenant_id, state, now)
    latest = await _latest_decision(db, ctx.tenant_id, kind, creative_id)
    # The runs the manifest names, so the notice is about exactly what the reviewer approves.
    irb_flags = (
        await report_irb_flags(db, ctx.tenant_id, state.manifest.validation_report)
        if kind is CreativeKind.CLIENT_CREATIVE
        else [
            ReviewIrbFlag(
                input_kind=run.input_kind,
                validation_run_id=run.validation_run_id,
                irb_flag=state.runs[run.input_kind].irb_flag,
            )
            for run in state.manifest.validation_runs
            if run.input_kind in state.runs
        ]
    )
    return ApprovalManifestRead(
        creative_kind=kind,
        creative_id=creative_id,
        creative_version=state.manifest.creative.version,
        manifest=state.manifest,
        manifest_sha256=manifest_sha256(state.manifest),
        approvable=not evaluation.blockers,
        blockers=evaluation.blockers,
        adjudications_required=evaluation.adjudications_required,
        gap_acknowledgements_required=evaluation.gap_acknowledgements_required,
        latest_sequence=0 if latest is None else latest.sequence,
        irb_needed=irb_flag.any_needed(item.irb_flag for item in irb_flags),
        irb_suspected=irb_flag.any_suspected(item.irb_flag for item in irb_flags),
        irb_flags=irb_flags,
    )


async def decide(
    db: AsyncSession,
    ctx: TenantContext,
    body: ApprovalCreate,
    idempotency_key: str,
    rules: ApprovalRules,
    now: datetime,
) -> tuple[ApprovalRead, bool]:
    """Record a decision on the exact version the reviewer saw. Returns it and whether it was
    already recorded (same Idempotency-Key, or the same decision by the same approver).

    Raises:
        NotFoundError: no such creative or version visible to the caller, or a channel account
            the caller can't use (see _channel_accounts).
        SelfApprovalError: the approver wrote or generated the content (separation is on and
            the caller does not act alone in one-person mode).
        ApprovalManifestMismatchError: the manifest changed since the reviewer loaded it.
        DecisionConflictError: another decision was recorded since (expected_sequence).
        ApprovalNotAllowedError: blockers, or missing or invalid adjudications or gap
            acknowledgements.
        IdempotencyKeyReusedError: the key was used before with a different body.
        FieldValidationError: an IRB approval date after the review date (see review_date).
        AdDetailsConflictError: the same decision on the same manifest is already recorded
            with other post-for-ad or IRB details.
    """
    post_for_ad = _AdDetails.of_request(body)
    _check_irb_date(post_for_ad, now)
    fingerprint = idempotency.request_hash(ctx.principal.sub, body)
    existing_id = await idempotency.claim(
        db, ctx.tenant_id, DECIDE_ROUTE, idempotency_key, fingerprint
    )
    if existing_id is not None:
        return await get_approval(db, ctx, existing_id, now), True

    kind = body.creative_kind
    creative = await _lock_creative(db, ctx, kind, body.creative_id)
    await share_study_lock(db, creative.study_id)
    version_state = await _version_state(
        db, StateLoader(db, ctx.tenant_id), kind, body.creative_id, body.creative_version
    )
    accounts = await _channel_accounts(
        db, ctx, body.account_ids, version_state.manifest.placement.channel
    )
    state = with_channel_accounts(version_state, accounts)
    approving = body.decision is ApprovalDecision.APPROVE
    own_content = ctx.principal.sub in state.manifest.creative.authors
    # One-person mode (NRC-65): a login holding every capability approves its own post; the
    # stored permission policy says so (self_approved).
    separation_required = rules.require_separation and not ctx.acts_alone
    if approving and separation_required and own_content:
        raise SelfApprovalError()
    sha = manifest_sha256(state.manifest)
    if sha != body.manifest_sha256:
        raise ApprovalManifestMismatchError(
            details={"manifest_sha256": sha, "current_version": state.current_version}
        )
    evaluation = await _decision_gate(db, ctx.tenant_id, state, now)
    latest = await _latest_decision(db, ctx.tenant_id, kind, body.creative_id)
    if latest is not None and await _repeats(db, latest, body, ctx, sha, evaluation, now):
        recorded = _AdDetails.of_row(latest)
        if recorded != post_for_ad:
            # Never drop details silently: the recorded decision can't take new ones.
            raise AdDetailsConflictError(
                details={"approval_id": str(latest.id), "recorded": recorded.as_details()}
            )
        await idempotency.complete(db, ctx.tenant_id, DECIDE_ROUTE, idempotency_key, latest.id)
        await db.commit()
        return await get_approval(db, ctx, latest.id, now), True
    latest_sequence = 0 if latest is None else latest.sequence
    if body.expected_sequence != latest_sequence:
        raise DecisionConflictError(details={"current_sequence": latest_sequence})
    if approving:
        accepted = _accepted(evaluation, body, ctx.principal.sub, now)
    else:
        accepted = _Accepted([], [])
        not_current = [
            blocker
            for blocker in evaluation.blockers
            if blocker.code is BlockerCode.NOT_CURRENT_VERSION
        ]
        if not_current:
            raise ApprovalNotAllowedError(
                "Only the current version can be decided on.",
                details=_refusal(not_current),
            )

    approval = Approval(
        id=uuid4(),
        tenant_id=ctx.tenant_id,
        **owner_columns(kind, body.creative_id, body.creative_version),
        sequence=latest_sequence + 1,
        decision=body.decision,
        manifest=state.manifest.model_dump(mode="json"),
        manifest_schema=state.manifest.manifest_schema,
        manifest_sha256=sha,
        approver_sub=ctx.principal.sub,
        approver_roles=sorted(role.value for role in ctx.roles),
        reason=body.reason,
        adjudications=accepted.stored(),
        permission_policy=PermissionPolicy(
            capability=Capability.APPROVAL_DECIDE.value,
            approver_roles=sorted(role.value for role in ctx.roles),
            separation_required=separation_required,
            validity_days=rules.validity_days,
            one_person_mode=ctx.acts_alone,
            self_approved=approving and own_content,
        ).model_dump(mode="json"),
        expires_at=now + timedelta(days=rules.validity_days) if approving else None,
        post_for_ad=post_for_ad.post_for_ad,
        irb_reference=post_for_ad.irb_reference,
        irb_board_name=post_for_ad.irb_board_name,
        irb_approval_date=post_for_ad.irb_approval_date,
        irb_note=post_for_ad.irb_note,
    )
    db.add(approval)
    await db.flush()
    if latest is not None and latest.decision is ApprovalDecision.APPROVE:
        superseded = StaleFinding(
            StaleReason.SUPERSEDED,
            {"by_approval_id": str(approval.id), "by_sequence": approval.sequence},
        )
        await record(db, ctx.tenant_id, latest.id, [superseded], InvalidationSource.DECISION)
    await idempotency.complete(db, ctx.tenant_id, DECIDE_ROUTE, idempotency_key, approval.id)
    await db.commit()
    return await get_approval(db, ctx, approval.id, now), False


async def get_approval(
    db: AsyncSession, ctx: TenantContext, approval_id: UUID, now: datetime
) -> ApprovalRead:
    """One decision with its freshness now.

    Raises:
        NotFoundError: no such decision visible to the caller.
    """
    approval = await db.scalar(
        select(Approval).where(Approval.tenant_id == ctx.tenant_id, Approval.id == approval_id)
    )
    if approval is None:
        raise NotFoundError("Approval not found.")
    owner = owner_of(approval)
    # A creative in a study the caller can't use: 404, like an unknown id.
    creative = await _visible_creative(db, ctx, owner.kind, owner.creative_id, missing="Approval")
    current = await _version_state(
        db, StateLoader(db, ctx.tenant_id), owner.kind, owner.creative_id, creative.current_version
    )
    latest = await _latest_decision(db, ctx.tenant_id, owner.kind, owner.creative_id)
    latest_sequence = 0 if latest is None else latest.sequence
    [read] = await _reads(db, ctx, [approval], current, latest_sequence, now)
    return read


async def list_approvals(
    db: AsyncSession,
    ctx: TenantContext,
    creative_id: UUID,
    *,
    before: int | None,
    limit: int,
    now: datetime,
    kind: CreativeKind = CreativeKind.CREATIVE,
) -> ApprovalHistory:
    """Decision history, newest first, with the creative's effective approval state.

    Raises:
        NotFoundError: no such creative visible to the caller.
    """
    creative = await _visible_creative(db, ctx, kind, creative_id)
    current = await _version_state(
        db, StateLoader(db, ctx.tenant_id), kind, creative_id, creative.current_version
    )
    query = (
        select(Approval)
        .where(Approval.tenant_id == ctx.tenant_id, _decisions_of(kind, creative_id))
        .order_by(Approval.sequence.desc())
        .limit(limit + 1)
    )
    if before is not None:
        query = query.where(Approval.sequence < before)
    rows = list(await db.scalars(query))
    page = rows[:limit]
    latest = await _latest_decision(db, ctx.tenant_id, kind, creative_id)
    latest_sequence = 0 if latest is None else latest.sequence
    shown = list(page)
    if latest is not None and all(item.id != latest.id for item in page):
        shown.append(latest)
    reads = await _reads(db, ctx, shown, current, latest_sequence, now)
    latest_read = next((read for read in reads if read.sequence == latest_sequence), None)
    return ApprovalHistory(
        items=reads[: len(page)],
        next_cursor=page[-1].sequence if len(rows) > limit else None,
        effective=_effective(latest_read, current, evaluate(current, now)),
    )


async def assert_dispatch_allowed(
    db: AsyncSession,
    tenant_id: UUID,
    approval_id: UUID,
    *,
    placement: DispatchPlacement,
    now: datetime | None = None,
    clock: Callable[[], datetime] = utc_now,
) -> DispatchClearance:
    """The fresh gate check final dispatch (NRC-14) runs, first thing in its transaction.

    Locks the creative row (FOR UPDATE) and shares the study lock, so no edit or study closure
    can commit until the caller's transaction ends: the caller records the dispatch in the same
    transaction and commits. The session must be bound to the tenant and its role needs UPDATE
    on creatives and client_creatives (marketing_app has it; the worker has updated_at since
    d8a41f6c2b37 and c9e4b7a1d3f6).

    Freshness is judged at the time read from clock once the locks are held, right before the
    check, so expiry while waiting for a lock counts. now, when given, is the caller's dispatch
    time and a lower bound: the later of the two is used.

    placement is where the dispatch will publish. It must name the channel account and match
    the approved placement exactly (channel, account, audience, site, link); clearance for one
    account or destination never covers another. An approval covering several accounts
    (NRC-68) clears a dispatch to any one of them, on that account's own network.

    On a stale approval it records the invalidations it found (source dispatch) and commits them,
    since the transaction has nothing else to keep, then raises. A placement refusal records
    nothing (the approval is still good for its own placement); the caller rolls back.

    Raises:
        NotFoundError: no such approval in the tenant.
        ApprovalNotFreshError: not an approval, or stale (details.stale_reasons).
        ApprovalPlacementMissingError: the approval or the dispatch names no channel account
            (details.missing_from, details.fields).
        ApprovalPlacementMismatchError: the dispatch goes elsewhere than approved
            (details.fields).
    """
    approval = await db.scalar(
        select(Approval).where(Approval.tenant_id == tenant_id, Approval.id == approval_id)
    )
    if approval is None:
        raise NotFoundError("Approval not found.")
    owner = owner_of(approval)
    creative = await _locked_row(db, tenant_id, owner.kind, owner.creative_id)
    await share_study_lock(db, creative.study_id)
    details: dict[str, object] = {
        "approval_id": str(approval.id),
        "decision": approval.decision.value,
        "stale_reasons": [],
    }
    if approval.decision is not ApprovalDecision.APPROVE:
        raise ApprovalNotFreshError("This decision is not an approval.", details=details)
    # Staleness only (no evaluate): the dispatching worker can't read the media archive.
    current = await _version_state(
        db,
        StateLoader(db, tenant_id, read_archive=False),
        owner.kind,
        owner.creative_id,
        creative.current_version,
    )
    latest = await _latest_decision(db, tenant_id, owner.kind, owner.creative_id)
    recorded = (await _invalidations(db, tenant_id, [approval.id])).get(approval.id, [])
    # Sampled only now: the time spent queued behind the locks above must count.
    checked_at = clock() if now is None else max(now, clock())
    findings = _findings(approval, current, 0 if latest is None else latest.sequence, checked_at)
    reasons = _ordered({f.reason for f in findings} | {item.reason for item in recorded})
    if reasons:
        await record(db, tenant_id, approval.id, findings, InvalidationSource.DISPATCH)
        await db.commit()
        raise ApprovalNotFreshError(details={**details, "stale_reasons": reasons})
    clearance = DispatchClearance.of(
        approval,
        ApprovalManifest.model_validate(approval.manifest),
        placement.channel_account_id,
    )
    _check_placement(approval.id, clearance.placement, placement)
    return clearance


def _check_placement(
    approval_id: UUID, approved: DispatchPlacement, target: DispatchPlacement
) -> None:
    refusal = placement_refusal(approved, target)
    if refusal is None:
        return
    details: dict[str, object] = {
        "approval_id": str(approval_id),
        "fields": [field.value for field in refusal.fields],
    }
    if refusal.missing_from is not None:
        raise ApprovalPlacementMissingError(
            details={**details, "missing_from": refusal.missing_from.value}
        )
    raise ApprovalPlacementMismatchError(details=details)


async def reconcile_approvals(
    db: AsyncSession, tenant_id: UUID, *, now: datetime | None = None
) -> int:
    """Record invalidations for every approval that went stale without an edit noticing (policy,
    study, image, validation, media authorization, expiry). Idempotent; the caller commits.

    Only approvals without any recorded invalidation are checked: once stale, always stale.
    Returns the number of invalidations recorded.
    """
    now = utc_now() if now is None else now
    loader = StateLoader(db, tenant_id, read_archive=False)
    recorded = 0
    after: UUID | None = None
    while True:
        query = (
            select(Approval)
            .where(
                Approval.tenant_id == tenant_id,
                Approval.decision == ApprovalDecision.APPROVE,
                ~select(ApprovalInvalidation.id)
                .where(
                    ApprovalInvalidation.tenant_id == Approval.tenant_id,
                    ApprovalInvalidation.approval_id == Approval.id,
                )
                .exists(),
            )
            .order_by(Approval.id)
            .limit(RECONCILE_BATCH)
        )
        if after is not None:
            query = query.where(Approval.id > after)
        batch = list(await db.scalars(query))
        if not batch:
            return recorded
        recorded += await _reconcile_batch(db, loader, tenant_id, batch, now)
        after = batch[-1].id


async def _reconcile_batch(
    db: AsyncSession,
    loader: StateLoader,
    tenant_id: UUID,
    batch: Sequence[Approval],
    now: datetime,
) -> int:
    owners = {approval.id: owner_of(approval) for approval in batch}
    found = await _reconcile_generated(
        db,
        loader,
        tenant_id,
        [a for a in batch if owners[a.id].kind is CreativeKind.CREATIVE],
        now,
    )
    # Validation-only approvals one creative at a time: few, client posts are approved rarely.
    for approval in batch:
        owner = owners[approval.id]
        if owner.kind is CreativeKind.CREATIVE:
            continue
        creative = await _locked_row(db, tenant_id, owner.kind, owner.creative_id, lock=False)
        current = await _version_state(
            db, loader, owner.kind, owner.creative_id, creative.current_version
        )
        latest = await _latest_decision(db, tenant_id, owner.kind, owner.creative_id)
        sequence = 0 if latest is None else latest.sequence
        found.append((approval.id, _findings(approval, current, sequence, now)))
    return await record_many(db, tenant_id, found, InvalidationSource.RECONCILE)


async def _reconcile_generated(
    db: AsyncSession,
    loader: StateLoader,
    tenant_id: UUID,
    batch: Sequence[Approval],
    now: datetime,
) -> list[tuple[UUID, Sequence[StaleFinding]]]:
    if not batch:
        return []
    keys = {approval.id: owner_of(approval).creative_id for approval in batch}
    creative_ids = set(keys.values())
    heads = await db.execute(
        select(Creative.id, Creative.current_version).where(
            Creative.tenant_id == tenant_id, Creative.id.in_(creative_ids)
        )
    )
    current_versions = {creative_id: version for creative_id, version in heads}
    latest = await db.execute(
        select(Approval.creative_id, func.max(Approval.sequence))
        .where(Approval.tenant_id == tenant_id, Approval.creative_id.in_(creative_ids))
        .group_by(Approval.creative_id)
    )
    latest_sequences = {creative_id: sequence for creative_id, sequence in latest}
    # One set-based load for the whole batch (PY-72): a fixed number of statements per batch.
    states = await loader.version_states(set(current_versions.items()))
    return [
        (
            approval.id,
            _findings(
                approval,
                states[(keys[approval.id], current_versions[keys[approval.id]])],
                latest_sequences[keys[approval.id]],
                now,
            ),
        )
        for approval in batch
    ]


def _findings(
    approval: Approval, current: VersionState, latest_sequence: int, now: datetime
) -> list[StaleFinding]:
    manifest = ApprovalManifest.model_validate(approval.manifest)
    findings = stale_findings(manifest, approval.expires_at, current, now)
    if approval.sequence != latest_sequence:
        findings.append(StaleFinding(StaleReason.SUPERSEDED, {"by_sequence": latest_sequence}))
    return findings


def _check_irb_date(post_for_ad: _AdDetails, now: datetime) -> None:
    """An IRB approval date can't be later than the review date.

    Raises:
        FieldValidationError: it is (loc body.irb.approval_date).
    """
    approved_on = post_for_ad.irb_approval_date
    if approved_on is not None and approved_on > review_date(now):
        raise FieldValidationError(
            ("irb", "approval_date"),
            "must be on or before the review date (the UTC date of the decision)",
            IRB_DATE_IN_FUTURE,
        )


async def _decision_gate(
    db: AsyncSession, tenant_id: UUID, state: VersionState, now: datetime
) -> Evaluation:
    # The content gate plus the placement: a decision names the channel accounts it covers, and
    # each of them must be able to take this draft (NRC-68).
    evaluation = evaluate(state, now)
    manifest = state.manifest
    return Evaluation(
        evaluation.blockers
        + placement_blockers(manifest.placement)
        + account_blockers(manifest, now)
        + await _channel_rule_blockers(db, tenant_id, manifest, now),
        evaluation.adjudications_required,
        evaluation.gap_acknowledgements_required,
    )


async def _channel_rule_blockers(
    db: AsyncSession, tenant_id: UUID, manifest: ApprovalManifest, now: datetime
) -> list[ApprovalBlocker]:
    """CHANNEL_RULES_NOT_CHECKED for every covered account on another network than the draft's,
    per approved rule of the manifest's policy that is scoped to that network but not to the
    draft's (policy_nodes.channels). Such a rule never ran on the draft. Rules with no channel
    scope ran on it already. A rule whose window has ended is skipped; one not yet in force is
    kept, since it may be by the time the post goes out."""
    placement = manifest.placement
    others = [a for a in placement.channel_accounts or () if a.channel is not placement.channel]
    if not others or manifest.policy is None:
        return []
    rows = await db.execute(
        select(PolicyRuleRecord.rule_id, PolicyNode.channels)
        .join(
            PolicyNode,
            (PolicyNode.tenant_id == PolicyRuleRecord.tenant_id)
            & (PolicyNode.policy_bundle_id == PolicyRuleRecord.policy_bundle_id)
            & (PolicyNode.id == PolicyRuleRecord.node_id),
        )
        .where(
            PolicyRuleRecord.tenant_id == tenant_id,
            PolicyRuleRecord.policy_bundle_id == manifest.policy.policy_bundle_id,
            PolicyNode.approved.is_(True),
            func.cardinality(PolicyNode.channels) > 0,
            func.array_position(PolicyNode.channels, placement.channel.value).is_(None),
            or_(PolicyNode.effective_to.is_(None), PolicyNode.effective_to > now),
        )
        .order_by(PolicyRuleRecord.rule_id)
    )
    scoped = [(row.rule_id, set(row.channels)) for row in rows]
    return [
        channel_rule_blocker(rule_id, account.channel_account_id, account.channel)
        for account in others
        for rule_id, channels in scoped
        if account.channel.value in channels
    ]


async def _repeats(
    db: AsyncSession,
    latest: Approval,
    body: ApprovalCreate,
    ctx: TenantContext,
    sha: str,
    evaluation: Evaluation,
    now: datetime,
) -> bool:
    # The same approver sending the same decision on the same manifest again records nothing
    # new. An approval only counts while it would still be given (not expired or invalidated).
    if (
        latest.approver_sub != ctx.principal.sub
        or latest.decision is not body.decision
        or latest.manifest_sha256 != sha
    ):
        return False
    if latest.decision is not ApprovalDecision.APPROVE:
        return True
    if evaluation.blockers or latest.expires_at is None or latest.expires_at <= now:
        return False
    return not (await _invalidations(db, latest.tenant_id, [latest.id])).get(latest.id)


@dataclass(frozen=True, slots=True)
class _Accepted:
    # What an approval records: the rule adjudications and the gap acknowledgements.
    adjudications: list[Adjudication]
    gap_acknowledgements: list[GapAcknowledgement]

    def stored(self) -> list[dict[str, object]]:
        """Both, as the approval's adjudications column holds them."""
        gaps = [
            {**item.model_dump(mode="json"), _ITEM_KEY: _GAP_ITEM}
            for item in self.gap_acknowledgements
        ]
        return [*(item.model_dump(mode="json") for item in self.adjudications), *gaps]

    @classmethod
    def of(cls, stored: Iterable[Mapping[str, object]]) -> Self:
        """Split the approval's adjudications column back into its two kinds."""
        adjudications: list[Adjudication] = []
        gaps: list[GapAcknowledgement] = []
        for item in stored:
            if item.get(_ITEM_KEY) == _GAP_ITEM:
                gaps.append(GapAcknowledgement.model_validate(item))
            else:
                adjudications.append(Adjudication.model_validate(item))
        return cls(adjudications, gaps)


def _accepted(
    evaluation: Evaluation, body: ApprovalCreate, approver: str, now: datetime
) -> _Accepted:
    """The approver's adjudications and gap acknowledgements, if they answer exactly what the gate
    requires. Each acknowledgement records the approver and the time.

    Raises:
        ApprovalNotAllowedError: blockers, an item left unanswered, an adjudication of a rule
            result that is not adjudicable (a PASS, a mandatory FAIL or UNABLE_TO_ASSESS), or an
            acknowledgement of a gap that is not reviewable (simulated, not read at all, no code).
    """
    required: dict[_ItemKey, RequiredAdjudication] = {
        (item.validation_run_id, item.rule_id): item for item in evaluation.adjudications_required
    }
    answered = {(item.validation_run_id, item.rule_id): item for item in body.adjudications}
    missing, invalid = _unmatched(required, answered.keys(), "rule_id")
    gaps_required: dict[_ItemKey, RequiredGapAcknowledgement] = {
        (item.validation_run_id, item.gap_id): item
        for item in evaluation.gap_acknowledgements_required
    }
    acknowledged: dict[_ItemKey, GapAcknowledgementCreate] = {
        (item.validation_run_id, item.gap_id): item for item in body.gap_acknowledgements
    }
    missing_gaps, invalid_gaps = _unmatched(gaps_required, acknowledged.keys(), "gap_id")
    if evaluation.blockers or invalid or missing or invalid_gaps or missing_gaps:
        raise ApprovalNotAllowedError(
            details=_refusal(
                evaluation.blockers,
                missing=[item.model_dump(mode="json") for item in missing],
                invalid=invalid,
                missing_gaps=[item.model_dump(mode="json") for item in missing_gaps],
                invalid_gaps=invalid_gaps,
            )
        )
    adjudications = [
        Adjudication(
            validation_run_id=item.validation_run_id,
            input_kind=item.input_kind,
            rule_id=item.rule_id,
            rule_version=item.rule_version,
            result=item.result,
            reason=answered[key].reason,
            evidence=answered[key].evidence,
        )
        for key, item in required.items()
    ]
    gaps = [
        GapAcknowledgement(
            validation_run_id=item.validation_run_id,
            input_kind=item.input_kind,
            gap_id=item.gap_id,
            code=item.code,
            reason=item.reason,
            note=acknowledged[key].note,
            acknowledged_by=approver,
            acknowledged_at=now,
        )
        for key, item in gaps_required.items()
    ]
    return _Accepted(adjudications, gaps)


def _unmatched[T](
    required: Mapping[_ItemKey, T], answered: Collection[_ItemKey], id_field: str
) -> tuple[list[T], list[dict[str, str]]]:
    # The required items left unanswered, and the answers to nothing required (as run id and the
    # item's id under id_field, for the refusal).
    missing = [item for key, item in required.items() if key not in answered]
    invalid = [
        {"validation_run_id": str(run_id), id_field: item_id}
        for run_id, item_id in answered
        if (run_id, item_id) not in required
    ]
    return missing, invalid


def _refusal(
    blockers: Iterable[ApprovalBlocker],
    *,
    missing: list[dict[str, object]] | None = None,
    invalid: list[dict[str, str]] | None = None,
    missing_gaps: list[dict[str, object]] | None = None,
    invalid_gaps: list[dict[str, str]] | None = None,
) -> dict[str, object]:
    return {
        "blockers": [blocker.model_dump(mode="json") for blocker in blockers],
        "missing_adjudications": missing or [],
        "invalid_adjudications": invalid or [],
        "missing_gap_acknowledgements": missing_gaps or [],
        "invalid_gap_acknowledgements": invalid_gaps or [],
    }


async def _reads(
    db: AsyncSession,
    ctx: TenantContext,
    approvals: Sequence[Approval],
    current: VersionState,
    latest_sequence: int,
    now: datetime,
) -> list[ApprovalRead]:
    # Invalidations and display names for the whole page in one query each.
    invalidations = await _invalidations(db, ctx.tenant_id, [a.id for a in approvals])
    names = await tenancy.display_names(db, ctx, {a.approver_sub for a in approvals})
    reads = []
    for approval in approvals:
        recorded = invalidations.get(approval.id, [])
        fresh: bool | None = None
        reasons = _ordered({item.reason for item in recorded})
        if approval.decision is ApprovalDecision.APPROVE:
            live = _findings(approval, current, latest_sequence, now)
            reasons = _ordered({f.reason for f in live} | set(reasons))
            fresh = not reasons
        recorded_items = _Accepted.of(approval.adjudications)
        owner = owner_of(approval)
        manifest = ApprovalManifest.model_validate(approval.manifest)
        reads.append(
            ApprovalRead(
                approval_id=approval.id,
                creative_kind=owner.kind,
                creative_id=owner.creative_id,
                creative_version=owner.version,
                sequence=approval.sequence,
                decision=approval.decision,
                manifest_sha256=approval.manifest_sha256,
                manifest=manifest,
                channel_account_ids=manifest.placement.account_ids,
                approver_sub=approval.approver_sub,
                approver_name=names.get(approval.approver_sub),
                approver_roles=approval.approver_roles,
                reason=approval.reason,
                adjudications=recorded_items.adjudications,
                gap_acknowledgements=recorded_items.gap_acknowledgements,
                permission_policy=PermissionPolicy.model_validate(approval.permission_policy),
                expires_at=approval.expires_at,
                created_at=approval.created_at,
                fresh=fresh,
                stale_reasons=reasons,
                invalidations=recorded,
                post_for_ad=approval.post_for_ad,
                irb=_AdDetails.of_row(approval).irb(),
            )
        )
    return reads


def _effective(
    latest: ApprovalRead | None, current: VersionState, evaluation: Evaluation
) -> EffectiveApproval:
    open_action = NextAction.RESOLVE_BLOCKERS if evaluation.blockers else NextAction.REVIEW
    state = ApprovalState.NOT_REVIEWED
    next_action = open_action
    if latest is not None and latest.decision is ApprovalDecision.APPROVE:
        state = ApprovalState.APPROVED if latest.fresh else ApprovalState.STALE
        next_action = NextAction.DISPATCH if latest.fresh else open_action
    elif latest is not None:
        state = _STATE_BY_DECISION[latest.decision]
        if latest.creative_version == current.current_version:
            next_action = NextAction.REVISE
    return EffectiveApproval(
        state=state,
        approval_id=None if latest is None else latest.approval_id,
        decision_version=None if latest is None else latest.creative_version,
        current_version=current.current_version,
        fresh=state is ApprovalState.APPROVED,
        stale_reasons=latest.stale_reasons
        if latest is not None and latest.decision is ApprovalDecision.APPROVE
        else [],
        next_action=next_action,
        blockers=evaluation.blockers,
    )


async def _invalidations(
    db: AsyncSession, tenant_id: UUID, approval_ids: Sequence[UUID]
) -> dict[UUID, list[ApprovalInvalidationRead]]:
    if not approval_ids:
        return {}
    rows = await db.scalars(
        select(ApprovalInvalidation)
        .where(
            ApprovalInvalidation.tenant_id == tenant_id,
            ApprovalInvalidation.approval_id.in_(approval_ids),
        )
        .order_by(ApprovalInvalidation.detected_at, ApprovalInvalidation.id)
    )
    grouped: defaultdict[UUID, list[ApprovalInvalidationRead]] = defaultdict(list)
    for row in rows:
        grouped[row.approval_id].append(ApprovalInvalidationRead.model_validate(row))
    return grouped


def _ordered(reasons: Iterable[StaleReason]) -> list[StaleReason]:
    return sorted(set(reasons), key=_REASON_ORDER.index)


async def _latest_decision(
    db: AsyncSession, tenant_id: UUID, kind: CreativeKind, creative_id: UUID
) -> Approval | None:
    approval: Approval | None = await db.scalar(
        select(Approval)
        .where(Approval.tenant_id == tenant_id, _decisions_of(kind, creative_id))
        .order_by(Approval.sequence.desc())
        .limit(1)
    )
    return approval


async def _version_state(
    db: AsyncSession, loader: StateLoader, kind: CreativeKind, creative_id: UUID, version: int
) -> VersionState:
    if kind is CreativeKind.CLIENT_CREATIVE:
        state = await client_version_state(db, loader, loader.tenant_id, creative_id, version)
    else:
        state = await loader.version_state(creative_id, version)
    if state is None:
        raise NotFoundError("Creative version not found.")
    return state


async def _channel_accounts(
    db: AsyncSession, ctx: TenantContext, account_ids: Sequence[UUID], channel: Channel
) -> list[tuple[UUID, Channel]]:
    """The accounts a reviewer approves for, in order, with their networks. Each must be one
    they could publish to: in the tenant, visible to them through NRC-31's groups and connected
    (CONNECTED, or TEST_ONLY while the Meta app is in development mode). One account must be on
    the version's channel or a network with no drafts of its own (Threads, LinkedIn, X); with
    several (NRC-68) each may be on any network a draft is made for. The gate decides whether the
    draft fits it (ACCOUNT_FORMAT_NOT_SUPPORTED). No account is checked later (PLACEMENT_MISSING).

    Raises:
        NotFoundError: anything else, so another tenant's or another group's ids look unknown.
    """
    if not account_ids:
        return []
    allowed = {channel, *CROSS_NETWORK_FORMATS} if len(account_ids) == 1 else set(Channel)
    networks = [AccountChannel(item.value) for item in Channel if item in allowed]
    rows = await db.execute(
        select(ChannelAccount.id, ChannelAccount.channel).where(
            ChannelAccount.tenant_id == ctx.tenant_id,
            ChannelAccount.id.in_(account_ids),
            ChannelAccount.channel.in_(networks),
            ChannelAccount.state.in_(PUBLISHABLE),
            visible_accounts(ctx),
        )
    )
    found = {row.id: Channel(row.channel.value) for row in rows}
    if len(found) != len(account_ids):
        raise NotFoundError("Channel account not found.")
    return [(account_id, found[account_id]) for account_id in account_ids]


def _head(kind: CreativeKind) -> type[Creative] | type[ClientCreative]:
    # The creative's mutable header row (current_version, study_id), which edits lock too.
    return ClientCreative if kind is CreativeKind.CLIENT_CREATIVE else Creative


def _visible(ctx: TenantContext, kind: CreativeKind) -> tuple[ColumnElement[bool], ...]:
    if kind is CreativeKind.CLIENT_CREATIVE:
        return client_versions.visible_to(ctx)
    return visible_to(ctx)


async def _visible_creative(
    db: AsyncSession,
    ctx: TenantContext,
    kind: CreativeKind,
    creative_id: UUID,
    *,
    missing: str = "Creative",
) -> _Creative:
    head = _head(kind)
    row = (
        await db.execute(
            select(head.current_version, head.study_id).where(
                *_visible(ctx, kind), head.id == creative_id
            )
        )
    ).one_or_none()
    if row is None:
        raise NotFoundError(f"{missing} not found.")
    return _Creative(row.current_version, row.study_id)


async def _lock_creative(
    db: AsyncSession, ctx: TenantContext, kind: CreativeKind, creative_id: UUID
) -> _Creative:
    # Held until commit: an edit of this creative waits for the decision, and vice versa.
    head = _head(kind)
    row = (
        await db.execute(
            select(head.current_version, head.study_id)
            .where(*_visible(ctx, kind), head.id == creative_id)
            .with_for_update()
        )
    ).one_or_none()
    if row is None:
        raise NotFoundError("Creative not found.")
    return _Creative(row.current_version, row.study_id)


async def _locked_row(
    db: AsyncSession, tenant_id: UUID, kind: CreativeKind, creative_id: UUID, *, lock: bool = True
) -> _Creative:
    head = _head(kind)
    query = select(head.current_version, head.study_id).where(
        head.tenant_id == tenant_id, head.id == creative_id
    )
    row = (await db.execute(query.with_for_update() if lock else query)).one()
    return _Creative(row.current_version, row.study_id)
