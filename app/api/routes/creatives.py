# Creative drafts.

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, Response, status

from app.api.deps import (
    CreativeReader,
    CreativeWriter,
    DbSession,
    DemoStubsDep,
    IdempotencyKey,
    IfMatch,
    OptionalStorageDep,
    RequestTime,
    SettingsDep,
    StorageDep,
    require_storage,
)
from app.api.etags import etag, expected_version
from app.schemas.assets import ExportManifest
from app.schemas.common import ErrorBody
from app.schemas.creatives import (
    AttachedMedia,
    CreativeCreate,
    CreativeRead,
    CreativeUpdate,
    CreativeVersionPage,
    MediaAttach,
    MediaItemsRead,
    MediaItemsSet,
)
from app.schemas.policies import GenerationEligibility
from app.schemas.validations import ValidationRunList
from app.schemas.workspace_search import DraftPage, DraftQuery
from app.services import (
    creative_media,
    creative_media_items,
    creatives,
    draft_export,
    draft_search,
    eligibility,
)

router = APIRouter(prefix="/creatives", tags=["creatives"])


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    summary="Create a draft creative",
    description="Opening the composer must not call this; create only on an explicit save. "
    "A retry with the same Idempotency-Key and body returns the original creative.",
    responses={
        404: {"model": ErrorBody, "description": "Study not found or not permitted."},
        409: {"model": ErrorBody, "description": "Study closed, or Idempotency-Key reused."},
    },
)
async def create_creative(
    body: CreativeCreate,
    ctx: CreativeWriter,
    db: DbSession,
    idempotency_key: IdempotencyKey,
    response: Response,
) -> CreativeRead:
    creative, replayed = await creatives.create_creative(db, ctx, body, idempotency_key)
    response.headers["ETag"] = etag(creative.version)
    response.headers["Location"] = f"/v1/marketing/creatives/{creative.id}"
    if replayed:
        response.headers["Idempotent-Replayed"] = "true"
    return creative


@router.post(
    "/search",
    summary="Search the drafts, one numbered page at a time",
    description="Read-only, so no Idempotency-Key: a POST only so the search words (which can "
    "hold words of a prompt) stay out of URLs and access logs (OR-102). Lists the current "
    "version of every draft in the studies the caller may use. counts holds the drafts that "
    "match every filter except validation, per check result. Days are whole UTC days, both "
    "ends included; a page past the end returns the last page. Ties sort by id.",
    responses={422: {"model": ErrorBody, "description": "Unknown field, sort or page size."}},
)
async def search_creatives(
    body: DraftQuery, ctx: CreativeReader, db: DbSession, now: RequestTime
) -> DraftPage:
    return await draft_search.search_drafts(db, ctx, body, now)


@router.get(
    "/{creative_id}",
    summary="Current version of a creative, or an older one with creative_version",
    description="Without creative_version this is the current version. With it, the text, "
    "image (asset_id), validation_runs and brief_issues are those of that version, read-only. "
    "ETag is always the current version, so edits keep using If-Match on current_version.",
    responses={404: {"model": ErrorBody, "description": "Creative or version not found."}},
)
async def get_creative(
    creative_id: UUID,
    ctx: CreativeReader,
    db: DbSession,
    response: Response,
    creative_version: Annotated[
        int | None, Query(ge=1, description="Read this version instead of the current one.")
    ] = None,
) -> CreativeRead:
    creative = await creatives.get_creative(db, ctx, creative_id, creative_version)
    response.headers["ETag"] = etag(creative.current_version)
    return creative


@router.get(
    "/{creative_id}/validation-runs",
    summary="Latest validation run of each check, for every version of a creative",
    description="One call for the whole version history: the newest stored run of each check "
    "(brief, text, image) of every version, newest version first. A version or check that was "
    "never checked has no item. There is no cap, since versions are few. "
    "GET /creatives/{id}?creative_version=N still returns one version with its own runs.",
    responses={404: {"model": ErrorBody, "description": "Creative not found."}},
)
async def list_validation_runs(
    creative_id: UUID, ctx: CreativeReader, db: DbSession
) -> ValidationRunList:
    return ValidationRunList(items=await creatives.list_validation_runs(db, ctx, creative_id))


