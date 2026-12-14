# Human approvals (NRC-12): the manifest a reviewer approves, decisions and their history.

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response, status
from fastapi.exceptions import RequestValidationError

from app.api.deps import (
    ApprovalDecider,
    ApprovalRulesDep,
    CreativeReader,
    DbSession,
    IdempotencyKey,
    RequestTime,
)
from app.models.enums import CreativeKind
from app.schemas.approvals import (
    MAX_APPROVAL_ACCOUNTS,
    ApprovalCreate,
    ApprovalHistory,
    ApprovalManifestRead,
    ApprovalRead,
)
from app.schemas.common import ErrorBody
from app.schemas.workspace_search import ApprovalPage, ApprovalQuery
from app.services import approval_search, approvals

router = APIRouter(tags=["approvals"])


def _query_error(msg: str) -> RequestValidationError:
    return RequestValidationError(
        [{"loc": ("query", "channel_account_ids"), "msg": msg, "type": "value_error"}]
    )


async def manifest_accounts(
    channel_account_id: Annotated[
        UUID | None, Query(description="The channel account the post goes to.")
    ] = None,
    channel_account_ids: Annotated[
        list[UUID] | None,
        Query(
            max_length=MAX_APPROVAL_ACCOUNTS,
            description="NRC-68, instead of channel_account_id: repeat it for every account "
            "the post goes to (up to 10, no repeats). One id is the same as channel_account_id. "
            "Never both.",
        ),
    ] = None,
) -> tuple[UUID, ...]:
    # Both forms become one ordered tuple; an empty one means no account was chosen yet.
    if channel_account_ids is None:
        return () if channel_account_id is None else (channel_account_id,)
    if channel_account_id is not None:
        raise _query_error("send channel_account_id or channel_account_ids, not both")
    if len(set(channel_account_ids)) != len(channel_account_ids):
        raise _query_error("channel_account_ids must not repeat an account")
    return tuple(channel_account_ids)


@router.get(
    "/creatives/{creative_id}/approval-manifest",
    summary="What a reviewer approves, and what blocks it",
    description="The canonical manifest of one creative version (default: the current one): "
    "content, placement, image, study snapshot, active policy, latest validation runs and media "
    "authorizations, with its SHA-256. An approval covers the channel accounts it was asked "
    "for: ask for the manifest with the account the post goes to, show it, and send "
    "channel_account_id, manifest_sha256 and latest_sequence back in POST /approvals. NRC-68: "
    "repeat channel_account_ids instead to cover up to 10 accounts with one approval "
    "(approval-manifest-v2, placement.channel_accounts); one id gives the same v1 manifest and "
    "hash as channel_account_id. An Instagram image draft may also cover Facebook Pages; a "
    "Facebook draft can't cover Instagram (ACCOUNT_FORMAT_NOT_SUPPORTED), and a policy rule "
    "for a network the draft was not checked against blocks it (CHANNEL_RULES_NOT_CHECKED). "
    "approvable is false while any blocker remains (PLACEMENT_MISSING without an account); "
    "every adjudications_required item must be answered with a reason, and every "
    "gap_acknowledgements_required item (a coverage gap that asks a person to look at the image, "
    "such as words that could not be read clearly) acknowledged with a note, to approve.",
    responses={
        404: {
            "model": ErrorBody,
            "description": "Creative or version not found, or a channel account the caller "
            "can't use (not in their groups, not connected, another channel or tenant).",
        },
    },
)
async def get_approval_manifest(
    creative_id: UUID,
    ctx: CreativeReader,
    db: DbSession,
    now: RequestTime,
    accounts: Annotated[tuple[UUID, ...], Depends(manifest_accounts)],
    version: Annotated[int | None, Query(ge=1, description="Defaults to the current one.")] = None,
) -> ApprovalManifestRead:
    return await approvals.get_manifest(
        db, ctx, creative_id, version, now, channel_account_ids=accounts
    )


@router.post(
    "/approvals/search",
    summary="Search the review queue, one numbered page at a time",
    description="Read-only, so no Idempotency-Key: a POST only so the search words stay out of "
    "URLs and access logs (OR-102). An entry is one creative version: each decided version "
    "with its latest decision (approval_id is that decision's id), and each current version "
    "that is ready for review with no decision yet (state PENDING, approval_id "
    "'<creative_id>:v<version>'). Ready means its checks are done against the active policy "
    "and none failed; the approval manifest still lists any blocker. counts holds the entries "
    "that match every filter except state, per state. Days are whole UTC days, both ends "
    "included; a page past the end returns the last page. Ties sort by approval_id.",
    responses={422: {"model": ErrorBody, "description": "Unknown field, sort or page size."}},
)
async def search_approvals(
    body: ApprovalQuery, ctx: CreativeReader, db: DbSession, now: RequestTime
) -> ApprovalPage:
    return await approval_search.search_approvals(db, ctx, body, now)


