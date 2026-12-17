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
        # NRC-26 validation spend caps (Prabhu, 10 Dec 2026).
        ("validation_max_cost_usd_per_check", Decimal("1.01")),
        ("validation_daily_budget_usd_per_tenant", Decimal("1000.01")),
        ("video_validation_max_cost_usd_per_minute", Decimal("10.01")),
    ],
)
def test_operator_limits_have_an_upper_bound(field: str, too_high: object) -> None:
    with pytest.raises(ValidationError, match=field):
        _settings(**{field: too_high})


def test_usage_reconciliation_defaults_are_consistent() -> None:
    settings = _settings()

    assert settings.usage_reconcile_enabled is False
    assert (settings.usage_reconcile_lag_minutes, settings.usage_reconcile_lookback_hours) == (
        90,
        48,
    )


def test_the_usage_window_must_reach_past_the_lag() -> None:
    # 90 minutes of lag plus the hour and its neighbour: 3.5 hours is the shortest window.
    assert _settings(usage_reconcile_lookback_hours=4).usage_reconcile_lookback_hours == 4
    assert _settings(usage_reconcile_lag_minutes=0, usage_reconcile_lookback_hours=2)

    with pytest.raises(ValidationError, match="USAGE_RECONCILE_LOOKBACK_HOURS"):
        _settings(usage_reconcile_lookback_hours=3)


def test_an_unconfirmed_alert_waits_past_the_lag() -> None:
    assert _settings(usage_unconfirmed_alert_hours=3).usage_unconfirmed_alert_hours == 3

    with pytest.raises(ValidationError, match="USAGE_UNCONFIRMED_ALERT_HOURS"):
        _settings(usage_unconfirmed_alert_hours=2)


@pytest.mark.parametrize(
    "bad", [{"usage_reconcile_lookback_hours": 3}, {"usage_unconfirmed_alert_hours": 2}]
)
def test_a_usage_timing_error_never_echoes_the_provider_key(bad: dict[str, int]) -> None:
    marker = "synthetic-key-not-a-secret"

    with pytest.raises(ValidationError, match="USAGE_") as caught:
        _settings(higgsfield_api_key=marker, **bad)

    assert marker not in str(caught.value)
    assert marker not in repr(caught.value.errors())


@pytest.mark.parametrize(
    ("field", "bad"),
    [
        ("usage_reconcile_lookback_hours", 24 * 31 + 1),
        ("usage_reconcile_max_pages", 0),
        ("usage_reconcile_max_pages", 101),
        ("usage_regeneration_allowance", Decimal(-1)),
        ("usage_forecast_max_items", 101),
    ],
)
def test_usage_limits_are_bounded(field: str, bad: object) -> None:
    with pytest.raises(ValidationError, match=field):
        _settings(**{field: bad})


@pytest.mark.parametrize(
    "field",
    [
        "validation_max_cost_usd_per_check",
        "validation_daily_budget_usd_per_tenant",
        "video_validation_max_cost_usd_per_minute",
    ],
)
def test_validation_spend_caps_are_never_negative(field: str) -> None:
    assert getattr(_settings(**{field: 0}), field) == 0
    with pytest.raises(ValidationError, match=field):
        _settings(**{field: Decimal("-0.01")})


@pytest.mark.parametrize(
    "field",
    [
        "generation_max_concurrent_events",
        "validation_max_concurrent_events",
        "publication_max_concurrent_events",
        "analytics_export_max_concurrent_events",
    ],
)
def test_job_class_caps_are_bounded_at_exactly_the_limit(field: str) -> None:
    assert getattr(_settings(**{field: 1}), field) == 1
    assert getattr(_settings(**{field: 100}), field) == 100
    for bad in (0, 101):
        with pytest.raises(ValidationError, match=field):
            _settings(**{field: bad})