@router.patch(
    "/{creative_id}",
    summary="Save an edit as a new version",
    description='Requires If-Match: "<version you edited>". A stale version returns 412 with '
    "details.current_version; the original prompt is never changed.",
    responses={
        404: {"model": ErrorBody},
        412: {"model": ErrorBody, "description": "Someone saved a newer version first."},
        428: {"model": ErrorBody, "description": "If-Match missing or malformed."},
    },
)
async def update_creative(
    creative_id: UUID,
    body: CreativeUpdate,
    ctx: CreativeWriter,
    db: DbSession,
    response: Response,
    if_match: IfMatch = None,
) -> CreativeRead:
    expected = expected_version(if_match)
    creative = await creatives.update_creative(db, ctx, creative_id, expected, body)
    response.headers["ETag"] = etag(creative.version)
    return creative


@router.post(
    "/{creative_id}/media",
    status_code=status.HTTP_201_CREATED,
    summary="Use an uploaded image on an Instagram post",
    description='Requires If-Match: "<current version>" and an Idempotency-Key. Instagram '
    "takes baseline JPEG only, sRGB, 4:5 to 1.91:1, 320 to 1440 px wide and up to 8 MB, so the "
    "upload is re-encoded once into a new image (white bars where the ratio is outside the "
    "range, never a crop) that becomes this version's image. Validate and approve that image; "
    "it is what Instagram receives. The upload itself is unchanged. Instagram feed versions "
    "only.",
    responses={
        404: {"model": ErrorBody, "description": "Creative or uploaded image not found."},
        409: {
            "model": ErrorBody,
            "description": "MEDIA_ATTACH_NOT_SUPPORTED (not an Instagram feed version), "
            "ASSET_ARCHIVED, or Idempotency-Key reused.",
        },
        412: {"model": ErrorBody, "description": "The version is no longer the current one."},
        422: {
            "model": ErrorBody,
            "description": "MEDIA_NOT_CONVERTIBLE: details.reason MEDIA_TOO_SMALL (under 80 px "
            "wide), MEDIA_TOO_LARGE, MEDIA_CORRUPT or MEDIA_CHANGED.",
        },
        428: {"model": ErrorBody, "description": "If-Match missing or malformed."},
        503: {"model": ErrorBody, "description": "Image storage is unavailable."},
    },
)
async def attach_media(
    creative_id: UUID,
    body: MediaAttach,
    ctx: CreativeWriter,
    db: DbSession,
    storage: StorageDep,
    settings: SettingsDep,
    idempotency_key: IdempotencyKey,
    response: Response,
    if_match: IfMatch = None,
) -> AttachedMedia:
    expected = expected_version(if_match)
    attached, replayed = await creative_media.attach_media(
        db, ctx, creative_id, expected, body, idempotency_key, storage, settings
    )
    response.headers["Location"] = f"/v1/marketing/assets/{attached.asset_id}"
    if replayed:
        response.headers["Idempotent-Replayed"] = "true"
    return attached


