# Shared steps of the NRC-9 video format tests: an uploaded mp4 as the media worker leaves it, and
# the run the video worker stores for a finished video validation job.

from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from tests.conftest import SeededTenant, World, as_tenant_owner, owner_sql

VIDEO_CHECKSUM = "ef" * 32


async def video_asset(
    connection: AsyncConnection,
    tenant: SeededTenant,
    *,
    study_id: UUID | None = None,
    duration_ms: int = 15_000,
    width_px: int = 1080,
    height_px: int = 1920,
) -> str:
    # An uploaded mp4 that passed inspection, as the media worker leaves it (synthetic: no bytes
    # exist behind the key).
    asset_id = uuid4()
    params = {
        "id": asset_id,
        "tenant": tenant.tenant_id,
        "study": study_id or tenant.study_id,
        "checksum": VIDEO_CHECKSUM,
        "key": f"uploads/2026/12/{asset_id}.mp4",
        "duration": duration_ms,
        "width": width_px,
        "height": height_px,
    }
    await owner_sql(
        connection,
        tenant.tenant_id,
        "INSERT INTO media_uploads (id, tenant_id, study_id, purpose, state, name,"
        " declared_mime_type, declared_size_bytes, declared_checksum_sha256, bucket, s3_key,"
        " upload_url_expires_at, identifiable_person, created_by)"
        " VALUES (:id, :tenant, :study, 'creative_media', 'READY', '[SYNTHETIC] clip.mp4',"
        " 'video/mp4', 1024, :checksum, 'synthetic-bucket', :key, now(), 'no', 'creator-a')",
        params,
    )
    await owner_sql(
        connection,
        tenant.tenant_id,
        "INSERT INTO assets (id, tenant_id, origin, upload_id, study_id, name, bucket, s3_key,"
        " s3_version_id, mime_type, width_px, height_px, size_bytes, checksum_sha256, created_by,"
        " duration_ms, frame_rate, container, video_codec, audio_codec, has_audio, inspector,"
        " inspector_version)"
        " VALUES (:id, :tenant, 'uploaded', :id, :study, '[SYNTHETIC] clip.mp4',"
        " 'synthetic-bucket', :key, 'v1', 'video/mp4', :width, :height, 1024, :checksum,"
        " 'creator-a', :duration, 30, 'mp4', 'h264', 'aac', true, 'ffprobe', 'synthetic')",
        params,
    )
    return str(asset_id)


async def finish_video_run(
    connection: AsyncConnection, world: World, job_id: UUID, outcome: str
) -> None:
    # What the video worker stores for a finished job; the owner stages it.
    async with as_tenant_owner(connection, world.a.tenant_id):
        await connection.execute(
            text(
                "INSERT INTO validation_runs (id, tenant_id, creative_id, creative_version,"
                " input_kind, state, outcome, input_hash, asset_id, asset_checksum_sha256,"
                " asset_s3_version_id, policy_bundle_id, policy_bundle_version,"
                " study_snapshot_version, reuse_key, result, created_by, evaluated_at)"
                " SELECT j.id, j.tenant_id, j.creative_id, j.creative_version, 'video',"
                " 'SUCCEEDED', :outcome, j.asset_checksum_sha256, j.asset_id,"
                " j.asset_checksum_sha256, j.asset_s3_version_id,"
                " (SELECT id FROM policy_bundles WHERE tenant_id = j.tenant_id LIMIT 1),"
                " CAST(j.policy_bundle_version AS integer), j.study_snapshot_version, j.reuse_key,"
                ' \'{"gates": [], "rule_results": [], "findings": [], "coverage_gaps": []}\','
                " 'creator-a', now() FROM jobs j WHERE j.id = :job"
            ),
            {"outcome": outcome, "job": job_id},
        )
        await connection.execute(
            text("UPDATE jobs SET state = 'SUCCEEDED' WHERE id = :job"), {"job": job_id}
        )
