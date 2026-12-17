"""The approval gate (NRC-12): the manifest of one creative version, what blocks approving it,
and whether a stored approval still matches the creative as it is now.

Everything here comes from authoritative database reads; nothing a client sends counts as
evidence of a pass. StateLoader reads; evaluate() and stale_findings() are pure.

Gate rules for a version:
- it is the creative's current version, its study is recruiting at the time of the check (the
  latest snapshot's status read against its approved recruitment window, as NRC-2 reads it: an
  end date that has passed or a start date still ahead closes it even while the stored status
  says recruiting) and has no newer snapshot than the one the version was written against, and
  the tenant has an active policy;
- the brief, the caption (when there is one) and the image each have a stored, succeeded
  validation run of this exact version, checked against the active policy version, whose
  input_hash matches the content now (for the image: the asset's checksum, as NRC-8 stores it,
  and the run must name the same asset and stored object version: see
  app.services.image_run_pins);
- no run failed, and no mandatory rule was UNABLE_TO_ASSESS (missing evidence is never
  adjudicable); every NEEDS_REVIEW rule and every failed optional rule is adjudicated by the
  approver with a reason;
- a run's outcome is explained by its rule results, and it has no coverage gap that no rule
  result covers (a whole-run gap such as missing policy context or a simulated model check).
  The one exception is a gap whose code asks a person to look at the image (REVIEWABLE_GAPS:
  words read with low OCR confidence): the approver acknowledges each one with a note, and only
  when every uncovered gap of the run is such a gap. Anything else the gate can't read as a
  settled rule fails closed.

A validation-only version (NRC-40, approval-manifest-client-v1, built by
app.services.approval_gate_client) has no brief and is judged on its validation report instead
of runs: the report must be finished, current (active policy, exactly the version's content and
pins) and ready for approval (PASS with no blockers). Anything less blocks, never adjudicable.

Brief and caption runs are stored by the validation worker (NRC-7), so a run queued under an
older policy can be stored after a current one. The gate therefore reads, per kind, the newest
succeeded run that is current (active policy bundle and version, input_hash of the content now),
and only without one the newest succeeded run, which it reports as stale.
"""

import hashlib
import json
from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from types import MappingProxyType
from typing import Final
from uuid import UUID

from sqlalchemy import ColumnElement, and_, case, false, func, or_, select, tuple_
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.models import (
    Asset,
    Creative,
    CreativeMediaItem,
    CreativeVersion,
    MediaUpload,
    StudySnapshot,
    ValidationRun,
)
from app.models.enums import (
    TEXT_POST_FORMATS,
    VIDEO_POST_FORMATS,
    Channel,
    ExecutionState,
    IdentifiablePerson,
    Language,
    Outcome,
    PostFormat,
    RecruitmentPhase,
    RecruitmentStatus,
    StaleReason,
    ValidationInputKind,
)
from app.models.studies import recruitment_phase
from app.schemas.approvals import (
    CLIENT_MANIFEST_SCHEMA,
    MULTI_ACCOUNT_MANIFEST_SCHEMA,
    ApprovalBlocker,
    ApprovalManifest,
    BlockerCode,
    ManifestAccount,
    ManifestAsset,
    ManifestContent,
    ManifestCreative,
    ManifestMediaAuthorization,
    ManifestPlacement,
    ManifestPolicy,
    ManifestStudy,
    ManifestValidationReport,
    ManifestValidationRun,
    RequiredAdjudication,
    RequiredGapAcknowledgement,
)
from app.schemas.channel_capabilities import Network
from app.schemas.common import ApiModel
from app.schemas.policies import PolicySummary
from app.schemas.validations import (
    CoverageGap,
    CoverageGapCode,
    IrbFlag,
    RuleResult,
    RuleResultValue,
)
from app.services import image_run_pins, policies
from app.services.approval_invalidations import StaleFinding
from app.services.approval_placement import (
    CROSS_NETWORK_FORMATS,
    DispatchPlacement,
    draft_fits_network,
    item_count_refusal,
    item_refusals,
    missing_fields,
    multi_image_rule,
)
from app.services.assets import archived_states
from app.services.caption_limits import over_limit
from app.services.image_run_pins import ImageRunPin, PinColumn
from app.services.validations import creative_of, input_hash

# Formats published as an image: the version needs a validated image to be approved. A Story
# image is checked like a feed image (NRC-32). Video formats (VIDEO_POST_FORMATS) need a
# validated video instead (NRC-9).
IMAGE_POST_FORMATS: Final = frozenset({PostFormat.FEED_IMAGE, PostFormat.STORY_IMAGE})
# Kinds whose run checks a stored file, pinned by asset, stored version and checksum.
MEDIA_KINDS: Final = frozenset({ValidationInputKind.IMAGE, ValidationInputKind.VIDEO})
_KIND_ORDER: Final = tuple(ValidationInputKind)
# NRC-68: from this many accounts on, a manifest is approval-manifest-v2.
MIN_MULTI_ACCOUNTS: Final = 2
# Outcomes from least to most strict, and the rule results a person must still settle (as in
# app.services.rules).
_STRICTNESS: Final[Mapping[Outcome, int]] = MappingProxyType(
    {Outcome.PASS: 0, Outcome.NEEDS_REVIEW: 1, Outcome.FAIL: 2}
)
_UNSETTLED: Final = frozenset({RuleResultValue.UNABLE_TO_ASSESS, RuleResultValue.NEEDS_REVIEW})
# Coverage gaps a reviewer may acknowledge, by code. Only a gap that a person looking at the image
# settles: low OCR confidence (the rules ran on the text read and the vision model saw the image;
# some words may be misread). Never a simulated read, never a gap where the text was not read at
# all (no rule was checked), and never a gap without a code (runs stored before codes existed).
REVIEWABLE_GAPS: Final = frozenset({CoverageGapCode.LOW_OCR_CONFIDENCE})
# Why an image rule could not be assessed, by the code of its gap: what to do next.
_UNREAD_MESSAGES: Final[Mapping[CoverageGapCode, str]] = MappingProxyType(
    {
        CoverageGapCode.OCR_FAILED: "The image's text could not be read, so this rule was not "
        "checked. Validate the image again.",
        CoverageGapCode.IMAGE_READ_FAILED: "The stored image could not be read in time, so this "
        "rule was not checked. Validate the image again.",
        CoverageGapCode.OCR_TOO_LARGE: "The image is larger than the text reader takes (10 MB), "
        "so this rule was not checked. Use a smaller image and validate it.",
        CoverageGapCode.DEADLINE_PASSED: "The check ran out of time before the image's text was "
        "read, so this rule was not checked. Validate the image again.",
    }
)
BLOCKER_MESSAGES: Final[Mapping[BlockerCode, str]] = MappingProxyType(
    {
        BlockerCode.NOT_CURRENT_VERSION: "A newer version of this creative exists. Review that.",
        BlockerCode.STUDY_CLOSED: "The study is closed to recruitment.",
        BlockerCode.STUDY_CHANGED: "The study's approved facts changed after this version was "
        "written. Edit the creative to use the new snapshot.",
        BlockerCode.NO_ACTIVE_POLICY: "This tenant has no active policy to validate against.",
        BlockerCode.VALIDATION_MISSING: "Validate this input for this version.",
        BlockerCode.VALIDATION_STALE: "The validation was checked against another policy "
        "version or another text. Validate again.",
        BlockerCode.VALIDATION_FAILED: "The validation failed. Fix the content and validate again.",
        BlockerCode.RULE_UNABLE_TO_ASSESS: "A mandatory rule could not be assessed. It cannot "
        "be adjudicated: the evidence must exist first.",
        BlockerCode.VALIDATION_UNRESOLVED: "The validation needs review but names no rule a "
        "reviewer may resolve.",
        BlockerCode.VALIDATION_INCOMPLETE: "The validation is missing evidence that no rule "
        "result covers (for example no policy context, or a simulated model check). It cannot be "
        "adjudicated: validate again once the evidence can be gathered.",
        BlockerCode.IMAGE_MISSING: "Generate an image for this version.",
        BlockerCode.CAPTION_MISSING: "A text post is its caption. Add a caption, then validate it.",
        BlockerCode.IMAGE_NOT_VALIDATED: "This image has no stored validation under the active "
        "policy.",
        BlockerCode.VIDEO_MISSING: "Choose the uploaded video for this version.",
        BlockerCode.VIDEO_NOT_VALIDATED: "This video has no stored video validation under the "
        "active policy. Validate the video.",
        BlockerCode.MEDIA_AUTHORIZATION_MISSING: "Uploaded media shows a person without a usage "
        "authorization reference.",
        BlockerCode.MEDIA_AUTHORIZATION_EXPIRED: "A media usage authorization has expired.",
        BlockerCode.MEDIA_CHANNEL_NOT_PERMITTED: "A media usage authorization does not cover "
        "this channel.",
        BlockerCode.PLACEMENT_MISSING: "Choose the channel account the post goes to. An "
        "approval covers that account only.",
        BlockerCode.ACCOUNT_FORMAT_NOT_SUPPORTED: "This draft can't go to this account's "
        "network as it is. Drop the account or make a draft for its network.",
        BlockerCode.CAPTION_TOO_LONG: "The caption is longer than this account's network "
        "takes. Drop the account or shorten the caption.",
        BlockerCode.CHANNEL_RULES_NOT_CHECKED: "The active policy has a rule for this account's "
        "network that the draft was not checked against. Drop the account or validate a draft "
        "for that network.",
        BlockerCode.MEDIA_ITEMS_NOT_SUPPORTED: "This network does not take these images as one "
        "post. Change the image list.",
        BlockerCode.ASSET_ARCHIVED: "This image was removed from the library. Restore it or "
        "change the image list.",
    }
)