@router.post(
    "/approvals",
    status_code=status.HTTP_201_CREATED,
    summary="Approve, reject or request changes on the exact version shown",
    description="Reviewers only. The server rebuilds the manifest under a lock on the creative "
    "and refuses a decision whose manifest_sha256 differs (409 APPROVAL_MANIFEST_MISMATCH), "
    "whose expected_sequence is not the latest decision (409 DECISION_CONFLICT, "
    "details.current_sequence) or, for APPROVE, that names no channel account, has blockers or "
    "does not adjudicate exactly the adjudications_required items and acknowledge exactly the "
    "gap_acknowledgements_required items (409 APPROVAL_NOT_ALLOWED). "
    "The manifest hash covers the channel account, so a manifest loaded for one account cannot "
    "approve another (409 APPROVAL_MANIFEST_MISMATCH). NRC-68: send channel_account_ids "
    "instead of channel_account_id (never both) with the same accounts, in the same order, as "
    "the manifest; the decision then covers every one of them (channel_account_ids in the "
    "answer). Authors of the content cannot approve it (403 SELF_APPROVAL_NOT_ALLOWED). "
    "Sending the same decision on the same manifest again, or the same Idempotency-Key, "
    "returns the recorded decision with Idempotent-Replayed: true; the same decision with "
    "other post-for-ad or IRB details is refused (409 AD_DETAILS_CONFLICT). post_for_ad "
    "answers 'Post for ad?' and irb holds the optional IRB approval (APPROVE only; irb only "
    "with post_for_ad true; an approval_date after the UTC date of the decision is 422). They "
    "are stored with the decision, never block it and are not part of the manifest or its hash.",
    responses={
        403: {"model": ErrorBody, "description": "Not a reviewer, or approving own content."},
        404: {
            "model": ErrorBody,
            "description": "Creative or version not found, or a channel account the caller "
            "can't use.",
        },
        409: {
            "model": ErrorBody,
            "description": "APPROVAL_MANIFEST_MISMATCH, DECISION_CONFLICT, APPROVAL_NOT_ALLOWED, "
            "AD_DETAILS_CONFLICT or IDEMPOTENCY_KEY_REUSED.",
        },
    },
)
async def create_approval(
    body: ApprovalCreate,
    ctx: ApprovalDecider,
    db: DbSession,
    idempotency_key: IdempotencyKey,
    rules: ApprovalRulesDep,
    now: RequestTime,
    response: Response,
) -> ApprovalRead:
    accounts = body.account_ids
    if len(accounts) == 1 and body.channel_account_ids is not None:
        # One id in the list is the single-account request: same manifest, hash and fingerprint.
        body = body.model_copy(
            update={"channel_account_id": accounts[0], "channel_account_ids": None}
        )
    approval, replayed = await approvals.decide(db, ctx, body, idempotency_key, rules, now)
    if replayed:
        response.headers["Idempotent-Replayed"] = "true"
    return approval


@router.get(
    "/creatives/{creative_id}/approvals",
    summary="Decision history and the effective approval state",
    description="Newest first. Each decision keeps its manifest, approver, reason and "
    "adjudications; an approval also says whether it is still fresh, why not (stale_reasons) "
    "and the recorded evidence (invalidations). effective is the state the creative is in "
    "now and the next permissible action.",
    responses={404: {"model": ErrorBody}},
)
async def list_approvals(
    creative_id: UUID,
    ctx: CreativeReader,
    db: DbSession,
    now: RequestTime,
    cursor: Annotated[
        int | None, Query(ge=1, description="next_cursor from the last page.")
    ] = None,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
) -> ApprovalHistory:
    return await approvals.list_approvals(db, ctx, creative_id, before=cursor, limit=limit, now=now)


@router.get(
    "/client-creatives/{creative_id}/approval-manifest",
    summary="What a reviewer approves for a validation-only post, and what blocks it",
    description="NRC-40: a client's own post (validation-only creative) is approved like a "
    "generated one, on the exact version, for one channel account. Its manifest "
    "(approval-manifest-client-v1) has no prompt or brief; its evidence is validation_report, "
    "the version's newest valid report that checked exactly what the version holds. Approving "
    "needs that report finished, current (active policy) and ready_for_approval (PASS, no "
    "blockers): otherwise VALIDATION_MISSING, VALIDATION_STALE, VALIDATION_FAILED, "
    "VALIDATION_UNRESOLVED (needs review) or VALIDATION_INCOMPLETE blocks it, never adjudicable. "
    "Send it back in POST /approvals with creative_kind client_creative.",
    responses={
        404: {
            "model": ErrorBody,
            "description": "Creative or version not found, or a channel account the caller "
            "can't use (not in their groups, not connected, another channel or tenant).",
        }
    },
)
async def get_client_approval_manifest(
    creative_id: UUID,
    ctx: CreativeReader,
    db: DbSession,
    now: RequestTime,
    version: Annotated[int | None, Query(ge=1, description="Defaults to the current one.")] = None,
    channel_account_id: Annotated[
        UUID | None, Query(description="The channel account the post goes to.")
    ] = None,
) -> ApprovalManifestRead:
    return await approvals.get_manifest(
        db,
        ctx,
        creative_id,
        version,
        now,
        channel_account_ids=() if channel_account_id is None else (channel_account_id,),
        kind=CreativeKind.CLIENT_CREATIVE,
    )


@router.get(
    "/client-creatives/{creative_id}/approvals",
    summary="Decision history and effective approval state of a validation-only post",
    description="As GET /creatives/{id}/approvals, for a validation-only creative (NRC-40). An "
    "edit (a new version) makes its approval stale (CONTENT_CHANGED), and a new report for the "
    "approved version does too (VALIDATION_CHANGED).",
    responses={404: {"model": ErrorBody}},
)
async def list_client_approvals(
    creative_id: UUID,
    ctx: CreativeReader,
    db: DbSession,
    now: RequestTime,
    cursor: Annotated[
        int | None, Query(ge=1, description="next_cursor from the last page.")
    ] = None,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
) -> ApprovalHistory:
    return await approvals.list_approvals(
        db,
        ctx,
        creative_id,
        before=cursor,
        limit=limit,
        now=now,
        kind=CreativeKind.CLIENT_CREATIVE,
    )
