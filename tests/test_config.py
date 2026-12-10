import base64
from decimal import Decimal
from typing import Any

import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.services.tiktok_accounts import tiktok_config

REQUIRED: dict[str, Any] = {
    "database_url": "postgresql+asyncpg://u:p@localhost/db",
    "cognito_region": "ap-south-1",
    "cognito_user_pool_id": "ap-south-1_TESTPOOL",
    "cognito_client_ids": ("c",),
    "required_scope": "marketing/api",
}


def _settings(**overrides: Any) -> Settings:
    return Settings(_env_file=None, **{**REQUIRED, **overrides})


def test_asset_url_ttl_is_at_most_fifteen_minutes() -> None:
    assert _settings(asset_url_ttl_seconds=900).asset_url_ttl_seconds == 900

    with pytest.raises(ValidationError, match="asset_url_ttl_seconds"):
        _settings(asset_url_ttl_seconds=901)


@pytest.mark.parametrize(
    ("field", "too_high"),
    [
        ("generation_daily_credit_ceiling_per_tenant", 1001),
        ("generation_credits_per_image", 101),
        ("generation_max_cost_usd_per_image", Decimal("1.01")),
        ("generation_global_budget_usd", Decimal("10000.01")),
        ("max_generated_image_bytes", 52_428_801),
        ("max_image_pixels", 100_000_001),
    ],
)
def test_operator_limits_have_an_upper_bound(field: str, too_high: object) -> None:
    with pytest.raises(ValidationError, match=field):
        _settings(**{field: too_high})


def test_cancel_lock_timeout_never_rounds_to_postgres_no_timeout() -> None:
    # The value becomes SET LOCAL lock_timeout in whole milliseconds, and 0 ms there means wait
    # forever: anything that rounds to 0 is refused.
    assert _settings(job_cancel_lock_timeout_seconds=0.001).job_cancel_lock_timeout_seconds == 0.001
    assert _settings(job_cancel_lock_timeout_seconds=30).job_cancel_lock_timeout_seconds == 30

    for bad in (0, 0.0004, 0.0009, 30.001):
        with pytest.raises(ValidationError, match="job_cancel_lock_timeout_seconds"):
            _settings(job_cancel_lock_timeout_seconds=bad)


def test_client_upload_defaults() -> None:
    settings = _settings()

    assert settings.upload_url_ttl_seconds == 600
    assert settings.upload_image_max_bytes == 20 * 1024 * 1024
    assert settings.upload_image_types == ("image/png", "image/jpeg")
    assert settings.malware_scan_mode == "live"
    assert settings.media_inspection_max_attempts == 3


@pytest.mark.parametrize(
    ("field", "bad_value"),
    [
        ("upload_url_ttl_seconds", 59),
        ("upload_url_ttl_seconds", 901),
        ("upload_image_max_bytes", 52_428_801),
        ("media_inspection_max_attempts", 0),
        ("media_inspection_max_attempts", 11),
    ],
)
def test_client_upload_limits_are_bounded(field: str, bad_value: int) -> None:
    with pytest.raises(ValidationError, match=field):
        _settings(**{field: bad_value})


def test_upload_image_types_are_normalised() -> None:
    settings = _settings(upload_image_types="image/png, IMAGE/JPEG")

    assert settings.upload_image_types == ("image/png", "image/jpeg")


def test_upload_image_types_reject_a_type_without_a_decoder() -> None:
    with pytest.raises(ValidationError, match=r"unsupported type\(s\): image/webp"):
        _settings(upload_image_types="image/png,image/webp")


@pytest.mark.parametrize("empty", ["", " , ", ()])
def test_upload_image_types_cannot_be_empty(empty: object) -> None:
    with pytest.raises(ValidationError, match="at least one MIME type"):
        _settings(upload_image_types=empty)


def test_video_upload_defaults_are_separate_from_the_image_limits() -> None:
    settings = _settings()

    assert settings.upload_video_types == ("video/mp4",)
    assert settings.upload_video_max_bytes == 100 * 1024 * 1024
    assert settings.upload_video_max_bytes != settings.upload_image_max_bytes
    assert settings.upload_video_max_seconds == 90
    assert (settings.upload_video_max_long_edge, settings.upload_video_max_short_edge) == (
        1920,
        1080,
    )
    assert settings.upload_video_max_fps == 60
    assert settings.upload_video_max_frames == 90 * 60
    assert settings.video_inspect_timeout_seconds == 30
    assert settings.video_probe_binary == "ffprobe"
    assert settings.video_decode_binary == "ffmpeg"
    assert settings.video_decode_timeout_seconds == 120
    assert settings.video_tool_memory_bytes == 2 * 1024**3
    assert settings.media_download_timeout_seconds == 300