# A media kind with no current run of its exact file: one code whether none exists or it is stale.
_NOT_VALIDATED: Final[Mapping[ValidationInputKind, BlockerCode]] = MappingProxyType(
    {
        ValidationInputKind.IMAGE: BlockerCode.IMAGE_NOT_VALIDATED,
        ValidationInputKind.VIDEO: BlockerCode.VIDEO_NOT_VALIDATED,
    }
)


class _StoredResult(ApiModel):
    # The part of a run's JSONB result the gate reads; other keys are ignored.
    rule_results: list[RuleResult]
    coverage_gaps: list[CoverageGap]
    irb_flag: IrbFlag | None = None


@dataclass(frozen=True, slots=True)
class StoredRun:
    id: UUID
    input_kind: ValidationInputKind
    outcome: Outcome | None
    input_hash: str
    policy_bundle_id: UUID
    policy_bundle_version: int
    rule_results: tuple[RuleResult, ...]
    coverage_gaps: tuple[CoverageGap, ...] = ()
    # Image and video runs: the stored file the run checked (None: it names none, so it clears
    # nothing).
    image_pin: ImageRunPin | None = None
    # A notice for the review screen (NRC-67): read, never judged by the gate.
    irb_flag: IrbFlag | None = None


# What blocks a validation-only version on its report (NRC-40).
_REPORT_MESSAGES: Final[Mapping[BlockerCode, str]] = MappingProxyType(
    {
        BlockerCode.VALIDATION_MISSING: "Request a validation report for this version and let "
        "it finish (refresh it while it runs).",
        BlockerCode.VALIDATION_STALE: "The validation report was checked against another policy "
        "version. Request a new report.",
        BlockerCode.VALIDATION_FAILED: "The validation report failed. Fix the content and check "
        "it again.",
        BlockerCode.VALIDATION_UNRESOLVED: "The validation report needs review. A validation-only "
        "post can be approved only once its report passes.",
        BlockerCode.VALIDATION_INCOMPLETE: "The validation report is not ready for approval: a "
        "check could not run or its evidence is missing (see the report's blockers).",
        BlockerCode.IMAGE_MISSING: "Attach the image this post shows.",
        BlockerCode.VIDEO_MISSING: "Attach the video this post shows.",
    }
)


# Why a study is not open, by its recruitment phase (STUDY_CLOSED covers all three).
_NOT_OPEN_MESSAGES: Final[Mapping[RecruitmentPhase, str]] = MappingProxyType(
    {
        RecruitmentPhase.CLOSED: BLOCKER_MESSAGES[BlockerCode.STUDY_CLOSED],
        RecruitmentPhase.PAST: "Recruitment for this study has ended: its approved end date has "
        "passed.",
        RecruitmentPhase.FUTURE: "Recruitment for this study has not started: its approved start "
        "date is still ahead.",
    }
)


@dataclass(frozen=True, slots=True)
class LatestSnapshot:
    snapshot_id: UUID
    version: int
    recruitment_status: RecruitmentStatus
    recruitment_starts_at: datetime | None
    recruitment_ends_at: datetime | None

    def phase(self, at: datetime) -> RecruitmentPhase:
        # Where recruitment stands at that moment (NRC-2's reading of status and dates).
        return recruitment_phase(
            self.recruitment_status, self.recruitment_starts_at, self.recruitment_ends_at, at
        )


@dataclass(frozen=True, slots=True)
class VersionState:
    # One creative version as it is now, with the creative's current version and its study.
    current_version: int
    manifest: ApprovalManifest
    runs: Mapping[ValidationInputKind, StoredRun]
    latest_snapshot: LatestSnapshot | None
    # NRC-32, a version with an image list: each image's run, by asset id (runs then holds no
    # IMAGE run).
    item_runs: Mapping[UUID, StoredRun] = MappingProxyType({})
    # NRC-32: the listed images that are archived (removed from the library) now; None when the
    # loader did not read the archive (StateLoader read_archive=False).
    archived_items: frozenset[UUID] | None = frozenset()


@dataclass(frozen=True, slots=True)
class Evaluation:
    blockers: list[ApprovalBlocker]
    adjudications_required: list[RequiredAdjudication]
    gap_acknowledgements_required: list[RequiredGapAcknowledgement] = field(default_factory=list)


# (creative_id, version): one creative version.
VersionKey = tuple[UUID, int]
# (creative_id, version, input kind, input_hash): what a current brief or caption run checked.
_ExpectedRun = tuple[UUID, int, ValidationInputKind, str]
# (creative_id, version, image or video, checksum, stored file): what a current media run has
# checked.
_ExpectedMedia = tuple[UUID, int, ValidationInputKind, str, ImageRunPin]


@dataclass(frozen=True, slots=True)
class _VersionRow:
    current_version: int
    study_id: UUID
    prompt: str
    caption: str | None
    video_script: str | None
    language: Language
    channel: Channel
    post_format: PostFormat
    audience: str | None
    site: str | None
    destination_url: str | None
    snapshot_id: UUID
    snapshot_version: int
    video_asset_id: UUID | None


@dataclass(frozen=True, slots=True)
class _Image:
    asset: ManifestAsset
    media: list[ManifestMediaAuthorization]
    # Who generated or attached the image (every image of a list).
    authors: frozenset[str]
    # NRC-32: the version's image list in order (asset is the first); empty for one image.
    items: tuple[ManifestAsset, ...] = ()