@pytest.mark.parametrize(
    "field", ["job_cancel_lock_timeout_seconds", "job_operation_lock_timeout_seconds"]
)
def test_lock_timeouts_never_round_to_postgres_no_timeout(field: str) -> None:
    # The value becomes SET LOCAL lock_timeout in whole milliseconds, and 0 ms there means wait
    # forever: anything that rounds to 0 is refused.
    assert getattr(_settings(**{field: 0.001}), field) == 0.001
    assert getattr(_settings(**{field: 30}), field) == 30

    for bad in (0, 0.0004, 0.0009, 30.001):
        with pytest.raises(ValidationError, match=field):
            _settings(**{field: bad})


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


def test_x_waits_by_default_and_test_user_ids_parse_as_a_list() -> None:
    assert _settings().x_access_mode == "waiting"
    assert _settings().x_test_user_ids == ()

    settings = _settings(x_access_mode="test_only", x_test_user_ids="1234567890, 42")

    assert settings.x_test_user_ids == ("1234567890", "42")


@pytest.mark.parametrize("bad_id", ["@nrc_test", "12a4", "١٢"])
def test_x_test_user_ids_must_be_numeric_x_ids(bad_id: str) -> None:
    # A handle or a non-ASCII digit would never match the id X returns, so fail at start-up.
    with pytest.raises(ValidationError, match="X_TEST_USER_IDS"):
        _settings(x_test_user_ids=bad_id)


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


def test_the_upload_cleanup_error_does_not_print_other_settings() -> None:
    with pytest.raises(ValidationError, match="UPLOAD_CLEANUP_MODE=delete") as raised:
        _settings(
            app_env="production",
            upload_cleanup_mode="delete",
            higgsfield_api_key="FAKEID:not-a-real-secret",
        )
    assert "not-a-real-secret" not in str(raised.value)
    assert "input_type=dict" not in str(raised.value)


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
    ) == (5, 0.90, 0.50, 0.0)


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


@pytest.mark.parametrize("app_env", ["local", "demo", "staging"])
def test_simulated_ads_are_allowed_outside_production(app_env: str) -> None:
    # Staging runs ads in the labelled simulator (NRC-65's evidence); nothing reaches Meta.
    assert _settings(app_env=app_env, ads_mode="simulator").ads_mode == "simulator"


def test_simulated_ads_are_refused_in_production_without_printing_other_settings() -> None:
    with pytest.raises(ValidationError, match="ADS_MODE=simulator cannot be used") as raised:
        _settings(
            app_env="production",
            ads_mode="simulator",
            higgsfield_api_key="FAKEID:not-a-real-secret",
        )
    assert "not-a-real-secret" not in str(raised.value)


def test_a_timeout_error_does_not_print_other_settings() -> None:
    # A model validator's error echoes the whole input, which includes HIGGSFIELD_API_KEY.
    with pytest.raises(ValidationError, match="must be below DB_TIMEOUT_SECONDS") as raised:
        _settings(
            policy_context_timeout_seconds=10,
            db_timeout_seconds=10,
            higgsfield_api_key="FAKEID:not-a-real-secret",
        )
    assert "not-a-real-secret" not in str(raised.value)
    # Pydantic cuts the echoed input to about 50 characters, so the key can hide by position;
    # a model validator always reports the whole input dict.
    assert "input_type=dict" not in str(raised.value)


@pytest.mark.parametrize(
    ("switch", "message"),
    [
        ({"demo_stubs": True}, "DEMO_STUBS cannot be used"),
        ({"dev_jwks_file": "jwks.json"}, "DEV_JWKS_FILE cannot be used"),
        ({"malware_scan_mode": "simulator"}, "MALWARE_SCAN_MODE=simulator cannot be used"),
        ({"embedding_mode": "simulator"}, "EMBEDDING_MODE=simulator cannot be used"),
        ({"validation_model_mode": "simulator"}, "VALIDATION_MODEL_MODE=simulator cannot be used"),
    ],
)
def test_a_development_only_switch_error_does_not_print_other_settings(
    switch: dict[str, Any], message: str
) -> None:
    # Same reason as the timeout check: a model validator's error echoes the whole input.
    with pytest.raises(ValidationError, match=message) as raised:
        _settings(app_env="staging", higgsfield_api_key="FAKEID:not-a-real-secret", **switch)
    assert "not-a-real-secret" not in str(raised.value)
    # Pydantic cuts the echoed input to about 50 characters, so the key can hide by position;
    # a model validator always reports the whole input dict.
    assert "input_type=dict" not in str(raised.value)