@pytest.mark.parametrize(
    ("field", "at_limit", "over"),
    [
        ("video_decode_timeout_seconds", 900, 901),
        ("video_tool_memory_bytes", 16 * 1024**3, 16 * 1024**3 + 1),
        ("media_download_timeout_seconds", 3_600, 3_601),
        ("upload_video_max_bytes", 524_288_000, 524_288_001),
        ("upload_video_max_seconds", 600, 601),
        ("upload_video_max_long_edge", 7680, 7681),
        ("upload_video_max_fps", 120, 121),
        ("upload_video_max_frames", 100_000, 100_001),
        ("video_inspect_timeout_seconds", 300, 301),
    ],
)
def test_video_limits_are_bounded_at_exactly_the_limit(
    field: str, at_limit: int, over: int
) -> None:
    assert getattr(_settings(**{field: at_limit}), field) == at_limit
    with pytest.raises(ValidationError, match=field):
        _settings(**{field: over})


@pytest.mark.parametrize(
    ("field", "too_small"),
    [
        ("video_decode_timeout_seconds", 9),
        ("video_tool_memory_bytes", 256 * 1024**2 - 1),
        ("media_download_timeout_seconds", 9),
        ("upload_video_max_bytes", 1023),
        ("upload_video_max_seconds", 0),
        ("upload_video_max_long_edge", 0),
        ("upload_video_max_short_edge", 0),
        ("upload_video_max_fps", 0),
        ("upload_video_max_frames", 0),
        ("video_inspect_timeout_seconds", 4),
    ],
)
def test_video_limits_cannot_be_zero_or_negative(field: str, too_small: int) -> None:
    with pytest.raises(ValidationError, match=field):
        _settings(**{field: too_small})


def test_the_short_edge_is_bounded_at_exactly_its_limit() -> None:
    settings = _settings(upload_video_max_long_edge=7680, upload_video_max_short_edge=4320)

    assert settings.upload_video_max_short_edge == 4320
    with pytest.raises(ValidationError, match="upload_video_max_short_edge"):
        _settings(upload_video_max_long_edge=7680, upload_video_max_short_edge=4321)


def test_the_short_edge_cannot_be_above_the_long_edge() -> None:
    assert _settings(upload_video_max_long_edge=1000, upload_video_max_short_edge=1000)
    with pytest.raises(ValidationError, match="max_short_edge must not be above the long edge"):
        _settings(upload_video_max_long_edge=1000, upload_video_max_short_edge=1001)


def test_the_job_deadline_must_fit_the_transcript_and_the_model_call_when_video_is_on() -> None:
    # Two transcriptions of 240 s (the language check can start a second) plus a 45 s model call:
    # 525 fits, 524 does not.
    on = {"app_env": "local", "video_validation_mode": "simulator"}
    assert _settings(**on, validation_job_deadline_seconds=525)
    with pytest.raises(ValidationError, match="validation_job_deadline_seconds must be at least"):
        _settings(**on, validation_job_deadline_seconds=524)


def test_the_job_deadline_is_not_tied_to_video_settings_while_video_is_off() -> None:
    assert _settings(video_validation_mode="off", validation_job_deadline_seconds=60)


def test_the_default_deadline_fits_the_default_transcribe_timeout() -> None:
    settings = _settings(app_env="local", video_validation_mode="simulator")

    assert settings.validation_job_deadline_seconds == 600


def test_upload_video_types_are_normalised() -> None:
    assert _settings(upload_video_types=" VIDEO/MP4 ").upload_video_types == ("video/mp4",)


def test_upload_video_types_reject_a_type_the_probe_cannot_check() -> None:
    with pytest.raises(ValidationError, match=r"unsupported type\(s\): video/webm"):
        _settings(upload_video_types="video/mp4,video/webm")
    with pytest.raises(ValidationError, match=r"unsupported type\(s\): image/png"):
        _settings(upload_video_types="image/png")


@pytest.mark.parametrize("empty", ["", " , ", ()])
def test_upload_video_types_cannot_be_empty(empty: object) -> None:
    with pytest.raises(ValidationError, match="at least one MIME type"):
        _settings(upload_video_types=empty)


