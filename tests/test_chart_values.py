# The Helm chart's values (NRC-26) checked against the app they deploy: the staging settings are
# ones the app accepts, and the media worker's /tmp and memory fit what the worker does. Offline:
# the files are read as text (the CI chart job renders the chart itself).

import base64
import importlib.util
import itertools
import re
from typing import Final
from urllib.parse import urlsplit

import httpx
import pytest
from pydantic import SecretStr

from app.api.deps import get_approval_rules
from app.core.config import Settings
from app.main import create_app
from app.services import ad_runs
from app.services.ad_audience import build_audience_policy
from app.services.channel_accounts import CALLBACK_PATH, meta_config
from app.services.providers.meta_ads_api import SimulatedMetaAds, build_meta_ads_api
from app.services.providers.meta_publisher import HttpMetaPublisher
from app.services.providers.ocr import TEXTRACT_ENGINE_VERSION, engine_version_for
from app.services.providers.pinned_models import PINNED_MODELS
from app.services.providers.text_judge import image_judge_model_id
from app.workers.ad_spend import check_settings as check_ad_spend_settings
from app.workers.connector import check_worker_settings
from app.workers.publications import build_publishing, check_publishing_settings
from tests.conftest import ROOT

CHART: Final = ROOT / "deploy" / "helm" / "nrc-marketing-api"
MEBIBYTE: Final = 1024 * 1024
# PYTHONDONTWRITEBYTECODE is for Python itself; every other staging key must be a setting.
NOT_SETTINGS: Final = frozenset({"PYTHONDONTWRITEBYTECODE"})
STAGING_MODEL: Final = "mistral.mistral-large-3-675b-instruct"
STAGING_CALLBACK: Final = (
    "https://els0kigjmb.execute-api.us-east-1.amazonaws.com/stg/webhooks/meta/oauth/callback"
)
# API Gateway's stage, dropped before the request reaches the pods.
STAGE_PREFIX: Final = "/stg"
CALLBACK_ROUTE: Final = "meta_oauth_callback"


def _section(path_name: str, key: str) -> str:
    # The lines of one top-level key of a values file, e.g. "env" or "mediaWorker".
    text = (CHART / path_name).read_text(encoding="utf-8")
    match = re.search(rf"^{key}:\n((?:[ #\n].*\n?)*)", text, re.MULTILINE)
    assert match is not None, f"{path_name} has no {key}: section"
    return match.group(1)


def _staging_env() -> dict[str, str]:
    pairs = re.findall(r"^  ([A-Z][A-Z0-9_]*): (.+)$", _section("values-staging.yaml", "env"), re.M)
    return {key: _scalar(value) for key, value in pairs}


def _scalar(value: str) -> str:
    # YAML quoting: single quotes keep JSON's double quotes (ADS_SITE_PRESETS), '' is one quote.
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] == "'":
        return value[1:-1].replace("''", "'")
    return value.strip('"')


def _mebibytes(section: str, pattern: str) -> int:
    match = re.search(pattern, section, re.MULTILINE)
    assert match is not None, pattern
    return int(match.group(1)) * MEBIBYTE


def test_every_staging_env_key_is_a_setting() -> None:
    # A misspelt key (POLICY_SOURCE_BUCKETS) would be ignored silently and the feature stay off.
    fields = {name.upper() for name in Settings.model_fields}

    unknown = sorted(set(_staging_env()) - fields - NOT_SETTINGS)

    assert unknown == []


def test_staging_env_is_accepted_by_the_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    # The pods read these from the ConfigMap; secrets (DATABASE_URL, Meta) come from Secrets.
    monkeypatch.delenv("MALWARE_SCAN_MODE", raising=False)
    for key, value in _staging_env().items():
        monkeypatch.setenv(key, value)

    settings = Settings(_env_file=None)

    assert settings.app_env == "staging"
    assert settings.policy_source_bucket == "nrc-stg-policy-694702802041"
    assert settings.policy_source_bucket != settings.aws_s3_bucket
    # Never the simulator in staging: the media worker reads the GuardDuty scan tag (NRC-69).
    assert settings.malware_scan_mode == "live"


