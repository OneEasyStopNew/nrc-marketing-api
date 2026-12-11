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
from app.models.channel_accounts import AccountChannel
from app.services import linkedin_accounts, threads_accounts, x_accounts
from app.services.channel_accounts import CALLBACK_PATH, meta_config
from app.services.providers.meta_publisher import HttpMetaPublisher
from app.services.providers.ocr import TEXTRACT_ENGINE_VERSION, engine_version_for
from app.services.providers.pinned_models import PINNED_MODELS
from app.services.providers.text_judge import image_judge_model_id
from app.workers.ad_spend import check_settings as check_ad_spend_settings
from app.workers.publication_steps import build_step_senders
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


# ---- Threads, LinkedIn and X Secrets (built like marketing-meta, but optional)

DEPLOY_WORKFLOW: Final = ROOT / ".github" / "workflows" / "deploy-staging.yml"
BUILD_SECRETS: Final = ROOT / "deploy" / "build-secrets.sh"
HELPERS: Final = CHART / "templates" / "_helpers.tpl"
# Secret -> (Secrets Manager entry, {env key the app reads: JSON key in the entry}).
CHANNEL_SECRETS: Final = {
    "marketing-threads": (
        "nrc/stg/threads",
        {"THREADS_APP_ID": "app_id", "THREADS_APP_SECRET": "app_secret"},
    ),
    "marketing-linkedin": (
        "nrc/stg/linkedin",
        {"LINKEDIN_CLIENT_ID": "client_id", "LINKEDIN_CLIENT_SECRET": "client_secret"},
    ),
    "marketing-x": (
        "nrc/stg/x",
        {"X_CLIENT_ID": "client_id", "X_CLIENT_SECRET": "client_secret"},
    ),
}
# Each network's callback path and route name, served outside /v1 like Meta's.
CHANNEL_CALLBACKS: Final = {
    "THREADS_OAUTH_REDIRECT_URI": (threads_accounts.CALLBACK_PATH, "threads_oauth_callback"),
    "LINKEDIN_OAUTH_REDIRECT_URI": (linkedin_accounts.CALLBACK_PATH, "linkedin_oauth_callback"),
    "X_OAUTH_REDIRECT_URI": (x_accounts.CALLBACK_PATH, "x_oauth_callback"),
}


def _channel_secret_calls() -> dict[str, tuple[str, dict[str, str]]]:
    # The entries are the workflow step's env; the calls are in the script the step runs:
    # channel_secret "$<NAME>_SECRET" <Secret> <id key> <secret key> <ID ENV> <SECRET ENV>
    workflow = DEPLOY_WORKFLOW.read_text(encoding="utf-8")
    entries = dict(re.findall(r"^ +([A-Z]+_SECRET): (nrc/stg/[a-z0-9-]+)$", workflow, re.M))
    script = re.sub(r"\\\n +", " ", BUILD_SECRETS.read_text(encoding="utf-8"))
    calls = re.findall(
        r'^channel_secret "\$([A-Z]+_SECRET)" +(\S+) +(\S+) +(\S+) +(\S+) +(\S+)$', script, re.M
    )
    assert "        run: deploy/build-secrets.sh\n" in workflow
    return {
        secret: (entries[entry], {id_env: id_key, secret_env: secret_key})
        for entry, secret, id_key, secret_key, id_env, secret_env in calls
    }


def test_deploy_builds_each_channel_secret_from_its_entry() -> None:
    # Names and keys infra creates in Secrets Manager; the env keys are the app's settings.
    assert _channel_secret_calls() == CHANNEL_SECRETS
    for _entry, keys in CHANNEL_SECRETS.values():
        id_env, secret_env = keys
        assert id_env.lower() in Settings.model_fields
        assert Settings.model_fields[secret_env.lower()].annotation == SecretStr | None


def test_channel_secrets_reach_the_api_and_the_worker_only_and_are_optional() -> None:
    names = list(CHANNEL_SECRETS)

    assert _staging_secrets("optional") == names
    for workload in ("api", "worker"):
        assert set(names) <= set(_staging_secrets(workload)), workload
    for workload in ("mediaWorker", "policyWorker", "adSpend", "migrations"):
        assert not set(names) & set(_staging_secrets(workload)), workload
    # Meta and the database Secrets stay required: a missing one must fail the rollout.
    assert "marketing-meta" not in _staging_secrets("optional")
    assert _section("values.yaml", "secrets").count("optional: []") == 1
    helpers = HELPERS.read_text(encoding="utf-8")
    assert "{{- if has . $optional }}\n    optional: true" in helpers


def test_channel_secrets_are_listed_in_the_staging_secret_table() -> None:
    table = (CHART / "values-staging.yaml").read_text(encoding="utf-8")
    for secret, (entry, keys) in CHANNEL_SECRETS.items():
        row = re.search(rf"^#   {secret} +(.+)$", table, re.M)
        assert row is not None, secret
        assert entry in row.group(1)
        assert all(key in row.group(1) for key in keys), secret


def test_channel_ids_and_secrets_stay_out_of_the_configmap() -> None:
    env = _staging_env()
    for _entry, keys in CHANNEL_SECRETS.values():
        assert not set(keys) & set(env)


def _staging_settings_with_channels(monkeypatch: pytest.MonkeyPatch) -> Settings:
    # Fake stand-ins for the three optional Secrets (the real ones live in Secrets Manager).
    base = _staging_settings(monkeypatch)
    return base.model_copy(
        update={
            "threads_app_id": "000000000000000",
            "threads_app_secret": SecretStr("fake-threads-secret"),
            "linkedin_client_id": "fakeclientid",
            "linkedin_client_secret": SecretStr("fake-linkedin-secret"),
            "x_client_id": "fake-client-id",
            "x_client_secret": SecretStr("fake-x-secret"),
        }
    )


def test_staging_channel_callbacks_are_served_by_the_api(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _staging_settings_with_channels(monkeypatch)
    app = create_app()
    configs = {
        "THREADS_OAUTH_REDIRECT_URI": threads_accounts.threads_config(settings),
        "LINKEDIN_OAUTH_REDIRECT_URI": linkedin_accounts.linkedin_config(settings),
        "X_OAUTH_REDIRECT_URI": x_accounts.x_config(settings),
    }

    for key, (callback, route) in CHANNEL_CALLBACKS.items():
        config = configs[key]
        assert config is not None, key
        assert config.redirect_uri == _staging_env()[key]
        # Same host and stage as Meta's registered callback; API Gateway drops the stage.
        assert config.redirect_uri.startswith(STAGING_CALLBACK.split("/webhooks/")[0])
        assert urlsplit(config.redirect_uri).path == STAGE_PREFIX + callback
        assert app.url_path_for(route) == callback
    assert settings.x_access_mode == "test_only"


async def test_staging_without_channel_secrets_keeps_them_off_and_still_starts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Before infra creates the entries: no config, no sender, and the worker still starts.
    settings = _staging_settings(monkeypatch)

    assert threads_accounts.threads_config(settings) is None
    assert linkedin_accounts.linkedin_config(settings) is None
    assert x_accounts.x_config(settings) is None
    check_publishing_settings(settings)
    async with httpx.AsyncClient() as http:
        assert dict(build_step_senders(settings, http, None)) == {}


async def test_staging_with_channel_secrets_publishes_live_to_each_network(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _staging_settings_with_channels(monkeypatch)

    async with httpx.AsyncClient() as http:
        senders = build_step_senders(settings, http, None)

    assert set(senders) == {AccountChannel.THREADS, AccountChannel.LINKEDIN, AccountChannel.X}