def test_the_probe_binary_cannot_be_blank() -> None:
    with pytest.raises(ValidationError, match="video_probe_binary"):
        _settings(video_probe_binary="")


@pytest.mark.parametrize("app_env", ["local", "demo"])
def test_malware_scan_simulator_is_allowed_in_development(app_env: str) -> None:
    settings = _settings(app_env=app_env, malware_scan_mode="simulator")

    assert settings.malware_scan_mode == "simulator"


@pytest.mark.parametrize("app_env", ["staging", "production"])
def test_malware_scan_simulator_is_refused_outside_development(app_env: str) -> None:
    with pytest.raises(ValidationError, match="MALWARE_SCAN_MODE=simulator"):
        _settings(app_env=app_env, malware_scan_mode="simulator")


@pytest.mark.parametrize(
    "prefix", ["http://media.example.org/tiktok/", "https://media.example.org", "media.example/"]
)
def test_tiktok_pull_prefixes_must_be_https_paths(prefix: str) -> None:
    # Without the trailing "/" a prefix would also match media.example.org.attacker.test.
    with pytest.raises(ValidationError, match="tiktok_verified_url_prefixes"):
        _settings(tiktok_verified_url_prefixes=prefix)


def test_tiktok_settings_parse_and_blank_means_not_configured() -> None:
    settings = _settings(
        tiktok_client_key="",
        tiktok_verified_url_prefixes="https://media.example.org/tiktok/, https://cdn.example.org/",
    )

    assert settings.tiktok_client_key is None
    assert settings.tiktok_verified_url_prefixes == (
        "https://media.example.org/tiktok/",
        "https://cdn.example.org/",
    )
    assert settings.tiktok_app_audit == "unaudited"


def test_tiktok_is_configured_only_with_every_setting() -> None:
    complete = {
        "tiktok_client_key": "sbawx1example",
        "tiktok_client_secret": "simulated-secret",
        "tiktok_oauth_redirect_uri": "https://api.example.org/webhooks/tiktok/oauth/callback",
        "web_app_url": "https://app.example.org",
        "token_encryption_key": "k1:" + base64.b64encode(b"7" * 32).decode(),
    }

    config = tiktok_config(_settings(**complete))

    assert config is not None
    assert config.audited is False
    assert tiktok_config(_settings(**{**complete, "tiktok_client_secret": ""})) is None


def test_approvals_default_to_thirty_days_and_separation_on() -> None:
    settings = _settings()

    assert (settings.approval_validity_days, settings.approval_require_separation) == (30, True)


@pytest.mark.parametrize("bad_value", [0, 366])
def test_approval_validity_is_bounded(bad_value: int) -> None:
    with pytest.raises(ValidationError, match="approval_validity_days"):
        _settings(approval_validity_days=bad_value)


@pytest.mark.parametrize(("raw", "expected"), [("false", False), ("0", False), ("true", True)])
def test_approval_separation_flag_is_parsed_strictly(raw: str, expected: bool) -> None:
    settings = _settings(app_env="local", approval_require_separation=raw)

    assert settings.approval_require_separation is expected


def test_approval_separation_flag_rejects_other_words() -> None:
    with pytest.raises(ValidationError, match="approval_require_separation"):
        _settings(app_env="local", approval_require_separation="sometimes")


@pytest.mark.parametrize("app_env", ["staging", "production"])
def test_approval_separation_cannot_be_switched_off_outside_development(app_env: str) -> None:
    with pytest.raises(ValidationError, match="APPROVAL_REQUIRE_SEPARATION=false"):
        _settings(app_env=app_env, approval_require_separation=False)


def test_upload_cleanup_defaults_follow_the_agreed_retention() -> None:
    # Development and staging defaults agreed with the product owner on 25 Nov 2026; not an
    # approved production records policy.
    settings = _settings()

    assert settings.upload_cleanup_mode == "dry_run"
    assert settings.upload_pending_retention_seconds == 86_400
    assert settings.upload_malware_retention_seconds == 0
    assert settings.upload_rejected_retention_seconds == 604_800
    assert settings.stray_object_min_age_seconds == 604_800
    assert settings.upload_cleanup_batch_size == 100
    assert settings.upload_cleanup_max_pages == 10
    assert settings.upload_cleanup_max_attempts == 5


def test_policy_source_defaults() -> None:
    settings = _settings()

    assert settings.policy_source_bucket is None
    assert settings.policy_source_max_bytes == 50 * 1024 * 1024