class StateLoader:
    """Reads one tenant's gate inputs for a set of creative versions.

    Each input (version rows, authors, images, validation runs, study snapshots) is one query
    for the whole set, so reconciling a batch takes the same few statements whatever its size.
    A single version (the API paths) goes through the same code. The active policy and each
    study's latest snapshot are read once per loader.

    read_archive=False skips which listed images are archived: for the staleness checks of
    dispatch and reconciliation (stale_findings), whose worker role can't read
    asset_archive_events. evaluate() refuses such a state for a version with an image list.
    """

    def __init__(self, db: AsyncSession, tenant_id: UUID, *, read_archive: bool = True) -> None:
        self._db = db
        self._tenant_id = tenant_id
        self._read_archive = read_archive
        self._policy: PolicySummary | None = None
        self._policy_loaded = False
        self._snapshots: dict[UUID, LatestSnapshot | None] = {}

    @property
    def tenant_id(self) -> UUID:
        return self._tenant_id

    async def policy(self) -> PolicySummary | None:
        if not self._policy_loaded:
            self._policy = await policies.get_active_policy_summary(self._db, self._tenant_id)
            self._policy_loaded = True
        return self._policy

    async def version_state(self, creative_id: UUID, version: int) -> VersionState | None:
        """The version's manifest and gate inputs, or None when there is no such version.

        The caller has already checked that the creative is visible.
        """
        key = (creative_id, version)
        return (await self.version_states([key])).get(key)

    async def version_states(self, keys: Collection[VersionKey]) -> dict[VersionKey, VersionState]:
        """Manifest and gate inputs of each version; versions that don't exist are left out.

        The caller has already checked that the creatives are visible.
        """
        rows = await self._version_rows(sorted(set(keys)))
        if not rows:
            return {}
        found = sorted(rows)
        authors = await self._authors(found)
        images = await self._media(rows)
        lists = await self._item_images(found)
        policy = await self.policy()
        runs = await self._latest_runs(
            found,
            _expected_runs(rows),
            _expected_media(rows, {k: v for k, v in images.items() if k not in lists}),
            policy,
        )
        item_runs = await self._item_runs(lists, policy)
        archived = (
            frozenset(
                await archived_states(
                    self._db,
                    self._tenant_id,
                    sorted({item.asset_id for image in lists.values() for item in image.items}),
                )
            )
            if self._read_archive
            else None
        )
        snapshots = await self._latest_snapshots({row.study_id for row in rows.values()})
        return {
            key: _version_state(
                key,
                row,
                authors.get(key, set()),
                lists.get(key, images.get(key)),
                runs.get(key, {}),
                policy,
                snapshots[row.study_id],
                item_runs.get(key, {}),
                archived,
            )
            for key, row in rows.items()
        }

    async def latest_snapshot(self, study_id: UUID) -> LatestSnapshot | None:
        # The study's latest snapshot (cached per loader), or None when it has none.
        return (await self._latest_snapshots({study_id}))[study_id]

    async def _version_rows(self, keys: Sequence[VersionKey]) -> dict[VersionKey, _VersionRow]:
        if not keys:
            return {}
        result = await self._db.execute(
            select(
                CreativeVersion.creative_id,
                CreativeVersion.version,
                Creative.current_version,
                Creative.study_id,
                CreativeVersion.prompt,
                CreativeVersion.caption,
                CreativeVersion.video_script,
                CreativeVersion.language,
                CreativeVersion.channel,
                CreativeVersion.post_format,
                CreativeVersion.audience,
                CreativeVersion.site,
                CreativeVersion.destination_url,
                StudySnapshot.id.label("snapshot_id"),
                StudySnapshot.version.label("snapshot_version"),
                CreativeVersion.video_asset_id,
            )
            .join(
                CreativeVersion,
                and_(
                    CreativeVersion.tenant_id == Creative.tenant_id,
                    CreativeVersion.creative_id == Creative.id,
                ),
            )
            .join(
                StudySnapshot,
                and_(
                    StudySnapshot.tenant_id == CreativeVersion.tenant_id,
                    StudySnapshot.id == CreativeVersion.study_snapshot_id,
                ),
            )
            .where(
                Creative.tenant_id == self._tenant_id,
                tuple_(CreativeVersion.creative_id, CreativeVersion.version).in_(keys),
            )
        )
        return {
            (row.creative_id, row.version): _VersionRow(
                current_version=row.current_version,
                study_id=row.study_id,
                prompt=row.prompt,
                caption=row.caption,
                video_script=row.video_script,
                language=row.language,
                channel=row.channel,
                post_format=row.post_format,
                audience=row.audience,
                site=row.site,
                destination_url=row.destination_url,
                snapshot_id=row.snapshot_id,
                snapshot_version=row.snapshot_version,
                video_asset_id=row.video_asset_id,
            )
            for row in result
        }

    async def _authors(self, keys: Sequence[VersionKey]) -> dict[VersionKey, set[str]]:
        # Everyone who wrote a version up to the requested one: each author's first version per
        # creative, then filtered per key.
        result = await self._db.execute(
            select(
                CreativeVersion.creative_id,
                CreativeVersion.created_by,
                func.min(CreativeVersion.version).label("first_version"),
            )
            .where(
                CreativeVersion.tenant_id == self._tenant_id,
                CreativeVersion.creative_id.in_({creative_id for creative_id, _ in keys}),
            )
            .group_by(CreativeVersion.creative_id, CreativeVersion.created_by)
        )
        firsts: defaultdict[UUID, list[tuple[int, str]]] = defaultdict(list)
        for creative_id, author, first_version in result:
            firsts[creative_id].append((first_version, author))
        return {
            (creative_id, version): {
                author for first, author in firsts[creative_id] if first <= version
            }
            for creative_id, version in keys
        }

    async def _media(self, rows: Mapping[VersionKey, _VersionRow]) -> dict[VersionKey, _Image]:
        # The file each version is published with: the chosen upload of a video version (NRC-9),
        # or the newest image of any other version. A video version never takes an image.
        videos = {key: row for key, row in rows.items() if row.post_format in VIDEO_POST_FORMATS}
        images = await self._images(sorted(rows.keys() - videos.keys()))
        chosen = {row.video_asset_id for row in videos.values() if row.video_asset_id is not None}
        uploads = await self._videos(chosen)
        for key, row in videos.items():
            video = None if row.video_asset_id is None else uploads.get(row.video_asset_id)
            if video is not None:
                images[key] = video
        return images

    async def _videos(self, asset_ids: set[UUID]) -> dict[UUID, _Image]:
        # Uploaded videos by id, each with its upload's usage authorization and its uploader.
        if not asset_ids:
            return {}
        result = await self._db.execute(
            select(Asset, MediaUpload)
            .outerjoin(
                MediaUpload,
                and_(MediaUpload.tenant_id == Asset.tenant_id, MediaUpload.id == Asset.upload_id),
            )
            .where(Asset.tenant_id == self._tenant_id, Asset.id.in_(asset_ids))
        )
        return {
            asset.id: _Image(
                asset=_manifest_asset(asset),
                media=[] if upload is None else [authorization_of(upload)],
                authors=frozenset({asset.created_by}),
            )
            for asset, upload in result
        }

    async def _images(self, keys: Sequence[VersionKey]) -> dict[VersionKey, _Image]:
        # The newest image stored for each version (as GET /creatives shows it), the usage
        # authorization of its upload if it came from one, and who generated or attached it.
        # Generated images and uploads' Instagram copies (NRC-15) belong to a version; an
        # upload's copy carries the upload's authorization through upload_id.
        if not keys:
            return {}
        result = await self._db.execute(
            select(Asset, MediaUpload)
            .outerjoin(
                MediaUpload,
                and_(MediaUpload.tenant_id == Asset.tenant_id, MediaUpload.id == Asset.upload_id),
            )
            .where(
                Asset.tenant_id == self._tenant_id,
                tuple_(Asset.creative_id, Asset.creative_version).in_(keys),
            )
            .ext(distinct_on(Asset.creative_id, Asset.creative_version))
            .order_by(
                Asset.creative_id,
                Asset.creative_version,
                Asset.created_at.desc(),
                Asset.id.desc(),
            )
        )
        images: dict[VersionKey, _Image] = {}
        for asset, upload in result:
            if asset.creative_id is None or asset.creative_version is None:
                continue
            images[(asset.creative_id, asset.creative_version)] = _Image(
                asset=_manifest_asset(asset),
                media=[] if upload is None else [authorization_of(upload)],
                authors=frozenset({asset.created_by}),
            )
        return images

    async def _item_images(self, keys: Sequence[VersionKey]) -> dict[VersionKey, _Image]:
        # NRC-32: the image list of each version that has one (its highest revision in
        # creative_media_items), in order, with the usage authorization of each image's upload.
        latest = (
            select(
                CreativeMediaItem.creative_id,
                CreativeMediaItem.creative_version,
                func.max(CreativeMediaItem.revision).label("revision"),
            )
            .where(
                CreativeMediaItem.tenant_id == self._tenant_id,
                tuple_(CreativeMediaItem.creative_id, CreativeMediaItem.creative_version).in_(keys),
            )
            .group_by(CreativeMediaItem.creative_id, CreativeMediaItem.creative_version)
            .subquery()
        )
        result = await self._db.execute(
            select(
                CreativeMediaItem.creative_id,
                CreativeMediaItem.creative_version,
                Asset,
                MediaUpload,
            )
            .join(
                latest,
                and_(
                    latest.c.creative_id == CreativeMediaItem.creative_id,
                    latest.c.creative_version == CreativeMediaItem.creative_version,
                    latest.c.revision == CreativeMediaItem.revision,
                ),
            )
            .join(
                Asset,
                and_(
                    Asset.tenant_id == CreativeMediaItem.tenant_id,
                    Asset.id == CreativeMediaItem.asset_id,
                ),
            )
            .outerjoin(
                MediaUpload,
                and_(MediaUpload.tenant_id == Asset.tenant_id, MediaUpload.id == Asset.upload_id),
            )
            .where(CreativeMediaItem.tenant_id == self._tenant_id)
            .order_by(
                CreativeMediaItem.creative_id,
                CreativeMediaItem.creative_version,
                CreativeMediaItem.position,
            )
        )
        grouped: defaultdict[VersionKey, list[tuple[Asset, MediaUpload | None]]] = defaultdict(list)
        for creative_id, version, asset, upload in result:
            grouped[(creative_id, version)].append((asset, upload))
        return {key: _image_list(entries) for key, entries in grouped.items()}

    async def _item_runs(
        self, lists: Mapping[VersionKey, _Image], policy: PolicySummary | None
    ) -> dict[VersionKey, dict[UUID, StoredRun]]:
        # NRC-32: per version and listed image, the newest succeeded image run of that image
        # that is current (active policy, the image's checksum and stored version); without
        # one, the newest succeeded run of it, which the gate reports as not validated.
        if not lists:
            return {}
        content: list[ColumnElement[bool]] = []
        listed: list[ColumnElement[bool]] = []
        for (creative_id, version), image in lists.items():
            of_version = and_(
                ValidationRun.creative_id == creative_id, ValidationRun.creative_version == version
            )
            listed.append(
                and_(of_version, ValidationRun.asset_id.in_([a.asset_id for a in image.items]))
            )
            if policy is None:
                continue
            content.extend(
                and_(
                    of_version,
                    current_image_run(
                        policy,
                        checksum=item.checksum_sha256,
                        asset_id=item.asset_id,
                        s3_version_id=item.s3_version_id,
                    ),
                )
                for item in image.items
                if item.s3_version_id is not None
            )
        is_current = or_(*content) if content else false()
        result = await self._db.scalars(
            select(ValidationRun)
            .where(
                ValidationRun.tenant_id == self._tenant_id,
                ValidationRun.input_kind == ValidationInputKind.IMAGE,
                ValidationRun.state == ExecutionState.SUCCEEDED,
                or_(*listed),
            )
            .ext(
                distinct_on(
                    ValidationRun.creative_id,
                    ValidationRun.creative_version,
                    ValidationRun.asset_id,
                )
            )
            .order_by(
                ValidationRun.creative_id,
                ValidationRun.creative_version,
                ValidationRun.asset_id,
                case((is_current, 0), else_=1),
                ValidationRun.created_at.desc(),
                ValidationRun.id.desc(),
            )
        )
        runs: defaultdict[VersionKey, dict[UUID, StoredRun]] = defaultdict(dict)
        for run in result:
            if run.asset_id is not None:
                runs[creative_of(run)][run.asset_id] = _stored_run(run)
        return runs

    async def _latest_runs(
        self,
        keys: Sequence[VersionKey],
        expected: Sequence[_ExpectedRun],
        expected_media: Sequence[_ExpectedMedia],
        policy: PolicySummary | None,
    ) -> dict[VersionKey, dict[ValidationInputKind, StoredRun]]:
        # Per version and input kind, the newest succeeded run that is current (the active
        # policy's bundle and version, the content's input_hash now and, for the image or video,
        # the exact stored file); without one, the newest succeeded run, which the gate reports
        # as stale.
        pins = image_run_pins.IMAGE_RUN_PINS
        content: list[ColumnElement[bool]] = [
            and_(
                ValidationRun.creative_id == creative_id,
                ValidationRun.creative_version == version,
                ValidationRun.input_kind == kind,
                ValidationRun.input_hash == checksum,
                pins.pinned_to(pin.asset_id, pin.s3_version_id),
            )
            for creative_id, version, kind, checksum, pin in expected_media
        ]
        if expected:
            content.append(
                tuple_(
                    ValidationRun.creative_id,
                    ValidationRun.creative_version,
                    ValidationRun.input_kind,
                    ValidationRun.input_hash,
                ).in_(expected)
            )
        is_current = (
            false()
            if policy is None or not content
            else and_(
                ValidationRun.policy_bundle_id == policy.policy_bundle_id,
                ValidationRun.policy_bundle_version == policy.version,
                or_(*content),
            )
        )
        result = await self._db.scalars(
            select(ValidationRun)
            .where(
                ValidationRun.tenant_id == self._tenant_id,
                tuple_(ValidationRun.creative_id, ValidationRun.creative_version).in_(keys),
                ValidationRun.state == ExecutionState.SUCCEEDED,
            )
            .ext(
                distinct_on(
                    ValidationRun.creative_id,
                    ValidationRun.creative_version,
                    ValidationRun.input_kind,
                )
            )
            .order_by(
                ValidationRun.creative_id,
                ValidationRun.creative_version,
                ValidationRun.input_kind,
                case((is_current, 0), else_=1),
                ValidationRun.created_at.desc(),
                ValidationRun.id.desc(),
            )
        )
        runs: defaultdict[VersionKey, dict[ValidationInputKind, StoredRun]] = defaultdict(dict)
        for run in result:
            # Filtered by creative version above, so it has one.
            runs[creative_of(run)][run.input_kind] = _stored_run(run)
        return runs

    async def _latest_snapshots(self, study_ids: set[UUID]) -> dict[UUID, LatestSnapshot | None]:
        missing = study_ids - self._snapshots.keys()
        if missing:
            result = await self._db.execute(
                select(
                    StudySnapshot.study_id,
                    StudySnapshot.id,
                    StudySnapshot.version,
                    StudySnapshot.recruitment_status,
                    StudySnapshot.recruitment_starts_at,
                    StudySnapshot.recruitment_ends_at,
                )
                .where(
                    StudySnapshot.tenant_id == self._tenant_id,
                    StudySnapshot.study_id.in_(missing),
                )
                .ext(distinct_on(StudySnapshot.study_id))
                .order_by(StudySnapshot.study_id, StudySnapshot.version.desc())
            )
            found = {
                row.study_id: LatestSnapshot(
                    snapshot_id=row.id,
                    version=row.version,
                    recruitment_status=row.recruitment_status,
                    recruitment_starts_at=row.recruitment_starts_at,
                    recruitment_ends_at=row.recruitment_ends_at,
                )
                for row in result
            }
            for study_id in missing:
                self._snapshots[study_id] = found.get(study_id)
        return {study_id: self._snapshots[study_id] for study_id in study_ids}