def test_development_only_switches_are_all_named_when_set_together_in_staging() -> None:
    # One error per switch, so setting several shows every one to remove, not just the first.
    with pytest.raises(ValidationError, match="DEMO_STUBS cannot be used") as raised:
        _settings(app_env="staging", demo_stubs=True, malware_scan_mode="simulator")
    assert "MALWARE_SCAN_MODE=simulator cannot be used" in str(raised.value)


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


def test_the_video_clip_cap_defaults_to_two_fifty() -> None:
    assert _settings().video_max_cost_usd_per_clip == Decimal("2.50")


@pytest.mark.parametrize("value", [Decimal(0), Decimal(-1), Decimal("10.01")])
def test_the_video_clip_cap_is_above_zero_and_bounds_a_typo(value: Decimal) -> None:
    with pytest.raises(ValidationError, match="video_max_cost_usd_per_clip"):
        _settings(video_max_cost_usd_per_clip=value)


def test_video_settings_do_not_follow_the_image_ones() -> None:
    # Firoz, 9 Dec 2026: video has its own cap and models; only the global budget is shared.
    settings = _settings(
        generation_max_cost_usd_per_image=Decimal("0.01"),
        higgsfield_models=(),
        video_models=("kling-video/v3.0/std/text-to-video",),
    )

    assert settings.video_max_cost_usd_per_clip == Decimal("2.50")
    assert settings.video_models == ("kling-video/v3.0/std/text-to-video",)


def test_a_video_model_listed_twice_stops_start_up_without_printing_the_key() -> None:
    with pytest.raises(ValidationError, match="VIDEO_MODELS lists a model twice") as error:
        _settings(
            video_models="kling-video/v3.0/std/text-to-video,kling-video/v3.0/std/text-to-video",
            higgsfield_api_key="key-id:secret-value-not-to-print",
        )

    assert "secret-value-not-to-print" not in str(error.value)


def test_a_blank_video_models_setting_lists_none() -> None:
    assert _settings(video_models="").video_models == ()


def test_video_prompt_templates_are_off_by_default_and_apart_from_the_image_switch() -> None:
    assert _settings().video_prompt_templates_enabled is False
    on = _settings(generation_prompt_templates_enabled=True)
    assert on.video_prompt_templates_enabled is False
    assert (
        _settings(video_prompt_templates_enabled=True).generation_prompt_templates_enabled is False
    )


def test_video_limits_have_their_own_defaults() -> None:
    settings = _settings()

    assert settings.video_max_active_jobs_per_tenant == 1
    assert settings.video_daily_credit_ceiling_per_tenant == 30
    assert settings.video_credits_per_clip == 10
    assert settings.video_max_in_flight_per_provider == 2
    assert settings.video_max_attempts == 3
    assert settings.video_deadline_seconds == 1800


@pytest.mark.parametrize(
    "overrides",
    [
        {"video_max_active_jobs_per_tenant": 0},
        {"video_max_active_jobs_per_tenant": 21},
        {"video_daily_credit_ceiling_per_tenant": -1},
        {"video_daily_credit_ceiling_per_tenant": 1001},
        {"video_credits_per_clip": 0},
        {"video_credits_per_clip": 101},
        {"video_max_attempts": 0},
        {"video_max_attempts": 11},
        {"video_deadline_seconds": 59},
        {"video_deadline_seconds": 86_401},
    ],
)
def test_video_limits_are_bounded_so_a_typo_cannot_lift_them(overrides: dict[str, int]) -> None:
    with pytest.raises(ValidationError, match=next(iter(overrides))):
        _settings(**overrides)