@pytest.mark.parametrize("blank", ["", "  "])
def test_a_blank_policy_source_bucket_means_unset(blank: str) -> None:
    assert _settings(policy_source_bucket=blank).policy_source_bucket is None


def test_policy_source_bucket_is_read_as_given() -> None:
    assert _settings(policy_source_bucket="nrc-dev-policy").policy_source_bucket == "nrc-dev-policy"


@pytest.mark.parametrize("bad_value", [1023, 104_857_601])
def test_policy_source_max_bytes_is_bounded(bad_value: int) -> None:
    with pytest.raises(ValidationError, match="policy_source_max_bytes"):
        _settings(policy_source_max_bytes=bad_value)


def test_image_types_do_not_accept_policy_types() -> None:
    with pytest.raises(ValidationError, match=r"unsupported type\(s\): application/pdf"):
        _settings(upload_image_types="application/pdf")


def test_policy_extraction_defaults() -> None:
    settings = _settings()

    assert settings.policy_source_max_pages == 500
    assert settings.policy_extraction_max_clauses == 5000
    assert settings.policy_extraction_timeout_seconds == 30
    assert settings.policy_worker_max_attempts == 3
    assert settings.policy_max_open_bundles_per_tenant == 10
    assert settings.policy_max_items_per_bundle == 2000


@pytest.mark.parametrize(
    ("field", "bad_value"),
    [
        ("upload_pending_retention_seconds", 3_599),
        ("upload_pending_retention_seconds", 2_592_001),
        ("upload_malware_retention_seconds", -1),
        ("upload_malware_retention_seconds", 604_801),
        ("upload_rejected_retention_seconds", 3_599),
        ("upload_rejected_retention_seconds", 7_776_001),
        # A stray younger than a day may still get its row: an upload URL lives 15 minutes at
        # most, and a generation job finishes long before.
        ("stray_object_min_age_seconds", 86_399),
        ("stray_object_min_age_seconds", 7_776_001),
        # DeleteObjects takes at most 1,000 keys per call.
        ("upload_cleanup_batch_size", 0),
        ("upload_cleanup_batch_size", 1_001),
        ("upload_cleanup_max_pages", 0),
        ("upload_cleanup_max_pages", 101),
        ("upload_cleanup_max_attempts", 0),
        ("upload_cleanup_max_attempts", 21),
    ],
)
def test_upload_cleanup_settings_are_bounded(field: str, bad_value: int) -> None:
    with pytest.raises(ValidationError, match=field):
        _settings(**{field: bad_value})


@pytest.mark.parametrize(
    ("field", "bad_value"),
    [
        ("policy_source_max_pages", 0),
        ("policy_source_max_pages", 5001),
        ("policy_extraction_max_clauses", 0),
        ("policy_extraction_max_clauses", 100_001),
        ("policy_extraction_timeout_seconds", 0.5),
        ("policy_extraction_timeout_seconds", 301),
        ("policy_worker_max_attempts", 0),
        ("policy_worker_max_attempts", 11),
        ("policy_max_open_bundles_per_tenant", 0),
        ("policy_max_open_bundles_per_tenant", 101),
        ("policy_max_items_per_bundle", 9),
        ("policy_max_items_per_bundle", 20_001),
    ],
)
def test_policy_extraction_settings_are_bounded(field: str, bad_value: float) -> None:
    with pytest.raises(ValidationError, match=field):
        _settings(**{field: bad_value})


@pytest.mark.parametrize(
    ("field", "edge"),
    [
        ("upload_pending_retention_seconds", 3_600),
        ("upload_malware_retention_seconds", 0),
        ("stray_object_min_age_seconds", 86_400),
        ("upload_cleanup_batch_size", 1_000),
    ],
)
def test_upload_cleanup_settings_accept_their_limits(field: str, edge: int) -> None:
    assert getattr(_settings(**{field: edge}), field) == edge


@pytest.mark.parametrize("app_env", ["local", "demo", "staging"])
def test_upload_cleanup_may_delete_outside_production(app_env: str) -> None:
    assert _settings(app_env=app_env, upload_cleanup_mode="delete").upload_cleanup_mode == "delete"


def test_upload_cleanup_delete_mode_is_refused_in_production() -> None:
    # Production stays in dry-run until NRC confirms the retention policy.
    with pytest.raises(ValidationError, match="UPLOAD_CLEANUP_MODE=delete"):
        _settings(app_env="production", upload_cleanup_mode="delete")