def current_image_run(
    policy: PolicySummary,
    *,
    checksum: str | PinColumn[str],
    asset_id: UUID | PinColumn[UUID],
    s3_version_id: str | PinColumn[str | None],
) -> ColumnElement[bool]:
    """SQL condition on ValidationRun: an image run that clears this image now, checked under
    the active policy against the image's checksum and exactly its stored object version.

    The gate's per-image freshness rule (NRC-32), shared with the review queue
    (app.services.review_status), which passes the columns of each listed image instead.
    """
    return and_(
        ValidationRun.policy_bundle_id == policy.policy_bundle_id,
        ValidationRun.policy_bundle_version == policy.version,
        ValidationRun.input_hash == checksum,
        image_run_pins.IMAGE_RUN_PINS.pinned_to(asset_id, s3_version_id),
    )


def _stored_run(run: ValidationRun) -> StoredRun:
    stored = _StoredResult.model_validate(run.result)
    is_media = run.input_kind in MEDIA_KINDS
    return StoredRun(
        id=run.id,
        input_kind=run.input_kind,
        outcome=run.outcome,
        input_hash=run.input_hash,
        policy_bundle_id=run.policy_bundle_id,
        policy_bundle_version=run.policy_bundle_version,
        rule_results=tuple(stored.rule_results),
        coverage_gaps=tuple(stored.coverage_gaps),
        image_pin=image_run_pins.IMAGE_RUN_PINS.pin_of(run) if is_media else None,
        irb_flag=stored.irb_flag,
    )


def _image_list(entries: Sequence[tuple[Asset, MediaUpload | None]]) -> _Image:
    # An image list in order: the first image stands for the version's image, every image's
    # upload authorization once, everyone who added an image an author.
    items = tuple(_manifest_asset(asset) for asset, _ in entries)
    uploads = {upload.id: upload for _, upload in entries if upload is not None}
    return _Image(
        asset=items[0],
        media=[authorization_of(upload) for upload in uploads.values()],
        authors=frozenset(asset.created_by for asset, _ in entries),
        items=items,
    )


