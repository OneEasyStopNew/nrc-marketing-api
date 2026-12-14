"""The publish gate every channel calls at scheduling and again right before sending (NRC-31).

NRC-14 owns the scheduler and the publication records; no connector builds its own. The
contract:

1. When a post is scheduled, call ``evaluate`` for the scheduling user. If allowed, store the
   returned ``DispatchAuthorization`` with the publication (``model_dump(mode="json")``).
2. Right before sending, the worker calls ``check_dispatch`` with that authorization on a
   session bound to the tenant. It re-reads everything from the database (membership, roles,
   study access, the account's set, group grants, account state, the network record) and
   records DISPATCH_ALLOWED or DISPATCH_BLOCKED with the reason in social_access_events. The
   caller commits that together with the publication's own status change.
3. A block is final for that authorization: a changed capability or permission needs a fresh
   approval and a new schedule (NRC-12 / NRC-14), never a silent retry.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Final
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.access import Capability, TenantContext, capabilities_for, parse_roles
from app.core.errors import NotFoundError, TenantNotBoundError
from app.db.session import bound_tenant
from app.models import ChannelAccount, Membership, MembershipStudy
from app.models.social_access import AccessEventAction, SetPermission, SocialSetAccount
from app.schemas.channel_capabilities import ContentType, Support
from app.schemas.social_access import (
    DispatchAuthorization,
    DispatchBlock,
    PublishCheckRead,
    PublishCheckRequest,
)
from app.services import account_access, channel_capabilities

MESSAGES: Final[Mapping[DispatchBlock, str]] = MappingProxyType(
    {
        DispatchBlock.ACCOUNT_NOT_FOUND: "The account does not exist in this tenant.",
        DispatchBlock.ROLE_NOT_ALLOWED: "The user is no longer an active member with the "
        "publisher role.",
        DispatchBlock.STUDY_NOT_ALLOWED: "The user no longer has access to this study.",
        DispatchBlock.ACCOUNT_NOT_IN_SET: "The account is not in the social set the post was "
        "approved for. An admin must put it in a set the user can publish to.",
        DispatchBlock.GROUP_PERMISSION_MISSING: "None of the user's access groups may publish to "
        "this account's social set.",
        DispatchBlock.ACCOUNT_NOT_PUBLISHABLE: "The account cannot publish now; see availability.",
        DispatchBlock.CAPABILITY_CHANGED: "What this network allows changed after the post was "
        "scheduled. Approve and schedule it again.",
        DispatchBlock.CONTENT_TYPE_NOT_AVAILABLE: "This content type cannot be published to this "
        "account by this app.",
    }
)


@dataclass(frozen=True, slots=True)
class PublishTarget:
    account_id: UUID
    content_type: ContentType
    study_id: UUID


@dataclass(frozen=True, slots=True)
class DispatchDecision:
    reason: DispatchBlock | None
    details: dict[str, object] = field(default_factory=dict)
    authorization: DispatchAuthorization | None = None

    @property
    def allowed(self) -> bool:
        return self.reason is None

    def to_read(self) -> PublishCheckRead:
        return PublishCheckRead(
            allowed=self.allowed,
            reason=self.reason,
            message="Allowed." if self.reason is None else MESSAGES[self.reason],
            details=self.details,
            authorization=self.authorization,
        )


def _blocked(reason: DispatchBlock, **details: object) -> DispatchDecision:
    return DispatchDecision(reason=reason, details=details)


async def _actor_blocks(
    db: AsyncSession, tenant_id: UUID, actor_sub: str, study_id: UUID
) -> DispatchDecision | None:
    # The actor's own membership decides, read now: a group never adds a role or a study.
    role_names = await db.scalar(
        select(Membership.roles).where(
            Membership.tenant_id == tenant_id,
            Membership.user_sub == actor_sub,
            Membership.is_active.is_(True),
        )
    )
    if role_names is None or Capability.PUBLICATION_MANAGE not in capabilities_for(
        parse_roles(role_names)
    ):
        return _blocked(DispatchBlock.ROLE_NOT_ALLOWED)
    study = await db.scalar(
        select(MembershipStudy.study_id).where(
            MembershipStudy.tenant_id == tenant_id,
            MembershipStudy.user_sub == actor_sub,
            MembershipStudy.study_id == study_id,
        )
    )
    if study is None:
        return _blocked(DispatchBlock.STUDY_NOT_ALLOWED, study_id=str(study_id))
    return None


async def evaluate(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    actor_sub: str,
    target: PublishTarget,
    expected: DispatchAuthorization | None = None,
) -> DispatchDecision:
    """Whether actor_sub may publish this content type to this account now. Reads only.

    With ``expected`` (dispatch time), the account must still be in the same set and the
    network record must still have the same version as when the post was scheduled.
    """
    row = (
        await db.execute(
            select(ChannelAccount, SocialSetAccount.social_set_id)
            .outerjoin(
                SocialSetAccount,
                (SocialSetAccount.tenant_id == ChannelAccount.tenant_id)
                & (SocialSetAccount.account_id == ChannelAccount.id),
            )
            .where(ChannelAccount.tenant_id == tenant_id, ChannelAccount.id == target.account_id)
        )
    ).first()
    if row is None:
        return _blocked(DispatchBlock.ACCOUNT_NOT_FOUND)
    account, set_id = row[0], row[1]

    actor_block = await _actor_blocks(db, tenant_id, actor_sub, target.study_id)
    if actor_block is not None:
        return actor_block
    if set_id is None or (expected is not None and set_id != expected.social_set_id):
        return _blocked(
            DispatchBlock.ACCOUNT_NOT_IN_SET,
            social_set_id=None if set_id is None else str(set_id),
            expected_social_set_id=None if expected is None else str(expected.social_set_id),
        )
    permissions = await account_access.set_permissions(db, tenant_id, actor_sub)
    if permissions.get(set_id) is not SetPermission.PUBLISH:
        permission = permissions.get(set_id)
        return _blocked(
            DispatchBlock.GROUP_PERMISSION_MISSING,
            social_set_id=str(set_id),
            permission=None if permission is None else permission.value,
        )

    record = channel_capabilities.capability_record(account.channel.value)
    availability = channel_capabilities.availability(account.state, record)
    if availability not in channel_capabilities.PUBLISHABLE_AVAILABILITY or record is None:
        return _blocked(
            DispatchBlock.ACCOUNT_NOT_PUBLISHABLE,
            availability=availability.value,
            state=account.state.value,
            connection_state=channel_capabilities.connection_state(account.state, record).value,
        )
    if expected is not None and record.version != expected.capability_version:
        return _blocked(
            DispatchBlock.CAPABILITY_CHANGED,
            scheduled_version=expected.capability_version,
            current_version=record.version,
        )
    rule = channel_capabilities.format_rule(record, target.content_type)
    # enabled: built by the connector and routed by the publish flow (FLOW_CONTENT_TYPES).
    enabled = (
        rule is not None
        and rule.enabled
        and channel_capabilities.flow_sends(record.network, target.content_type)
    )
    if rule is None or not enabled or rule.support is Support.UNSUPPORTED:
        return _blocked(
            DispatchBlock.CONTENT_TYPE_NOT_AVAILABLE,
            content_type=target.content_type.value,
            support=None if rule is None else rule.support.value,
            enabled=enabled,
        )
    return DispatchDecision(
        reason=None,
        authorization=DispatchAuthorization(
            tenant_id=tenant_id,
            actor_sub=actor_sub,
            account_id=account.id,
            social_set_id=set_id,
            study_id=target.study_id,
            content_type=target.content_type,
            capability_version=record.version,
            authorized_at=(datetime.now(UTC) if expected is None else expected.authorized_at),
        ),
    )


async def check_dispatch(
    db: AsyncSession, authorization: DispatchAuthorization, *, publication_ref: str
) -> DispatchDecision:
    """Re-check a scheduled post right before sending, and record the outcome.

    Args:
        db: a session bound to the authorization's tenant (API or worker role).
        authorization: what ``evaluate`` returned when the post was scheduled.
        publication_ref: the caller's id for the publication, kept in the history entry.

    Returns:
        The decision. The history entry is added to the session; the caller commits.

    Raises:
        TenantNotBoundError: the session is bound to no tenant or another tenant.
    """
    if bound_tenant(db) != authorization.tenant_id:
        raise TenantNotBoundError()
    decision = await evaluate(
        db,
        tenant_id=authorization.tenant_id,
        actor_sub=authorization.actor_sub,
        target=PublishTarget(
            authorization.account_id, authorization.content_type, authorization.study_id
        ),
        expected=authorization,
    )
    await account_access.record_event(
        db,
        authorization.tenant_id,
        AccessEventAction.DISPATCH_ALLOWED
        if decision.allowed
        else AccessEventAction.DISPATCH_BLOCKED,
        actor=None,
        account_id=authorization.account_id,
        social_set_id=authorization.social_set_id,
        subject_sub=authorization.actor_sub,
        details={
            "publication_ref": publication_ref,
            "reason": None if decision.reason is None else decision.reason.value,
            "content_type": authorization.content_type.value,
            "capability_version": authorization.capability_version,
            **decision.details,
        },
    )
    return decision


async def publish_check(
    db: AsyncSession, ctx: TenantContext, body: PublishCheckRequest
) -> PublishCheckRead:
    """The composer's preflight: may the caller publish this now? 404 for accounts they cannot
    see, so the answer never confirms that another group's account exists."""
    visible = await db.scalar(
        select(ChannelAccount.id).where(
            ChannelAccount.tenant_id == ctx.tenant_id,
            ChannelAccount.id == body.account_id,
            account_access.visible_accounts(ctx),
        )
    )
    if visible is None:
        raise NotFoundError("Account not found.")
    decision = await evaluate(
        db,
        tenant_id=ctx.tenant_id,
        actor_sub=ctx.principal.sub,
        target=PublishTarget(body.account_id, body.content_type, body.study_id),
    )
    return decision.to_read()