def test_policy_context_timeout_must_be_below_the_db_timeout() -> None:
    # Otherwise asyncpg's own timeout fires first and fails the request instead of NEEDS_REVIEW.
    assert _settings(policy_context_timeout_seconds=9, db_timeout_seconds=10)
    with pytest.raises(ValidationError, match="must be below DB_TIMEOUT_SECONDS"):
        _settings(policy_context_timeout_seconds=10, db_timeout_seconds=10)


def test_video_validation_quota_defaults() -> None:
    settings = _settings()

    assert settings.video_validation_max_active_jobs_per_tenant == 2
    assert settings.video_validation_max_jobs_per_tenant_per_day == 20


@pytest.mark.parametrize(
    ("field", "low", "high"),
    [
        ("video_validation_max_active_jobs_per_tenant", 1, 20),
        ("video_validation_max_jobs_per_tenant_per_day", 1, 10_000),
    ],
)
def test_video_validation_quotas_accept_exactly_their_limits(
    field: str, low: int, high: int
) -> None:
    assert getattr(_settings(**{field: low}), field) == low
    assert getattr(_settings(**{field: high}), field) == high


@pytest.mark.parametrize(
    ("field", "bad_value"),
    [
        ("video_validation_max_active_jobs_per_tenant", 0),
        ("video_validation_max_active_jobs_per_tenant", 21),
        ("video_validation_max_jobs_per_tenant_per_day", 0),
        ("video_validation_max_jobs_per_tenant_per_day", 10_001),
    ],
)
def test_video_validation_quotas_are_bounded(field: str, bad_value: int) -> None:
    with pytest.raises(ValidationError, match=field):
        _settings(**{field: bad_value})


def test_video_validation_is_off_by_default_and_live_is_a_mode() -> None:
    assert _settings().video_validation_mode == "off"
    # Live loads in every environment; what it lacks is reported by missing_live_video_settings.
    assert _settings(video_validation_mode="live").video_validation_mode == "live"

    with pytest.raises(ValidationError, match="video_validation_mode"):
        _settings(video_validation_mode="mock")


def test_video_provider_defaults() -> None:
    settings = _settings()

    assert settings.bedrock_video_model_id is None
    assert settings.video_transcript_s3_prefix == "video-transcripts/"
    assert settings.video_transcribe_timeout_seconds == 240
    assert settings.video_model_timeout_seconds == 45
    assert settings.video_model_max_output_tokens == 4000
    # Strict first guesses for the language floor, until measured on the staging clips.
    assert (
        settings.video_language_min_words,
        settings.video_language_min_mean_confidence,
        settings.video_language_low_word_confidence,
        settings.video_language_max_low_word_share,
    ) == (5, 0.90, 0.50, 0.10)


@pytest.mark.parametrize(
    ("field", "accepted", "refused"),
    [
        ("video_transcribe_timeout_seconds", (30, 1800), (29, 1801)),
        ("video_model_timeout_seconds", (0.001, 300), (0, 300.001)),
        ("video_model_max_output_tokens", (256, 8000), (255, 8001)),
        # The language floor (Vishnu's review of api#57).
        ("video_language_min_words", (1, 1000), (0, 1001)),
        ("video_language_min_mean_confidence", (0.001, 1), (0, 1.001)),
        ("video_language_low_word_confidence", (0.001, 1), (0, 1.001)),
        ("video_language_max_low_word_share", (0, 0.999), (-0.001, 1)),
    ],
)
def test_video_provider_limits_accept_exactly_their_limits(
    field: str, accepted: tuple[float, ...], refused: tuple[float, ...]
) -> None:
    for value in accepted:
        assert getattr(_settings(**{field: value}), field) == value
    for value in refused:
        with pytest.raises(ValidationError, match=field):
            _settings(**{field: value})


@pytest.mark.parametrize("prefix", ["video-transcripts/", "a/", "a.b_c-d/", "team/video/v1/"])
def test_the_transcript_prefix_accepts_a_folder(prefix: str) -> None:
    assert _settings(video_transcript_s3_prefix=prefix).video_transcript_s3_prefix == prefix


def test_the_transcript_prefix_is_accepted_at_200_characters_and_refused_at_201() -> None:
    at_limit = "a" * 199 + "/"
    assert _settings(video_transcript_s3_prefix=at_limit).video_transcript_s3_prefix == at_limit

    with pytest.raises(ValidationError, match="video_transcript_s3_prefix must be a folder"):
        _settings(video_transcript_s3_prefix="a" * 200 + "/")