@router.put(
    "/{creative_id}/media-items",
    summary="Set the images of a carousel or multi-photo post, in order",
    description='Requires If-Match: "<current version>". NRC-32: a feed_image version on '
    "Instagram (carousel) or Facebook (multi-photo post) may list 2 to 10 images in the order "
    "they are shown; the list is sent whole every time. Each image must be one of this "
    "version's (generated for it, or attached with POST /creatives/{id}/media) or, on "
    "Facebook, an uploaded image of the study. Validate every image (POST /validations, "
    "input_kind image, one run per asset_id) before asking for the approval manifest: it lists "
    "the images in this order and any change of the list (order, an image added or removed) "
    "makes an approval stale. Publish with content_type multi_image and exactly these asset_ids "
    "in this order. Sending the list it already has changes nothing.",
    responses={
        404: {
            "model": ErrorBody,
            "description": "Creative not found, or an image this version can't list "
            "(details.asset_ids).",
        },
        409: {
            "model": ErrorBody,
            "description": "MEDIA_ITEMS_NOT_SUPPORTED (details.reason POST_FORMAT, "
            "MEDIA_ITEM_COUNT or MEDIA_TYPE_MISMATCH) or ASSET_ARCHIVED.",
        },
        412: {"model": ErrorBody, "description": "The version is no longer the current one."},
        428: {"model": ErrorBody, "description": "If-Match missing or malformed."},
    },
)
async def set_media_items(
    creative_id: UUID,
    body: MediaItemsSet,
    ctx: CreativeWriter,
    db: DbSession,
    response: Response,
    if_match: IfMatch = None,
) -> MediaItemsRead:
    expected = expected_version(if_match)
    items = await creative_media_items.set_media_items(db, ctx, creative_id, expected, body)
    response.headers["ETag"] = etag(items.creative_version)
    return items


@router.get(
    "/{creative_id}/media-items",
    summary="The images of a carousel or multi-photo post, in order",
    description="Defaults to the current version. Empty (revision 0) for a single-image post.",
    responses={404: {"model": ErrorBody}},
)
async def get_media_items(
    creative_id: UUID,
    ctx: CreativeReader,
    db: DbSession,
    version: Annotated[int | None, Query(ge=1, description="Defaults to the current one.")] = None,
) -> MediaItemsRead:
    return await creative_media_items.get_media_items(db, ctx, creative_id, version)


@router.get(
    "/{creative_id}/versions",
    summary="Version history, newest first",
    responses={404: {"model": ErrorBody}},
)
async def list_creative_versions(
    creative_id: UUID,
    ctx: CreativeReader,
    db: DbSession,
    cursor: Annotated[
        int | None, Query(ge=1, description="next_cursor from the last page.")
    ] = None,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
) -> CreativeVersionPage:
    return await creatives.list_versions(db, ctx, creative_id, before=cursor, limit=limit)


@router.get(
    "/{creative_id}/generation-eligibility",
    summary="Whether image generation may start for a version",
    description="Defaults to the current version. Generation is refused with 409 "
    "GENERATION_NOT_ELIGIBLE unless this returns eligible: true.",
    responses={404: {"model": ErrorBody}},
)
async def get_generation_eligibility(
    creative_id: UUID,
    ctx: CreativeReader,
    db: DbSession,
    version: Annotated[int | None, Query(ge=1, description="Defaults to the current one.")] = None,
) -> GenerationEligibility:
    return await eligibility.check_generation_eligibility(db, ctx, creative_id, version)


@router.get(
    "/{creative_id}/export",
    summary="Download the review draft (D5)",
    description="Defaults to the current version. Bundles the version's text, its newest image "
    "(generated, or an upload attached with POST /creatives/{id}/media) with a short-lived "
    "download link, and the newest stored run of each check with its outcome and coverage "
    "gaps. Reads stored data only: no check runs and no model or provider is called. A FAIL, "
    "NEEDS_REVIEW or unfinished check is exported as it stands; the draft is never an approval. "
    "409 EXPORT_NOT_READY means the version has no image yet.",
    responses={
        404: {"model": ErrorBody, "description": "Creative or version not found or not permitted."},
        409: {"model": ErrorBody, "description": "EXPORT_NOT_READY: no image for this version."},
        503: {
            "model": ErrorBody,
            "description": "Object storage is not configured or temporarily unavailable.",
        },
    },
)
async def export_creative(
    creative_id: UUID,
    ctx: CreativeReader,
    db: DbSession,
    stubs: DemoStubsDep,
    storage: OptionalStorageDep,
    settings: SettingsDep,
    version: Annotated[int | None, Query(ge=1, description="Defaults to the current one.")] = None,
) -> ExportManifest:
    if stubs is not None:
        # The local demo keeps its images in memory, so the stored-data export cannot see them.
        return await stubs.export(db, ctx, creative_id)
    return await draft_export.export_creative(
        db, ctx, creative_id, version, require_storage(storage), settings
    )
