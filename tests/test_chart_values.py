# The Helm chart's values (NRC-26) checked against the app they deploy: the staging settings are
# ones the app accepts, and the media worker's /tmp and memory fit what the worker does. Offline:
# the files are read as text (the CI chart job renders the chart itself).

import base64
import importlib.util
import re
from typing import Final
from urllib.parse import urlsplit

import httpx
import pytest
from pydantic import SecretStr

from app.api.deps import get_approval_rules
from app.core.config import Settings
from app.main import create_app
from app.services.channel_accounts import CALLBACK_PATH, meta_config
from app.services.providers.meta_publisher import HttpMetaPublisher
from app.services.providers.ocr import TEXTRACT_ENGINE_VERSION, engine_version_for
from app.services.providers.pinned_models import PINNED_MODELS
from app.services.providers.text_judge import image_judge_model_id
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
    return {key: value.strip().strip('"') for key, value in pairs}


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
    # Never the simulator in staging: the media worker waits for the live scanner instead.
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