@pytest.mark.parametrize(
    "prefix",
    [
        "",
        "/",
        "no-trailing-slash",
        "/leading/",
        "a//b/",
        "../",
        "a/../b/",
        "./",
        "a b/",
        "a\n/",
        "tränscripts/",
        "a?b/",
    ],
)
def test_the_transcript_prefix_refuses_anything_but_a_folder(prefix: str) -> None:
    with pytest.raises(ValidationError, match="video_transcript_s3_prefix must be a folder") as e:
        _settings(video_transcript_s3_prefix=prefix)

    # A field check, not a model validator: the rest of the input (the database URL) isn't echoed.
    assert "u:p@localhost" not in str(e.value)


def test_a_blank_video_model_id_means_unset() -> None:
    # BEDROCK_VIDEO_MODEL_ID= in .env.example reads as "", which must not become a model named "".
    for mode in ("off", "simulator"):
        settings = _settings(app_env="local", video_validation_mode=mode, bedrock_video_model_id="")
        assert settings.bedrock_video_model_id is None
    assert _settings(bedrock_video_model_id="  ").bedrock_video_model_id is None


@pytest.mark.parametrize("app_env", ["local", "demo"])
def test_video_validation_simulator_is_allowed_in_development(app_env: str) -> None:
    settings = _settings(app_env=app_env, video_validation_mode="simulator")

    assert settings.video_validation_mode == "simulator"


@pytest.mark.parametrize("app_env", ["staging", "production"])
def test_video_validation_simulator_is_refused_outside_development(app_env: str) -> None:
    with pytest.raises(ValidationError, match="VIDEO_VALIDATION_MODE=simulator cannot be used"):
        _settings(app_env=app_env, video_validation_mode="simulator")


def test_policy_context_timeout_is_at_least_a_millisecond() -> None:
    # statement_timeout is whole milliseconds, and 0 would mean no limit at all.
    with pytest.raises(ValidationError, match="policy_context_timeout_seconds"):
        _settings(policy_context_timeout_seconds=0.0004)


def test_video_disclosure_defaults_are_demo_values() -> None:
    settings = _settings()

    assert settings.video_disclosure_min_visible_ms == 3000
    assert settings.video_disclosure_min_contrast == 4.5
    assert settings.video_disclosure_min_height_fraction is None
    assert settings.video_rule_value_source == "demo"


@pytest.mark.parametrize(
    ("field", "low", "high"),
    [
        ("video_disclosure_min_visible_ms", 250, 60_000),
        ("video_disclosure_min_contrast", 1.0, 21.0),
        ("video_disclosure_min_height_fraction", 0.0001, 1.0),
    ],
)
def test_video_disclosure_values_accept_exactly_their_limits(
    field: str, low: float, high: float
) -> None:
    assert getattr(_settings(**{field: low}), field) == low
    assert getattr(_settings(**{field: high}), field) == high


@pytest.mark.parametrize(
    ("field", "bad_value"),
    [
        ("video_disclosure_min_visible_ms", 249),
        ("video_disclosure_min_visible_ms", 60_001),
        ("video_disclosure_min_contrast", 0.99),
        ("video_disclosure_min_contrast", 21.01),
        ("video_disclosure_min_height_fraction", 0),
        ("video_disclosure_min_height_fraction", 1.0001),
        ("video_disclosure_min_height_fraction", -0.5),
    ],
)
def test_video_disclosure_values_are_bounded(field: str, bad_value: float) -> None:
    with pytest.raises(ValidationError, match=field):
        _settings(**{field: bad_value})


def test_a_blank_minimum_height_means_not_checked() -> None:
    # VIDEO_DISCLOSURE_MIN_HEIGHT_FRACTION= in .env.example reads as "", which must mean unset.
    assert (
        _settings(video_disclosure_min_height_fraction="").video_disclosure_min_height_fraction
        is None
    )
    assert (
        _settings(video_disclosure_min_height_fraction="  ").video_disclosure_min_height_fraction
        is None
    )


@pytest.mark.parametrize("source", ["demo", "approved"])
def test_the_video_rule_value_source_accepts_its_two_values(source: str) -> None:
    assert _settings(video_rule_value_source=source).video_rule_value_source == source


@pytest.mark.parametrize("source", ["", "DEMO", "production", "approve"])
def test_the_video_rule_value_source_refuses_anything_else(source: str) -> None:
    with pytest.raises(ValidationError, match="video_rule_value_source"):
        _settings(video_rule_value_source=source)