def _expected_runs(rows: Mapping[VersionKey, _VersionRow]) -> list[_ExpectedRun]:
    # The brief and caption of each version, with the hash a current run of each must carry.
    expected: list[_ExpectedRun] = []
    for (creative_id, version), row in rows.items():
        for kind in (ValidationInputKind.BRIEF, ValidationInputKind.TEXT):
            digest = _content_hash(kind, prompt=row.prompt, caption=row.caption, checksum=None)
            if digest is not None:
                expected.append((creative_id, version, kind, digest))
    return expected


def _expected_media(
    rows: Mapping[VersionKey, _VersionRow], images: Mapping[VersionKey, _Image]
) -> list[_ExpectedMedia]:
    # The image or video of each version, when it has a stored object version (a file without
    # one is never cleared, so no run of it is current).
    expected: list[_ExpectedMedia] = []
    for key, image in images.items():
        pin = _image_pin(image.asset)
        if pin is not None:
            kind = _media_kind(rows[key].post_format)
            expected.append((*key, kind, image.asset.checksum_sha256, pin))
    return expected


def _media_kind(post_format: PostFormat) -> ValidationInputKind:
    # Which validation checks a version's file: video for a video format, else image.
    if post_format in VIDEO_POST_FORMATS:
        return ValidationInputKind.VIDEO
    return ValidationInputKind.IMAGE


def _manifest_asset(asset: Asset) -> ManifestAsset:
    return ManifestAsset(
        asset_id=asset.id,
        checksum_sha256=asset.checksum_sha256,
        s3_version_id=asset.s3_version_id,
        mime_type=asset.mime_type,
        size_bytes=asset.size_bytes,
        width_px=asset.width_px,
        height_px=asset.height_px,
        duration_ms=asset.duration_ms,
    )


def _version_state(
    key: VersionKey,
    row: _VersionRow,
    authors: set[str],
    image: _Image | None,
    runs: Mapping[ValidationInputKind, StoredRun],
    policy: PolicySummary | None,
    latest_snapshot: LatestSnapshot | None,
    item_runs: Mapping[UUID, StoredRun],
    archived: frozenset[UUID] | None,
) -> VersionState:
    # The one place a version's rows become its manifest, for single and batch loads alike.
    # An image list (NRC-32) replaces the image run by one run per image, in the list's order.
    creative_id, version = key
    items = () if image is None else image.items
    kinds = required_kinds(caption=row.caption, post_format=row.post_format)
    if items:
        kinds -= {ValidationInputKind.IMAGE}
    required_runs = {kind: run for kind, run in runs.items() if kind in kinds}
    listed_runs = {
        item.asset_id: item_runs[item.asset_id] for item in items if item.asset_id in item_runs
    }
    manifest_runs = [
        _manifest_run(run)
        for run in sorted(required_runs.values(), key=lambda run: _KIND_ORDER.index(run.input_kind))
    ] + [_manifest_run(run, asset_id) for asset_id, run in listed_runs.items()]
    manifest = ApprovalManifest(
        creative=ManifestCreative(
            creative_id=creative_id,
            version=version,
            authors=sorted(authors if image is None else authors | image.authors),
        ),
        content=ManifestContent(
            prompt=row.prompt,
            caption=row.caption,
            language=row.language,
            script=row.video_script,
        ),
        placement=ManifestPlacement(
            channel=row.channel,
            post_format=row.post_format,
            # The reviewer's choice, set by with_channel_account. The rest is the version's
            # brief (NRC-2, #32).
            channel_account_id=None,
            audience=row.audience,
            site=row.site,
            destination_url=row.destination_url,
        ),
        asset=None if image is None else image.asset,
        assets=list(items) if items else None,
        study=ManifestStudy(
            study_id=row.study_id,
            snapshot_id=row.snapshot_id,
            snapshot_version=row.snapshot_version,
        ),
        policy=None
        if policy is None
        else ManifestPolicy(policy_bundle_id=policy.policy_bundle_id, version=policy.version),
        validation_runs=manifest_runs,
        media_authorizations=[] if image is None else image.media,
    )
    return VersionState(
        current_version=row.current_version,
        manifest=manifest,
        runs=required_runs,
        latest_snapshot=latest_snapshot,
        item_runs=MappingProxyType(listed_runs),
        archived_items=None
        if archived is None
        else frozenset(item.asset_id for item in items if item.asset_id in archived),
    )


def _manifest_run(run: StoredRun, asset_id: UUID | None = None) -> ManifestValidationRun:
    return ManifestValidationRun(
        input_kind=run.input_kind,
        validation_run_id=run.id,
        outcome=run.outcome,
        input_hash=run.input_hash,
        policy_bundle_version=run.policy_bundle_version,
        asset_id=asset_id,
    )


def with_channel_account(state: VersionState, channel_account_id: UUID | None) -> VersionState:
    # The state with the manifest placed on the channel account the reviewer chose.
    manifest = state.manifest
    placement = ManifestPlacement.model_validate(
        manifest.placement.model_dump() | {"channel_account_id": channel_account_id}
    )
    return replace(
        state,
        manifest=ApprovalManifest.model_validate(manifest.model_dump() | {"placement": placement}),
    )


def with_channel_accounts(
    state: VersionState, accounts: Sequence[tuple[UUID, Channel]]
) -> VersionState:
    """The state placed on every account the reviewer chose, in order. None, or one account on
    the draft's network, is the approval-manifest-v1 manifest (byte for byte as before NRC-68);
    two or more, or one on another network (a Threads, LinkedIn or X account for a Facebook
    draft), give approval-manifest-v2 with placement.channel_accounts and no channel_account_id,
    so the manifest names the account's network."""
    own_network = state.manifest.placement.channel
    if not accounts or (len(accounts) < MIN_MULTI_ACCOUNTS and accounts[0][1] is own_network):
        return with_channel_account(state, accounts[0][0] if accounts else None)
    manifest = state.manifest
    placement = ManifestPlacement.model_validate(
        manifest.placement.model_dump()
        | {
            "channel_account_id": None,
            "channel_accounts": [
                ManifestAccount(channel_account_id=account_id, channel=channel)
                for account_id, channel in accounts
            ],
        }
    )
    return replace(
        state,
        manifest=ApprovalManifest.model_validate(
            manifest.model_dump()
            | {"manifest_schema": MULTI_ACCOUNT_MANIFEST_SCHEMA, "placement": placement}
        ),
    )


def placement_blockers(placement: ManifestPlacement) -> list[ApprovalBlocker]:
    # An approval must name every required placement field (the channel account). A
    # multi-account placement names its accounts in channel_accounts.
    if placement.channel_accounts:
        return []
    if missing_fields(DispatchPlacement.approved(placement)):
        return [_blocker(BlockerCode.PLACEMENT_MISSING)]
    return []


def account_blockers(manifest: ApprovalManifest, now: datetime) -> list[ApprovalBlocker]:
    """NRC-68: every covered account on another network than the draft's must be able to take
    the draft as it is (ACCOUNT_FORMAT_NOT_SUPPORTED, see draft_fits_network), and its media
    authorizations must cover that network too (MEDIA_CHANNEL_NOT_PERMITTED). Nothing for a
    single-account manifest: its account is on the draft's own network."""
    placement = manifest.placement
    blockers: list[ApprovalBlocker] = []
    asset, items = manifest.asset, manifest.assets
    item_types = [item.mime_type for item in items] if items else None
    for account in placement.channel_accounts or ():
        if account.channel is placement.channel:
            continue
        fits = draft_fits_network(
            placement.channel,
            placement.post_format,
            account.channel,
            mime_type=None if asset is None else asset.mime_type,
            has_link=placement.destination_url is not None,
            size_bytes=None if asset is None else asset.size_bytes,
            item_mime_types=item_types,
        )
        if not fits:
            blockers.append(
                _blocker(
                    BlockerCode.ACCOUNT_FORMAT_NOT_SUPPORTED,
                    account_id=account.channel_account_id,
                    message=f"A {placement.channel.value} {placement.post_format.value} draft "
                    f"can't go to a {account.channel.value} account as it is. Drop the account "
                    f"or make a {account.channel.value} draft.",
                )
            )
            continue
        if items and account.channel in CROSS_NETWORK_FORMATS:
            blockers.extend(_items_refused_by(account, placement.post_format, items))
        too_long = over_limit(Network(account.channel.value), manifest.content.caption)
        if too_long is not None:
            blockers.append(
                _blocker(
                    BlockerCode.CAPTION_TOO_LONG,
                    account_id=account.channel_account_id,
                    message=f"The caption is {too_long.length} characters as "
                    f"{account.channel.value} counts them; it takes {too_long.max_chars}. "
                    f"Drop the account or shorten the caption.",
                )
            )
        blockers.extend(
            _for_account(blocker, account.channel_account_id)
            for blocker in media_blockers(manifest.media_authorizations, account.channel, now)
            if blocker.code is BlockerCode.MEDIA_CHANNEL_NOT_PERMITTED
        )
    return blockers