def _staging_settings(monkeypatch: pytest.MonkeyPatch) -> Settings:
    # The ConfigMap values plus stand-ins for what the pods get from Secrets. The stand-ins are
    # fake (the real ones live in Secrets Manager) and only let the app build its Meta config.
    monkeypatch.delenv("MALWARE_SCAN_MODE", raising=False)
    monkeypatch.delenv("PUBLISHING_MODE", raising=False)
    for key, value in _staging_env().items():
        monkeypatch.setenv(key, value)
    fake_key = "k1:" + base64.urlsafe_b64encode(bytes(32)).decode()
    return Settings(
        _env_file=None,
        meta_app_id="000000000000000",
        meta_app_secret=SecretStr("fake-app-secret"),
        token_encryption_key=SecretStr(fake_key),
    )


def test_staging_validates_text_and_images_live_on_the_chosen_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # What the connector worker uses: never the simulator, which can't be approved.
    settings = _staging_settings(monkeypatch)

    assert settings.validation_model_mode == "live"
    assert settings.bedrock_validation_model_id == STAGING_MODEL
    assert settings.image_validation_mode == "live"
    assert image_judge_model_id(settings) == STAGING_MODEL
    assert engine_version_for(settings) == TEXTRACT_ENGINE_VERSION


def test_staging_lists_every_approved_image_model_with_soul_as_the_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The picker shows what GET /generation-models lists: without a words-in-image model the
    # web app's "With words" list is empty (staging, 7 Dec 2026).
    settings = _staging_settings(monkeypatch)

    assert settings.enabled_image_models == (
        "higgsfield-ai/soul/v2/standard",
        "marketing-studio/image",
        "ideogram/v4.0",
    )
    assert settings.higgsfield_model == "higgsfield-ai/soul/v2/standard"
    assert set(settings.enabled_image_models) <= PINNED_MODELS.keys()
    assert any(PINNED_MODELS[model].text_in_image for model in settings.enabled_image_models)
    # Without the templates switch a draft with image text is refused, so the words-in-image
    # model would be listed and unusable.
    assert settings.generation_prompt_templates_enabled is True


async def test_staging_approvals_expire_after_one_day_with_a_separate_reviewer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The rules the approval routes get, so a weekend approval is expired on Monday.
    rules = await get_approval_rules(_staging_settings(monkeypatch))

    assert rules.validity_days == 1
    assert rules.require_separation is True


def test_staging_meta_callback_is_the_registered_uri_on_a_path_the_api_serves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = meta_config(_staging_settings(monkeypatch))

    assert config is not None
    assert config.redirect_uri == STAGING_CALLBACK
    assert config.mode == "development"
    path = urlsplit(config.redirect_uri).path
    assert path == STAGE_PREFIX + CALLBACK_PATH
    # The app mounts the callback outside /v1, where API Gateway sends it.
    assert create_app().url_path_for(CALLBACK_ROUTE) == CALLBACK_PATH