def test_video_limits_do_not_follow_the_image_limits() -> None:
    settings = _settings(
        generation_max_active_jobs_per_tenant=7,
        generation_daily_credit_ceiling_per_tenant=70,
        generation_credits_per_image=5,
        generation_max_attempts=9,
        generation_deadline_seconds=120,
    )

    assert settings.video_max_active_jobs_per_tenant == 1
    assert settings.video_daily_credit_ceiling_per_tenant == 30
    assert settings.video_credits_per_clip == 10
    assert settings.video_max_in_flight_per_provider == 2
    assert settings.video_max_attempts == 3
    assert settings.video_deadline_seconds == 1800


def test_a_blank_video_model_means_no_default() -> None:
    settings = _settings(video_model="")

    assert settings.video_model is None
    assert settings.enabled_video_models == ()


def test_the_default_video_model_alone_is_the_enabled_list() -> None:
    assert _settings(video_model="a/b").enabled_video_models == ("a/b",)


def test_the_enabled_video_list_keeps_its_order_and_must_hold_the_default() -> None:
    assert _settings(video_model="b", video_models="a,b").enabled_video_models == ("a", "b")
    with pytest.raises(ValidationError, match="VIDEO_MODELS must include VIDEO_MODEL"):
        _settings(video_model="c", video_models="a,b")


def test_alert_email_defaults_are_off_and_safe() -> None:
    settings = _settings()
    assert settings.alert_email_mode == "off"
    assert settings.alert_email_from_address is None
    assert settings.alert_email_timeout_seconds == 10
    assert settings.alert_email_max_concurrent_events == 1
    # A process that never sends email starts without a from address or web address.
    assert settings.web_app_url is None


def test_alert_email_live_needs_a_from_address_and_names_only_the_variable() -> None:
    live: dict[str, Any] = {"alert_email_mode": "live", "web_app_url": "https://app.example.org"}
    with pytest.raises(ValidationError, match="ALERT_EMAIL_FROM_ADDRESS is not set"):
        _settings(**live)
    # A blank value (as in .env.example) means unset, not an address of "".
    with pytest.raises(ValidationError, match="ALERT_EMAIL_FROM_ADDRESS is not set"):
        _settings(**live, alert_email_from_address="")
    settings = _settings(**live, alert_email_from_address="Alerts@Example.org")
    assert settings.alert_email_from_address == "alerts@example.org"


def test_alert_email_live_needs_the_web_app_url() -> None:
    with pytest.raises(ValidationError, match="WEB_APP_URL is not set"):
        _settings(alert_email_mode="live", alert_email_from_address="alerts@example.org")


def test_alert_email_off_needs_neither_address() -> None:
    assert _settings(alert_email_mode="off", alert_email_from_address="").alert_email_mode == "off"


@pytest.mark.parametrize(
    "bad",
    [
        "Name <a@example.org>",
        "a@example.org\r\nBcc: b@example.org",
        "not-an-address",
        "ü@example.org",
    ],
)
def test_alert_email_from_address_must_be_one_plain_address(bad: str) -> None:
    with pytest.raises(ValidationError, match="alert_email_from_address"):
        _settings(alert_email_from_address=bad)


def test_alert_email_timeout_must_be_below_the_lease_in_live_mode() -> None:
    live: dict[str, Any] = {
        "alert_email_mode": "live",
        "alert_email_from_address": "alerts@example.org",
        "web_app_url": "https://app.example.org",
        "worker_lease_seconds": 30,
    }
    assert _settings(**live, alert_email_timeout_seconds=29).alert_email_timeout_seconds == 29
    with pytest.raises(
        ValidationError, match="ALERT_EMAIL_TIMEOUT_SECONDS must be below WORKER_LEASE_SECONDS"
    ):
        _settings(**live, alert_email_timeout_seconds=30)
    # The default timeout fits the default lease.
    assert _settings(**{**live, "worker_lease_seconds": 60}).alert_email_mode == "live"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("alert_email_timeout_seconds", 0),
        ("alert_email_timeout_seconds", 61),
        ("alert_email_max_concurrent_events", 0),
        ("alert_email_max_concurrent_events", 101),
    ],
)
def test_alert_email_limits_are_bounded(field: str, value: int) -> None:
    with pytest.raises(ValidationError, match=field):
        _settings(**{field: value})