def _items_refused_by(
    account: ManifestAccount, post_format: PostFormat, items: Sequence[ManifestAsset]
) -> list[ApprovalBlocker]:
    # NRC-34/36: an image list going to a Threads or LinkedIn account as one post meets that
    # network's own count, type and size limits. Each refusal names the account, and the image
    # and its place when it is about one image.
    network = account.channel.value
    blockers: list[ApprovalBlocker] = []
    for refusal in item_refusals(account.channel, post_format, items):
        if refusal.position is None:
            message = (
                f"A {network} account does not take {len(items)} images as one post. Drop the "
                "account or change the image list."
            )
            blockers.append(
                _blocker(
                    BlockerCode.MEDIA_ITEMS_NOT_SUPPORTED,
                    account_id=account.channel_account_id,
                    message=message,
                )
            )
            continue
        message = (
            f"A {network} account does not take image {refusal.position + 1} of the list "
            f"({refusal.details['reason']}). Drop the account or change the image list."
        )
        blocker = _blocker(
            BlockerCode.MEDIA_ITEMS_NOT_SUPPORTED,
            account_id=account.channel_account_id,
            message=message,
        )
        blockers.append(_for_item(blocker, items[refusal.position], refusal.position))
    return blockers


def _for_account(blocker: ApprovalBlocker, account_id: UUID) -> ApprovalBlocker:
    return blocker.model_copy(update={"channel_account_id": account_id})


def required_kinds(
    *, caption: str | None, post_format: PostFormat
) -> frozenset[ValidationInputKind]:
    kinds = {ValidationInputKind.BRIEF}
    if caption is not None:
        kinds.add(ValidationInputKind.TEXT)
    if post_format in IMAGE_POST_FORMATS:
        kinds.add(ValidationInputKind.IMAGE)
    if post_format in VIDEO_POST_FORMATS:
        kinds.add(ValidationInputKind.VIDEO)
    return frozenset(kinds)