async def test_staging_publishes_live_through_the_approval_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Live, never the simulator: the worker starts (guard wired, Meta secret, token key and bucket
    # all present) and posts through the real Graph API adapter, after the approval guard.
    settings = _staging_settings(monkeypatch)
    assert _staging_env()["PUBLISHING_MODE"] == "live"
    assert settings.publishing_mode == "live"

    check_publishing_settings(settings)
    async with httpx.AsyncClient() as http:
        publishing = build_publishing(settings, http)

    assert isinstance(publishing.publisher, HttpMetaPublisher)
    assert publishing.guard is not None
    assert publishing.cipher is not None
    assert publishing.media is not None


async def test_staging_runs_ads_in_the_labelled_simulator(monkeypatch: pytest.MonkeyPatch) -> None:
    # NRC-65's evidence (Prabhu, 10 Dec): nothing reaches Meta until #96 and the stop-all
    # rehearsal pass. The API builds the simulator and targets the Doral test site; the worker
    # starts and has no live ads to sweep.
    settings = _staging_settings(monkeypatch)
    assert _staging_env()["ADS_MODE"] == "simulator"
    assert settings.ads_mode == "simulator"
    assert list(settings.ads_site_presets) == ["doral"]

    check_worker_settings(settings)
    async with httpx.AsyncClient() as http:
        api = build_meta_ads_api(settings, http)
        worker_ads = ad_runs.worker_runtime(settings, http)
    build_audience_policy(settings)

    assert isinstance(api, SimulatedMetaAds)
    assert api.simulated
    assert worker_ads is None


def _api_value(pattern: str) -> str:
    match = re.search(pattern, _section("values-staging.yaml", "api"), re.MULTILINE)
    assert match is not None, pattern
    return match.group(1)


def test_staging_simulated_ads_run_on_one_api_replica() -> None:
    # The simulator keeps ad objects in the API pod's memory (Vishnu, #111), so create, activate
    # and pause must reach the same pod: one replica, no HPA. No PDB either: minAvailable 1 on
    # one pod would block every node drain.
    assert _staging_env()["ADS_MODE"] == "simulator"
    assert _api_value(r"^  replicas: (\d+)$") == "1"
    assert _api_value(r"^  hpa:\n    enabled: (\w+)$") == "false"
    assert _api_value(r"^  pdb:\n    enabled: (\w+)$") == "false"


def test_the_chart_refuses_simulated_ads_on_more_than_one_api_replica() -> None:
    # The CI chart job renders it: --set api.replicas=2 or api.hpa.enabled=true must fail with
    # these messages. Here: the API template runs the guard, and the guard checks both.
    templates = CHART / "templates"
    helpers = (templates / "_helpers.tpl").read_text(encoding="utf-8")
    api = (templates / "api.yaml").read_text(encoding="utf-8")
    guard = helpers[helpers.index('{{- define "nrc.adsSimulatorGuard" -}}') :]
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")

    assert api.startswith('{{- include "nrc.adsSimulatorGuard" . }}')
    assert 'eq (toString (.Values.env.ADS_MODE | default "off")) "simulator"' in guard
    assert "ne (int .Values.api.replicas) 1" in guard
    assert "if .Values.api.hpa.enabled" in guard
    for message, flag in (
        ("api.replicas must be 1", "--set api.replicas=2"),
        ("api.hpa.enabled must be false", "--set api.hpa.enabled=true"),
    ):
        assert message in guard
        assert re.search(rf'refuses "{re.escape(message)}" .*\\\n\s+{re.escape(flag)}', ci)


def test_media_worker_tmp_holds_an_upload_and_a_leftover() -> None:
    # One upload streams to /tmp at a time, and a restart can leave the previous one behind.
    defaults = Settings.model_fields
    largest = max(
        int(defaults[name].default)
        for name in ("upload_video_max_bytes", "upload_image_max_bytes", "policy_source_max_bytes")
    )

    tmp = _mebibytes(_section("values.yaml", "mediaWorker"), r"^  tmpSizeLimit: (\d+)Mi$")

    assert tmp >= 2 * largest


def test_media_worker_memory_limit_is_above_the_tool_limit() -> None:
    # Each ffprobe/ffmpeg child may use VIDEO_TOOL_MEMORY_BYTES of address space; the container's
    # limit must leave the worker room on top, so the child fails before the container is killed.
    section = _section("values.yaml", "mediaWorker")
    limit = _mebibytes(section, r"^    limits: \{memory: (\d+)Mi")
    tool = int(Settings.model_fields["video_tool_memory_bytes"].default)

    assert limit >= tool + 256 * MEBIBYTE


def test_media_worker_runs_the_media_worker_module() -> None:
    template = (CHART / "templates" / "media-worker.yaml").read_text(encoding="utf-8")
    match = re.search(r'command: \["python", "-m", "([a-z_.]+)"\]', template)

    assert match is not None
    assert match.group(1) == "app.workers.media"
    assert importlib.util.find_spec(match.group(1)) is not None


# The ad spend sync CronJob (NRC-54).
AD_SPEND_TEMPLATE: Final = CHART / "templates" / "ad-spend-sync-cronjob.yaml"
# What the stopping sync needs after its grace: cancel, free its set, close the engine.
AD_SPEND_CLEANUP_SECONDS: Final = 10
MINUTES_PER_HOUR: Final = 60


def _ad_spend_value(path_name: str, key: str) -> str:
    match = re.search(rf"^  {key}: (.+)$", _section(path_name, "adSpendSync"), re.MULTILINE)
    assert match is not None, f"{path_name} adSpendSync has no {key}"
    return match.group(1).strip().strip('"')


def _staging_secrets(key: str) -> list[str]:
    match = re.search(rf"^  {key}: \[(.*)\]$", _section("values-staging.yaml", "secrets"), re.M)
    assert match is not None, f"values-staging.yaml secrets has no {key}"
    return [name.strip() for name in match.group(1).split(",")]


def test_ad_spend_sync_runs_the_ad_spend_module() -> None:
    template = AD_SPEND_TEMPLATE.read_text(encoding="utf-8")
    match = re.search(r'command: \["python", "-m", "([a-z_.]+)"\]', template)

    assert match is not None
    assert match.group(1) == "app.workers.ad_spend"
    assert importlib.util.find_spec(match.group(1)) is not None


def test_ad_spend_sync_runs_once_per_schedule_without_overlap() -> None:
    # The worker makes one pass and exits; the CronJob must not run two passes at once or
    # restart a failed pass in place.
    template = AD_SPEND_TEMPLATE.read_text(encoding="utf-8")

    assert "kind: CronJob" in template
    assert "concurrencyPolicy: Forbid" in template
    assert "restartPolicy: Never" in template
    assert _ad_spend_value("values.yaml", "backoffLimit") == "0"


def test_ad_spend_sync_is_off_by_default_and_on_in_staging() -> None:
    assert _ad_spend_value("values.yaml", "enabled") == "false"
    assert _ad_spend_value("values-staging.yaml", "enabled") == "true"
    assert _staging_env()["AD_SPEND_SYNC_ENABLED"] == "true"
    # The worker database role, and the Meta app and key that open the sealed tokens.
    assert _staging_secrets("adSpend") == ["marketing-db-worker", "marketing-meta"]


def test_ad_spend_sync_runs_more_often_than_a_set_falls_due() -> None:
    # A set is due AD_SPEND_SYNC_INTERVAL_SECONDS after its last sync started, and a run lists the
    # due sets when it starts: runs exactly one interval apart would find most sets not yet due
    # and sync them only every other run.
    minute, hour, *rest = _ad_spend_value("values.yaml", "schedule").split()
    assert hour == "*"
    assert rest == ["*", "*", "*"]
    minutes = sorted(int(value) for value in minute.split(","))
    gaps = [b - a for a, b in itertools.pairwise(minutes)]
    gaps.append(minutes[0] + MINUTES_PER_HOUR - minutes[-1])
    interval = int(Settings.model_fields["ad_spend_sync_interval_seconds"].default)

    assert max(gaps) * 60 < interval


def test_ad_spend_sync_grace_period_covers_the_stop_grace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # On SIGTERM the running sync gets AD_SPEND_STOP_GRACE_SECONDS, then is cancelled and frees
    # its set; the pod must live that long, or the set stays held until its lease runs out.
    grace = int(_ad_spend_value("values.yaml", "terminationGracePeriodSeconds"))
    stop_grace = _staging_settings(monkeypatch).ad_spend_stop_grace_seconds

    assert grace >= stop_grace + AD_SPEND_CLEANUP_SECONDS


def test_staging_ad_spend_settings_start_the_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    # The staging AD_SPEND_ keys are settings the app accepts, and with the Meta Secret's keys the
    # job starts instead of refusing (check_settings) or exiting as off.
    staging_keys = {key for key in _staging_env() if key.startswith("AD_SPEND_")}
    fields = {name.upper() for name in Settings.model_fields}
    settings = _staging_settings(monkeypatch)

    assert staging_keys
    assert staging_keys <= fields
    assert settings.ad_spend_sync_enabled is True
    check_ad_spend_settings(settings)