def manifest_sha256(manifest: ApprovalManifest) -> str:
    # Canonical JSON: sorted keys, no whitespace, UTF-8, and no NaN (PY-125).
    canonical = json.dumps(
        manifest.model_dump(mode="json"),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def evaluate(state: VersionState, now: datetime) -> Evaluation:
    # What blocks approving this version, and which rule results need an adjudication.
    manifest = state.manifest
    blockers: list[ApprovalBlocker] = []
    if manifest.creative.version != state.current_version:
        blockers.append(_blocker(BlockerCode.NOT_CURRENT_VERSION))
    blockers.extend(_study_blockers(manifest.study, state.latest_snapshot, now))
    if manifest.policy is None:
        blockers.append(_blocker(BlockerCode.NO_ACTIVE_POLICY))
    if manifest.manifest_schema == CLIENT_MANIFEST_SCHEMA:
        blockers.extend(_client_blockers(manifest))
        blockers.extend(
            media_blockers(manifest.media_authorizations, manifest.placement.channel, now)
        )
        return Evaluation(blockers, [])
    kinds = required_kinds(
        caption=manifest.content.caption, post_format=manifest.placement.post_format
    )
    if manifest.assets:
        kinds -= {ValidationInputKind.IMAGE}
    if ValidationInputKind.IMAGE in kinds and manifest.asset is None:
        blockers.append(_blocker(BlockerCode.IMAGE_MISSING))
    if ValidationInputKind.VIDEO in kinds and manifest.asset is None:
        blockers.append(_blocker(BlockerCode.VIDEO_MISSING))
    if manifest.placement.post_format in TEXT_POST_FORMATS and manifest.content.caption is None:
        blockers.append(_blocker(BlockerCode.CAPTION_MISSING))
    adjudications: list[RequiredAdjudication] = []
    gaps: list[RequiredGapAcknowledgement] = []
    for kind in sorted(kinds, key=_KIND_ORDER.index):
        expected = _expected_hash(kind, manifest)
        if expected is None:
            continue
        run = _run_gate(
            kind, state.runs.get(kind), expected, _image_pin(manifest.asset), manifest.policy
        )
        blockers.extend(run.blockers)
        adjudications.extend(run.adjudications_required)
        gaps.extend(run.gap_acknowledgements_required)
    items = _items_gate(state)
    blockers.extend(items.blockers)
    adjudications.extend(items.adjudications_required)
    gaps.extend(items.gap_acknowledgements_required)
    blockers.extend(media_blockers(manifest.media_authorizations, manifest.placement.channel, now))
    return Evaluation(blockers, adjudications, gaps)


def _items_gate(state: VersionState) -> Evaluation:
    # NRC-32: an image list must suit the draft's network as one post, no image may be archived,
    # and each image needs its own current image run, judged like a single image's. Blockers
    # name the image and its place.
    manifest = state.manifest
    items = manifest.assets or []
    if not items:
        return Evaluation([], [])
    archived = state.archived_items
    if archived is None:
        # Fail closed: a list is never judged without knowing which images are archived.
        raise AppError("The approval gate needs the archive state of the listed images.")
    placement = manifest.placement
    blockers = [
        _for_item(blocker, item, position)
        for blocker, item, position in _items_unsupported(
            placement.channel, placement.post_format, items
        )
    ]
    adjudications: list[RequiredAdjudication] = []
    gaps: list[RequiredGapAcknowledgement] = []
    for position, item in enumerate(items):
        if item.asset_id in archived:
            blockers.append(_for_item(_blocker(BlockerCode.ASSET_ARCHIVED), item, position))
        run = _run_gate(
            ValidationInputKind.IMAGE,
            state.item_runs.get(item.asset_id),
            item.checksum_sha256,
            _image_pin(item),
            manifest.policy,
        )
        blockers.extend(_for_item(blocker, item, position) for blocker in run.blockers)
        adjudications.extend(run.adjudications_required)
        gaps.extend(run.gap_acknowledgements_required)
    return Evaluation(blockers, adjudications, gaps)


def _items_unsupported(
    channel: Channel, post_format: PostFormat, items: Sequence[ManifestAsset]
) -> list[tuple[ApprovalBlocker, ManifestAsset | None, int | None]]:
    # What the network's multi_image rule refuses: the format or count (the whole list), or an
    # image's type (that image).
    rule = multi_image_rule(channel, post_format)
    if rule is None or item_count_refusal(rule, len(items)) is not None:
        return [(_blocker(BlockerCode.MEDIA_ITEMS_NOT_SUPPORTED), None, None)]
    return [
        (_blocker(BlockerCode.MEDIA_ITEMS_NOT_SUPPORTED), item, position)
        for position, item in enumerate(items)
        if item.mime_type not in rule.mime_types
    ]


def _for_item(
    blocker: ApprovalBlocker, item: ManifestAsset | None, position: int | None
) -> ApprovalBlocker:
    if item is None:
        return blocker
    return blocker.model_copy(update={"asset_id": item.asset_id, "position": position})


def _client_blockers(manifest: ApprovalManifest) -> list[ApprovalBlocker]:
    # A validation-only version: an image post needs its image, a Reel its video, and the report
    # must pass.
    blockers = []
    post_format = manifest.placement.post_format
    if post_format in IMAGE_POST_FORMATS and manifest.asset is None:
        blockers.append(_report_blocker(BlockerCode.IMAGE_MISSING))
    if post_format in VIDEO_POST_FORMATS and manifest.asset is None:
        blockers.append(_report_blocker(BlockerCode.VIDEO_MISSING))
    code = report_gate(manifest.validation_report, manifest.policy)
    if code is not None:
        blockers.append(_report_blocker(code))
    return blockers


def report_gate(
    report: ManifestValidationReport | None, policy: ManifestPolicy | None
) -> BlockerCode | None:
    """Why a validation-only version's report does not clear it, or None when it does.

    It clears only a finished report checked against the active policy version that passed with
    no blockers (ready_for_approval): the same report content_status calls READY_FOR_APPROVAL.
    Without an active policy NO_ACTIVE_POLICY already blocks.
    """
    if report is None or report.state is not ExecutionState.SUCCEEDED:
        return BlockerCode.VALIDATION_MISSING
    if policy is not None and (
        report.policy_bundle_id != policy.policy_bundle_id
        or report.policy_bundle_version != policy.version
    ):
        return BlockerCode.VALIDATION_STALE
    if report.outcome is Outcome.FAIL:
        return BlockerCode.VALIDATION_FAILED
    if report.outcome is Outcome.NEEDS_REVIEW:
        return BlockerCode.VALIDATION_UNRESOLVED
    if report.outcome is not Outcome.PASS or not report.ready_for_approval:
        return BlockerCode.VALIDATION_INCOMPLETE
    return None


def _report_blocker(code: BlockerCode) -> ApprovalBlocker:
    # The manifest's validation_report names the report; no run or rule is the cause alone.
    return _blocker(code, message=_REPORT_MESSAGES[code])


def media_blockers(
    entries: Iterable[ManifestMediaAuthorization], channel: Channel, now: datetime
) -> list[ApprovalBlocker]:
    # Uploaded media showing a person (or not known not to) needs a current authorization
    # reference that covers the channel.
    blockers: list[ApprovalBlocker] = []
    for entry in entries:
        if entry.authorization_expires_at is not None and entry.authorization_expires_at <= now:
            blockers.append(_blocker(BlockerCode.MEDIA_AUTHORIZATION_EXPIRED))
        if entry.identifiable_person is IdentifiablePerson.NO:
            continue
        if entry.usage_authorization_ref is None:
            blockers.append(_blocker(BlockerCode.MEDIA_AUTHORIZATION_MISSING))
        elif channel.value not in entry.permitted_channels:
            blockers.append(_blocker(BlockerCode.MEDIA_CHANNEL_NOT_PERMITTED))
    return blockers


def stale_findings(
    approved: ApprovalManifest,
    expires_at: datetime | None,
    current: VersionState,
    now: datetime,
) -> list[StaleFinding]:
    """Why an approval with this manifest no longer covers the creative.

    current is the state of the creative's current version. Within the same version, the image
    and validation runs must still be the approved ones; media authorizations must not have
    expired.
    """
    findings: list[StaleFinding] = []
    now_manifest = current.manifest
    approved_version = approved.creative.version
    if approved_version != current.current_version:
        findings.append(
            StaleFinding(
                StaleReason.CONTENT_CHANGED,
                {"approved_version": approved_version, "current_version": current.current_version},
            )
        )
    else:
        if approved.asset != now_manifest.asset or approved.assets != now_manifest.assets:
            findings.append(
                StaleFinding(StaleReason.ASSET_CHANGED, _asset_change(approved, now_manifest))
            )
        # Compared as a set: reordering a list's images changes the asset list (above), not
        # the runs that checked them.
        if (
            _run_set(approved.validation_runs) != _run_set(now_manifest.validation_runs)
            or approved.validation_report != now_manifest.validation_report
        ):
            findings.append(
                StaleFinding(
                    StaleReason.VALIDATION_CHANGED,
                    {
                        "approved_runs": _run_ids(approved.validation_runs),
                        "current_runs": _run_ids(now_manifest.validation_runs),
                    }
                    | _report_ids(approved.validation_report, now_manifest.validation_report),
                )
            )
    if _image_unchecked(approved):
        findings.append(
            StaleFinding(
                StaleReason.IMAGE_NOT_VALIDATED,
                {"post_format": approved.placement.post_format.value},
            )
        )
    if approved.policy != now_manifest.policy:
        findings.append(
            StaleFinding(
                StaleReason.POLICY_CHANGED,
                {
                    "approved_policy_version": _policy_version(approved.policy),
                    "current_policy_version": _policy_version(now_manifest.policy),
                },
            )
        )
    findings.extend(_study_findings(approved.study, current.latest_snapshot, now))
    expired_media = [
        str(entry.upload_id)
        for entry in approved.media_authorizations
        if entry.authorization_expires_at is not None and entry.authorization_expires_at <= now
    ]
    if expired_media:
        findings.append(
            StaleFinding(StaleReason.MEDIA_AUTHORIZATION_EXPIRED, {"upload_ids": expired_media})
        )
    if expires_at is not None and expires_at <= now:
        findings.append(StaleFinding(StaleReason.EXPIRED, {"expires_at": expires_at.isoformat()}))
    return findings


def _image_unchecked(approved: ApprovalManifest) -> bool:
    # The format needs a validated image but the approval holds no image check: a Story approved
    # before NRC-32 made Story images go through the same check as feed images.
    if approved.placement.post_format not in IMAGE_POST_FORMATS:
        return False
    if approved.asset is None:
        return True
    if approved.manifest_schema == CLIENT_MANIFEST_SCHEMA:
        # A client post's image is checked in its validation report, pinned to the version's
        # media; a report that clears the gate had to complete that image check.
        return report_gate(approved.validation_report, approved.policy) is not None
    return all(run.input_kind is not ValidationInputKind.IMAGE for run in approved.validation_runs)


def _blocker(
    code: BlockerCode,
    *,
    kind: ValidationInputKind | None = None,
    run_id: UUID | None = None,
    rule_id: str | None = None,
    message: str | None = None,
    account_id: UUID | None = None,
) -> ApprovalBlocker:
    return ApprovalBlocker(
        code=code,
        message=BLOCKER_MESSAGES[code] if message is None else message,
        input_kind=kind,
        validation_run_id=run_id,
        rule_id=rule_id,
        channel_account_id=account_id,
    )


def channel_rule_blocker(rule_id: str, account_id: UUID, network: Channel) -> ApprovalBlocker:
    return _blocker(
        BlockerCode.CHANNEL_RULES_NOT_CHECKED,
        rule_id=rule_id,
        account_id=account_id,
        message=f"The active policy has a {network.value} rule ({rule_id}) this draft was not "
        f"checked against. Drop the account or validate a {network.value} draft.",
    )


def _not_open(latest: LatestSnapshot | None, now: datetime) -> RecruitmentPhase | None:
    # Why the study is not open to recruitment at now (CLOSED without a snapshot), or None.
    if latest is None:
        return RecruitmentPhase.CLOSED
    phase = latest.phase(now)
    return None if phase is RecruitmentPhase.ACTIVE else phase


def _study_blockers(
    pinned: ManifestStudy, latest: LatestSnapshot | None, now: datetime
) -> list[ApprovalBlocker]:
    blockers = []
    not_open = _not_open(latest, now)
    if not_open is not None:
        blockers.append(_blocker(BlockerCode.STUDY_CLOSED, message=_NOT_OPEN_MESSAGES[not_open]))
    if latest is not None and latest.snapshot_id != pinned.snapshot_id:
        blockers.append(_blocker(BlockerCode.STUDY_CHANGED))
    return blockers


def _study_findings(
    pinned: ManifestStudy, latest: LatestSnapshot | None, now: datetime
) -> list[StaleFinding]:
    findings = []
    latest_version = None if latest is None else latest.version
    not_open = _not_open(latest, now)
    if not_open is not None:
        findings.append(
            StaleFinding(
                StaleReason.STUDY_CLOSED,
                {"snapshot_version": latest_version, "recruitment": not_open.value},
            )
        )
    if latest is not None and latest.snapshot_id != pinned.snapshot_id:
        findings.append(
            StaleFinding(
                StaleReason.STUDY_CHANGED,
                {
                    "approved_snapshot_version": pinned.snapshot_version,
                    "current_snapshot_version": latest_version,
                },
            )
        )
    return findings


def _expected_hash(kind: ValidationInputKind, manifest: ApprovalManifest) -> str | None:
    return _content_hash(
        kind,
        prompt=manifest.content.prompt,
        caption=manifest.content.caption,
        checksum=None if manifest.asset is None else manifest.asset.checksum_sha256,
    )


def _content_hash(
    kind: ValidationInputKind, *, prompt: str | None, caption: str | None, checksum: str | None
) -> str | None:
    # What a current run of this kind must have checked. None: nothing to check (no caption or
    # no image or video yet). Brief and caption hashes are the ones the validation worker stores.
    if kind in MEDIA_KINDS:
        return checksum
    if kind is ValidationInputKind.TEXT:
        return None if caption is None else input_hash(kind, caption)
    if kind is ValidationInputKind.BRIEF:
        # Only generated versions get here, and they always have a prompt.
        return None if prompt is None else input_hash(kind, prompt)
    # Image text is advice, not an approval input (api#56): a kind that gets here by mistake must
    # not be checked against the brief's hash.
    raise AppError(f"No approval content hash for input kind {kind.value}.")


def _image_pin(asset: ManifestAsset | None) -> ImageRunPin | None:
    # The stored image a current image run must name; None without a stored object version.
    if asset is None or asset.s3_version_id is None:
        return None
    return ImageRunPin(asset_id=asset.asset_id, s3_version_id=asset.s3_version_id)


def _run_gate(
    kind: ValidationInputKind,
    run: StoredRun | None,
    expected_hash: str,
    expected_pin: ImageRunPin | None,
    policy: ManifestPolicy | None,
) -> Evaluation:
    is_media = kind in MEDIA_KINDS
    if run is None:
        code = _NOT_VALIDATED.get(kind, BlockerCode.VALIDATION_MISSING)
        return Evaluation([_blocker(code, kind=kind)], [])
    if policy is None:
        # NO_ACTIVE_POLICY already blocks; nothing can be current without a policy.
        return Evaluation([], [])
    if (
        run.policy_bundle_id != policy.policy_bundle_id
        or run.policy_bundle_version != policy.version
        or run.input_hash != expected_hash
        # Equal bytes are not enough: the run must have checked this asset's stored version.
        or (is_media and (expected_pin is None or run.image_pin != expected_pin))
    ):
        code = _NOT_VALIDATED.get(kind, BlockerCode.VALIDATION_STALE)
        return Evaluation([_blocker(code, kind=kind, run_id=run.id)], [])
    return _result_gate(run)


def _result_gate(run: StoredRun) -> Evaluation:
    # The run is current; what its outcome, rule results and coverage gaps allow.
    blockers: list[ApprovalBlocker] = []
    items: list[RequiredAdjudication] = []
    failed = run.outcome is Outcome.FAIL
    unread = _unread_codes(run)
    for result in run.rule_results:
        value = result.result
        if value is RuleResultValue.FAIL and result.mandatory:
            failed = True
        elif value is RuleResultValue.UNABLE_TO_ASSESS and result.mandatory:
            unread_code = unread.get(result.rule_id)
            blockers.append(
                _blocker(
                    BlockerCode.RULE_UNABLE_TO_ASSESS,
                    kind=run.input_kind,
                    run_id=run.id,
                    rule_id=result.rule_id,
                    message=None if unread_code is None else _UNREAD_MESSAGES[unread_code],
                )
            )
        elif value is RuleResultValue.NEEDS_REVIEW or value is RuleResultValue.FAIL:
            items.append(
                RequiredAdjudication(
                    validation_run_id=run.id,
                    input_kind=run.input_kind,
                    rule_id=result.rule_id,
                    rule_version=result.rule_version,
                    mandatory=result.mandatory,
                    result=value,
                )
            )
    if failed:
        # A FAIL can't be adjudicated away, so nothing else about the run matters.
        return Evaluation(
            [_blocker(BlockerCode.VALIDATION_FAILED, kind=run.input_kind, run_id=run.id)], []
        )
    reviewable = reviewable_gaps(run)
    # All or nothing: one gap a reviewer can't clear keeps the run blocked, whatever else it has.
    clearable = len(reviewable) == len(uncovered_gaps(run))
    if not clearable:
        blockers.append(
            _blocker(BlockerCode.VALIDATION_INCOMPLETE, kind=run.input_kind, run_id=run.id)
        )
    explained = explained_outcome(run)
    if clearable and reviewable:
        # The gaps the approver acknowledges are what hold the run at NEEDS_REVIEW.
        explained = max(explained, Outcome.NEEDS_REVIEW, key=_STRICTNESS.__getitem__)
    if run.outcome is None or _STRICTNESS[run.outcome] > _STRICTNESS[explained]:
        # Stricter than the rule results and reviewable gaps make it (NEEDS_REVIEW with every rule
        # passed and no such gap, or no outcome): something outside them decided it, so a
        # reviewer can't settle it.
        blockers.append(
            _blocker(BlockerCode.VALIDATION_UNRESOLVED, kind=run.input_kind, run_id=run.id)
        )
    gaps = [
        RequiredGapAcknowledgement(
            validation_run_id=run.id,
            input_kind=run.input_kind,
            gap_id=identifier,
            code=code,
            reason=gap.reason,
        )
        for identifier, code, gap in reviewable
    ]
    return Evaluation(blockers, items, gaps)


def explained_outcome(run: StoredRun) -> Outcome:
    # The outcome the run's rule results alone give, decided as app.services.rules.outcome_of
    # decides a stored run's outcome.
    outcome = Outcome.PASS
    for result in run.rule_results:
        if result.result is RuleResultValue.FAIL and result.mandatory:
            return Outcome.FAIL
        if result.result is RuleResultValue.FAIL or (
            result.result in _UNSETTLED and result.mandatory
        ):
            outcome = Outcome.NEEDS_REVIEW
    return outcome


def uncovered_gaps(run: StoredRun) -> list[CoverageGap]:
    """Coverage gaps that name no rule (no policy context, no rules selected, a code-only or
    simulated check) or a rule the run has no result for.

    A gap on a rule with a result belongs to that rule: a mandatory one already blocks as
    UNABLE_TO_ASSESS, an optional one is a warning.
    """
    with_result = {result.rule_id for result in run.rule_results}
    return [gap for gap in run.coverage_gaps if gap.rule_id not in with_result]


def gap_id(code: CoverageGapCode, position: int) -> str:
    # A gap's id within its run: its code and its place in the run's coverage_gaps. A stored run
    # is never changed, so the id stays the same for as long as the run is the current one.
    return f"{code.value}:{position}"


def reviewable_gaps(run: StoredRun) -> list[tuple[str, CoverageGapCode, CoverageGap]]:
    """The run's uncovered gaps a reviewer may acknowledge (REVIEWABLE_GAPS), with their ids.

    A gap without a code (stored before codes existed) is never reviewable.
    """
    with_result = {result.rule_id for result in run.rule_results}
    return [
        (gap_id(gap.code, position), gap.code, gap)
        for position, gap in enumerate(run.coverage_gaps)
        if gap.rule_id not in with_result and gap.code is not None and gap.code in REVIEWABLE_GAPS
    ]


def _unread_codes(run: StoredRun) -> dict[str, CoverageGapCode]:
    # The rules of an image run whose text was not read, and why (the code of the rule's gap).
    return {
        gap.rule_id: gap.code
        for gap in run.coverage_gaps
        if gap.rule_id is not None and gap.code is not None and gap.code in _UNREAD_MESSAGES
    }


def authorization_of(upload: MediaUpload) -> ManifestMediaAuthorization:
    # The upload's usage authorization as the manifest records it.
    return ManifestMediaAuthorization(
        upload_id=upload.id,
        identifiable_person=upload.identifiable_person,
        usage_authorization_ref=upload.usage_authorization_ref,
        permitted_channels=sorted(upload.permitted_channels),
        authorization_expires_at=upload.authorization_expires_at,
    )


def _asset_change(approved: ApprovalManifest, now: ApprovalManifest) -> dict[str, object]:
    details: dict[str, object] = {
        "approved_asset_id": _asset_id(approved.asset),
        "current_asset_id": _asset_id(now.asset),
    }
    if approved.assets is not None or now.assets is not None:
        # NRC-32: the image lists, in order (empty for a single image).
        details["approved_asset_ids"] = [str(a.asset_id) for a in approved.assets or ()]
        details["current_asset_ids"] = [str(a.asset_id) for a in now.assets or ()]
    return details


def _run_set(runs: Sequence[ManifestValidationRun]) -> set[str]:
    return {run.model_dump_json() for run in runs}


def _asset_id(asset: ManifestAsset | None) -> str | None:
    return None if asset is None else str(asset.asset_id)


def _policy_version(policy: ManifestPolicy | None) -> int | None:
    return None if policy is None else policy.version


def _run_ids(runs: Sequence[ManifestValidationRun]) -> list[str]:
    return [str(run.validation_run_id) for run in runs]


def _report_ids(
    approved: ManifestValidationReport | None, current: ManifestValidationReport | None
) -> dict[str, object]:
    # Only validation-only manifests have a report; v1 findings keep their exact details.
    if approved is None and current is None:
        return {}
    return {
        "approved_report_id": None if approved is None else str(approved.report_id),
        "current_report_id": None if current is None else str(current.report_id),
    }
