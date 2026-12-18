# The Helm chart's values (NRC-26) checked against the app they deploy: the staging settings are
# ones the app accepts, and the media worker's /tmp and memory fit what the worker does. Offline:
# the files are read as text (the CI chart job renders the chart itself).

import base64
import importlib.util
import itertools
import re
from decimal import Decimal
from pathlib import Path
from typing import Final
from urllib.parse import urlsplit

import httpx
import pytest
from pydantic import SecretStr

from app.api.deps import get_approval_rules
from app.core.config import Settings, get_settings
from app.main import create_app
from app.models.channel_accounts import AccountChannel
from app.services import ad_runs, linkedin_accounts, threads_accounts, x_accounts
from app.services.ad_audience import build_audience_policy
from app.services.channel_accounts import CALLBACK_PATH, meta_config
from app.services.post_insights import FACEBOOK_INSIGHT_METRICS, INSTAGRAM_METRICS
from app.services.providers.meta_ads_api import SimulatedMetaAds, build_meta_ads_api
from app.services.providers.meta_publisher import HttpMetaPublisher
from app.services.providers.ocr import TEXTRACT_ENGINE_VERSION, engine_version_for
from app.services.providers.pinned_models import PINNED_MODELS
from app.services.providers.text_judge import image_judge_model_id
from app.workers.ad_spend import check_settings as check_ad_spend_settings
from app.workers.connector import check_worker_settings
from app.workers.post_insights import check_settings as check_post_insights_settings
from app.workers.publication_steps import build_step_senders
from app.workers.publications import build_publishing, check_publishing_settings
from scripts import check_placeholders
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


def _values_env(path_name: str) -> dict[str, str]:
    pairs = re.findall(r"^  ([A-Z][A-Z0-9_]*): (.+)$", _section(path_name, "env"), re.M)
    return {key: _scalar(value) for key, value in pairs}


def _scalar(value: str) -> str:
    # YAML quoting: single quotes keep JSON's double quotes (ADS_SITE_PRESETS), '' is one quote.
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] == "'":
        return value[1:-1].replace("''", "'")
    return value.strip('"')


def _staging_env() -> dict[str, str]:
    return _values_env("values-staging.yaml")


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
    # Ads run live with the Doral test site (NRC-52).
    assert settings.ads_mode == "live"
    # The prototype sites; each label must equal a site name of the study (ad_audience).
    assert {key: preset.label for key, preset in settings.ads_site_presets.items()} == {
        "miami-bird-road": "Miami (Bird Road)",
        "doral": "Doral",
        "tamarac": "Tamarac",
        "west-palm-beach": "West Palm Beach",
    }
    # Apply links may only point at NRC's study and apply pages.
    assert settings.ads_apply_hosts == ("www.nrcinc.com",)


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


def test_staging_lists_every_approved_image_model_with_marketing_studio_as_the_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The picker shows what GET /generation-models lists: without a words-in-image model the
    # web app's "With words" list is empty (staging, 7 Dec 2026).
    settings = _staging_settings(monkeypatch)

    assert settings.enabled_image_models == (
        "marketing-studio/image",
        "ideogram/v4.0",
        "higgsfield-ai/soul/v2/standard",
        "recraft/v4.1/text-to-image",
        "recraft/v4.1/utility/text-to-image",
        "xai/grok-imagine-image-2.0",
    )
    assert settings.higgsfield_model == "marketing-studio/image"
    assert set(settings.enabled_image_models) <= PINNED_MODELS.keys()
    assert any(PINNED_MODELS[model].text_in_image for model in settings.enabled_image_models)
    # Without the templates switch a draft with image text is refused, so the words-in-image
    # model would be listed and unusable.
    assert settings.generation_prompt_templates_enabled is True
    # Video clips get their style template too (sound or silent), on the same footing.
    assert settings.video_prompt_templates_enabled is True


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
    # The app mounts the callback outside /v1, where API Gateway sends it. Building it caches
    # settings read from the staging env; cleared so later tests don't run on them.
    try:
        assert create_app().url_path_for(CALLBACK_ROUTE) == CALLBACK_PATH
    finally:
        get_settings.cache_clear()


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


async def test_staging_runs_live_ads_at_the_four_prototype_sites(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # NRC-52 (#91, held until the capped stop-all rehearsal): replaces #111's simulator. The API
    # builds the real Marketing API client and the worker gets the auto-pause runtime.
    settings = _staging_settings(monkeypatch)
    assert _staging_env()["ADS_MODE"] == "live"
    assert settings.ads_mode == "live"
    # The prototype sites; each label must equal a site name of the study (ad_audience).
    assert {key: preset.label for key, preset in settings.ads_site_presets.items()} == {
        "miami-bird-road": "Miami (Bird Road)",
        "doral": "Doral",
        "tamarac": "Tamarac",
        "west-palm-beach": "West Palm Beach",
    }

    check_worker_settings(settings)
    async with httpx.AsyncClient() as http:
        api = build_meta_ads_api(settings, http)
        worker_ads = ad_runs.worker_runtime(settings, http)
    build_audience_policy(settings)

    assert api is not None
    assert not isinstance(api, SimulatedMetaAds)
    assert not api.simulated
    assert worker_ads is not None


def _api_value(pattern: str) -> str:
    match = re.search(pattern, _section("values-staging.yaml", "api"), re.MULTILINE)
    assert match is not None, pattern
    return match.group(1)


def test_staging_api_stays_on_one_replica() -> None:
    # #111 put the API on one replica with no HPA or PDB for the simulator; it stays so with live
    # ads (#91) until the stop-all rehearsal is signed off.
    assert _api_value(r"^  replicas: (\d+)$") == "1"
    assert _api_value(r"^  hpa:\n    enabled: (\w+)$") == "false"
    assert _api_value(r"^  pdb:\n    enabled: (\w+)$") == "false"


def test_the_chart_refuses_simulated_ads_on_more_than_one_api_replica() -> None:
    # The CI chart job renders it with ADS_MODE=simulator set (staging is live): --set
    # api.replicas=2 or api.hpa.enabled=true must fail with these messages. Here: the API
    # template runs the guard, and the guard checks both.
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
        simulator = r"--set env\.ADS_MODE=simulator"
        pattern = rf'refuses "{re.escape(message)}" .*\\\n\s+{simulator} {re.escape(flag)}'
        assert re.search(pattern, ci)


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


def test_the_manual_recruitment_import_is_off_by_default_and_in_staging() -> None:
    # NRC-54: NRC Connect's recruitment module is the system of record; staging says so outright.
    assert Settings.model_fields["recruitment_import_enabled"].default is False
    assert _staging_env()["RECRUITMENT_IMPORT_ENABLED"] == "false"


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


def _pod_annotations(template: str) -> str:
    # The annotations block of the Deployment's pod template, as text.
    text = (CHART / "templates" / template).read_text(encoding="utf-8")
    match = re.search(
        r"^  template:\n.*?^      annotations:\n((?: {8}[^\n]*\n)+)", text, re.M | re.S
    )
    assert match is not None, template
    return match.group(1)


def test_channel_secrets_hash_is_on_the_api_and_connector_worker_pod_templates() -> None:
    # Pods read envFrom Secrets at start: the deploy's hash rolls both when a channel Secret
    # changes or goes, even at the same commit (checksum/env covers only .Values.env).
    block = (
        "        {{- with .Values.channelSecretsHash }}\n"
        "        # Channel Secrets hash: a change rolls the pods (envFrom is read at start).\n"
        "        checksum/channel-secrets: {{ . | quote }}\n"
        "        {{- end }}\n"
    )
    for template in ("api.yaml", "worker.yaml"):
        annotations = _pod_annotations(template)
        # Right after checksum/env, as the last annotation of the pod template.
        assert annotations.endswith(
            "        checksum/env: {{ toYaml .Values.env | sha256sum }}\n" + block
        ), template
    # Only the two that read the channel Secrets (and nothing else) carry it.
    carriers = [
        path.name
        for path in sorted((CHART / "templates").glob("*.yaml"))
        if "checksum/channel-secrets" in path.read_text(encoding="utf-8")
    ]
    assert carriers == ["api.yaml", "worker.yaml"]
    assert re.search(
        r"^channelSecretsHash: \"\"$", (CHART / "values.yaml").read_text("utf-8"), re.M
    )


def test_only_staging_passes_the_channel_secrets_hash() -> None:
    workflow = DEPLOY_WORKFLOW.read_text(encoding="utf-8")
    flag = '--set-string channelSecretsHash="${CHANNEL_SECRETS_HASH:?not set by the Secrets step}"'
    # The plan and the upgrade render the same values.
    assert workflow.count(flag) == 2
    for phase in ("plan", "deploy"):
        step = re.search(rf"helm-deploy\.sh {phase} .*?{re.escape(flag)}", workflow, re.S)
        assert step is not None, phase
        assert "\n      - " not in step.group(0), phase
    # Production starts with no channel Secrets: its pods and values stay as they were.
    assert "channelSecretsHash" not in PRODUCTION_WORKFLOW.read_text(encoding="utf-8")
    assert "channelSecretsHash" not in (CHART / "values-production.yaml").read_text("utf-8")
    assert "channelSecretsHash" not in (CHART / "values-staging.yaml").read_text("utf-8")


def test_staging_checks_that_both_consumers_rolled_out_after_the_upgrade() -> None:
    workflow = DEPLOY_WORKFLOW.read_text(encoding="utf-8")
    upgrade = workflow.index("- name: Upgrade the release")
    verify = workflow.index("- name: Both consumers rolled out onto the channel Secrets")
    show = workflow.index("- name: Show what is running")
    assert upgrade < verify < show
    step = workflow[verify:show]
    assert "for deploy in marketing-api connector-worker; do" in step
    assert 'rollout status "deployment/$deploy" --timeout=5m' in step
    assert "annotations.checksum/channel-secrets" in step
    assert '[ "$got" != "$CHANNEL_SECRETS_HASH" ]' in step
    # Both names are the staging Deployments' (values-staging api.name / worker.name).
    values = (CHART / "values-staging.yaml").read_text(encoding="utf-8")
    assert "  name: marketing-api\n" in values
    assert "  name: connector-worker\n" in values
    # Helm's own rollback on a failed upgrade stays.
    assert "--rollback-on-failure" in (ROOT / "deploy" / "helm-deploy.sh").read_text("utf-8")


def test_build_secrets_hands_the_hash_to_the_next_steps_through_the_environment() -> None:
    script = BUILD_SECRETS.read_text(encoding="utf-8")
    assert 'echo "CHANNEL_SECRETS_HASH=$channel_hash" >> "$GITHUB_ENV"' in script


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


USAGE_TEMPLATE: Final = CHART / "templates" / "usage-reconcile-cronjob.yaml"


def _usage_value(key: str) -> str:
    match = re.search(rf"^  {key}: (.+)$", _section("values.yaml", "usageReconcile"), re.M)
    assert match is not None, f"values.yaml usageReconcile has no {key}"
    return match.group(1).strip().strip('"')


def test_usage_reconcile_runs_its_module_hourly_without_overlap() -> None:
    template = USAGE_TEMPLATE.read_text(encoding="utf-8")
    match = re.search(r'command: \["python", "-m", "([a-z_.]+)"\]', template)

    assert match is not None
    assert match.group(1) == "app.workers.usage_reconcile"
    assert importlib.util.find_spec(match.group(1)) is not None
    assert "concurrencyPolicy: Forbid" in template
    assert "restartPolicy: Never" in template
    assert _usage_value("backoffLimit") == "0"
    minute, hour, *rest = _usage_value("schedule").split()
    assert (minute.isdigit(), hour, rest) == (True, "*", ["*", "*", "*"])


def test_usage_reconcile_is_off_by_default_and_outlives_its_fetch() -> None:
    assert _usage_value("enabled") == "false"
    timeout = float(Settings.model_fields["usage_reconcile_timeout_seconds"].default)
    # The job deadline leaves the report fetch its whole timeout plus the database steps.
    assert int(_usage_value("activeDeadlineSeconds")) > timeout * 2


# The post insights CronJob (NRC-45): a copy of the ad spend sync's, for its own worker module.
POST_INSIGHTS_TEMPLATE: Final = CHART / "templates" / "post-insights-cronjob.yaml"
# Ad spend names -> post insights names, to compare the two templates line by line.
AD_SPEND_TO_POST_INSIGHTS: Final = (
    ("nrc.adSpendSyncName", "nrc.postInsightsName"),
    ("app.workers.ad_spend", "app.workers.post_insights"),
    ("adSpendSync", "postInsights"),
    ("secrets.adSpend", "secrets.postInsights"),
    ("ad-spend-sync", "post-insights"),
    ("$sync", "$job"),
)
# A post read at worst: the first insights call, one call per metric after a refusal (#100),
# and the Facebook post fields.
POST_INSIGHTS_EXTRA_CALLS: Final = 2


def _post_insights_value(path_name: str, key: str) -> str:
    match = re.search(rf"^  {key}: (.+)$", _section(path_name, "postInsights"), re.MULTILINE)
    assert match is not None, f"{path_name} postInsights has no {key}"
    return match.group(1).strip().strip('"')


def _template_body(text: str) -> list[str]:
    # The template without comments and its fail message (the one line that names the Secrets).
    return [
        line
        for line in text.splitlines()
        if not line.lstrip().startswith("#") and "fail " not in line
    ]


def test_post_insights_runs_the_post_insights_module() -> None:
    template = POST_INSIGHTS_TEMPLATE.read_text(encoding="utf-8")
    match = re.search(r'command: \["python", "-m", "([a-z_.]+)"\]', template)

    assert match is not None
    assert match.group(1) == "app.workers.post_insights"
    assert importlib.util.find_spec(match.group(1)) is not None


def test_post_insights_template_is_the_ad_spend_template_with_its_own_names() -> None:
    # Same worker account, Secrets wiring, security contexts, Forbid, limits, labels and toggles.
    ad_spend = AD_SPEND_TEMPLATE.read_text(encoding="utf-8")
    for old, new in AD_SPEND_TO_POST_INSIGHTS:
        ad_spend = ad_spend.replace(old, new)
    post_insights = POST_INSIGHTS_TEMPLATE.read_text(encoding="utf-8")

    assert _template_body(post_insights) == _template_body(ad_spend)
    assert "concurrencyPolicy: Forbid" in post_insights
    assert "restartPolicy: Never" in post_insights
    assert "secrets.postInsights is required" in post_insights


def test_post_insights_values_mirror_the_ad_spend_sync() -> None:
    for key in ("backoffLimit", "activeDeadlineSeconds", "startingDeadlineSeconds", "timeZone"):
        assert _post_insights_value("values.yaml", key) == _ad_spend_value("values.yaml", key)
    ad_spend, post_insights = (
        _section("values.yaml", section) for section in ("adSpendSync", "postInsights")
    )
    for pattern in (r"requests: \{cpu: 100m, memory: (\d+)Mi\}", r"limits: \{memory: (\d+)Mi\}"):
        assert _mebibytes(post_insights, pattern) == _mebibytes(ad_spend, pattern)


def test_post_insights_is_off_by_default_and_on_in_staging() -> None:
    assert _post_insights_value("values.yaml", "enabled") == "false"
    assert _post_insights_value("values-staging.yaml", "enabled") == "true"
    assert _staging_env()["POST_INSIGHTS_ENABLED"] == "true"
    assert _staging_secrets("postInsights") == ["marketing-db-worker", "marketing-meta"]


def test_staging_does_not_ask_for_the_insights_permissions_yet() -> None:
    # Off until the Meta app has read_insights and instagram_manage_insights.
    assert _staging_env()["META_INSIGHTS_SCOPES_ENABLED"] == "false"


def test_post_insights_runs_more_often_than_a_post_falls_due() -> None:
    minute, *rest = _post_insights_value("values.yaml", "schedule").split()
    assert rest == ["*", "*", "*", "*"]
    minutes = sorted(int(value) for value in minute.split(","))
    gaps = [b - a for a, b in itertools.pairwise(minutes)]
    gaps.append(minutes[0] + MINUTES_PER_HOUR - minutes[-1])
    interval = int(Settings.model_fields["post_insights_interval_seconds"].default)

    assert max(gaps) * 60 < interval


def test_post_insights_grace_period_covers_one_post(monkeypatch: pytest.MonkeyPatch) -> None:
    # On SIGTERM the run finishes the post it is reading; the pod must live that long.
    grace = int(_post_insights_value("values.yaml", "terminationGracePeriodSeconds"))
    settings = _staging_settings(monkeypatch)
    calls = max(len(INSTAGRAM_METRICS), len(FACEBOOK_INSIGHT_METRICS)) + POST_INSIGHTS_EXTRA_CALLS

    assert grace >= calls * settings.http_timeout_seconds + AD_SPEND_CLEANUP_SECONDS


def test_staging_post_insights_settings_start_the_job(monkeypatch: pytest.MonkeyPatch) -> None:
    # With the Meta Secret's keys the job starts instead of refusing (check_settings).
    settings = _staging_settings(monkeypatch)

    assert settings.post_insights_enabled is True
    assert settings.meta_insights_scopes_enabled is False
    check_post_insights_settings(settings)


# Production (NRC-26): values-production.yaml and its deploy workflow. Names from Prabhu (10 Dec);
# what only exists after the Terraform apply (12 Dec) is a placeholder the deploy refuses.
PRODUCTION: Final = "values-production.yaml"
PRODUCTION_WORKFLOW: Final = ROOT / ".github" / "workflows" / "deploy-production.yml"
ACCOUNT: Final = "694702802041"
REGISTRY: Final = f"{ACCOUNT}.dkr.ecr.us-east-1.amazonaws.com"
# The Secrets Manager name the worker reads the Higgsfield key from (a name, not a value).
HIGGSFIELD_KEY_NAME: Final = "nrc/prod/higgsfield"
PRODUCTION_CIDRS: Final = ("10.41.64.0/19", "10.41.96.0/19", "10.41.128.0/19")
PRODUCTION_DB_CIDRS: Final = ("10.41.224.0/22", "10.41.228.0/22", "10.41.232.0/22")
SERVICE_ACCOUNTS: Final = ("marketing-api", "connector-worker", "media-worker", "policy-worker")
PRODUCTION_VALUES_NAMES: Final = (
    ACCOUNT,
    "us-east-1",
    f"{REGISTRY}/nrc-prod/marketing-api",
    f"{REGISTRY}/nrc-prod/media-worker",
    "nrc-prod-media-694702802041",
    "nrc-prod-policy-694702802041",
    "nrc-prod-evidence-694702802041",
    HIGGSFIELD_KEY_NAME,
    "targetgroup/nrc-prod-api/",
    "targetgroup/nrc-prod-webhooks/",
    *(f"nrc-prod-pod-{name}" for name in SERVICE_ACCOUNTS),
    *PRODUCTION_CIDRS,
    *PRODUCTION_DB_CIDRS,
)
PRODUCTION_WORKFLOW_NAMES: Final = (
    "CLUSTER: nrc-prod\n",
    "NAMESPACE: nrc-marketing\n",
    "AWS_REGION: us-east-1\n",
    f"AWS_ROLE_ARN: arn:aws:iam::{ACCOUNT}:role/nrc-prod-gha-api-deploy\n",
    f"REPOSITORY: {REGISTRY}/nrc-prod/marketing-api\n",
    f"WORKER_REPOSITORY: {REGISTRY}/nrc-prod/media-worker\n",
    "APP_SECRET: nrc/prod/db-app\n",
    "WORKER_SECRET: nrc/prod/db-worker\n",
    "META_SECRET: nrc/prod/meta\n",
    "environment: production\n",
)
# The placeholders left until the apply, and who reads each (docs/deploy.md, "Production").
PRODUCTION_VALUES_PLACEHOLDERS: Final = frozenset(
    {
        "COGNITO_USER_POOL_ID",
        "COGNITO_WEB_CLIENT_ID",
        "CLOUDFRONT_DOMAIN",
        "API_GATEWAY_ID",
        "API_TARGET_GROUP_ID",
        "WEBHOOKS_TARGET_GROUP_ID",
    }
)
PRODUCTION_WORKFLOW_PLACEHOLDERS: Final = frozenset({"RDS_PROXY_ID", "RDS_ADMIN_SECRET_NAME"})
# Well-formed stand-ins, so the settings can be checked before the real ids exist.
STAND_INS: Final = {
    "COGNITO_USER_POOL_ID": "us-east-1_AbCdEf123",
    "COGNITO_WEB_CLIENT_ID": "1a2b3c4d5e6f7g8h9i0j1k2l3m",
    "CLOUDFRONT_DOMAIN": "d0000000000000.cloudfront.net",
    "API_GATEWAY_ID": "a1b2c3d4e5",
    "API_TARGET_GROUP_ID": "0123456789abcdef",
    "WEBHOOKS_TARGET_GROUP_ID": "fedcba9876543210",
}
PRODUCTION_CALLBACK_PREFIX: Final = "/prod"


def _placeholder_names(text: str) -> set[str]:
    found = check_placeholders.find_placeholders(text, "text")
    return {item.name.removeprefix(check_placeholders.PREFIX) for item in found}


def _production_text() -> str:
    return (CHART / PRODUCTION).read_text(encoding="utf-8")


def _workflow_text() -> str:
    return PRODUCTION_WORKFLOW.read_text(encoding="utf-8")


def _filled(value: str) -> str:
    # A KeyError here means a new placeholder needs a stand-in above.
    return check_placeholders.PLACEHOLDER.sub(
        lambda match: STAND_INS[match.group(0).removeprefix(check_placeholders.PREFIX)], value
    )


def _production_settings(monkeypatch: pytest.MonkeyPatch) -> Settings:
    # As _staging_settings: the ConfigMap with the placeholders filled, plus fake Secret values.
    monkeypatch.delenv("MALWARE_SCAN_MODE", raising=False)
    monkeypatch.delenv("PUBLISHING_MODE", raising=False)
    for key, value in _values_env(PRODUCTION).items():
        monkeypatch.setenv(key, _filled(value))
    fake_key = "k1:" + base64.urlsafe_b64encode(bytes(32)).decode()
    return Settings(
        _env_file=None,
        meta_app_id="000000000000000",
        meta_app_secret=SecretStr("fake-app-secret"),
        token_encryption_key=SecretStr(fake_key),
    )


def _replicas(key: str) -> int:
    match = re.search(r"^  replicas: (\d+)$", _section(PRODUCTION, key), re.MULTILINE)
    assert match is not None, f"{PRODUCTION} {key} has no replicas"
    return int(match.group(1))


@pytest.mark.parametrize("name", PRODUCTION_VALUES_NAMES)
def test_production_values_use_the_production_names(name: str) -> None:
    assert name in _production_text()


@pytest.mark.parametrize("line", PRODUCTION_WORKFLOW_NAMES)
def test_production_deploy_uses_the_production_names(line: str) -> None:
    assert line in _workflow_text()


def test_production_values_set_the_production_names_on_the_right_keys() -> None:
    env = _values_env(PRODUCTION)
    text = _production_text()

    assert env["APP_ENV"] == "production"
    assert env["AWS_REGION"] == env["COGNITO_REGION"] == "us-east-1"
    assert env["AWS_S3_BUCKET"] == "nrc-prod-media-694702802041"
    assert env["POLICY_SOURCE_BUCKET"] == "nrc-prod-policy-694702802041"
    assert env["HIGGSFIELD_SECRET_ID"] == HIGGSFIELD_KEY_NAME
    assert f"  repository: {REGISTRY}/nrc-prod/marketing-api\n" in _section(PRODUCTION, "image")
    assert f"    repository: {REGISTRY}/nrc-prod/media-worker\n" in text
    assert f'forwardedAllowIps: "{",".join(PRODUCTION_CIDRS)}"' in text
    assert f"apiIngressCIDRs: {list(PRODUCTION_CIDRS)}".replace("'", '"') in text
    assert f"cidrs: {list(PRODUCTION_DB_CIDRS)}".replace("'", '"') in text
    for name in SERVICE_ACCOUNTS:
        assert f"    name: {name}\n" in text


def test_production_values_never_name_the_other_environment() -> None:
    # Copied lines must not keep a pre-production name (nrc-stg, nrc/stg/, its hosts). The
    # chart's own "postgres" key contains "stg" inside a word, hence the letter boundaries.
    for text in (_production_text(), _workflow_text()):
        assert re.search(r"(?<![a-z])stg(?![a-z])|staging", text.lower()) is None


def test_production_values_leave_out_test_presets_and_test_hosts() -> None:
    text = _production_text().lower()

    assert "doral" not in text
    assert "ads_site_presets" not in text
    assert "approval_validity_days:" not in text


def test_every_production_env_key_is_a_setting() -> None:
    fields = {name.upper() for name in Settings.model_fields}

    assert sorted(set(_values_env(PRODUCTION)) - fields - NOT_SETTINGS) == []


def test_production_runs_no_simulator(monkeypatch: pytest.MonkeyPatch) -> None:
    # Production refuses the simulators it knows about; GENERATION_MODE's simulator is only
    # refused by the worker, so every mode is checked here.
    assert "simulator" not in _values_env(PRODUCTION).values()
    settings = _production_settings(monkeypatch)

    modes = {
        "generation": settings.generation_mode,
        "validation": settings.validation_model_mode,
        "image validation": settings.image_validation_mode,
        "malware scan": settings.malware_scan_mode,
        "publishing": settings.publishing_mode,
        "ads": settings.ads_mode,
        "embeddings": settings.embedding_mode,
    }
    assert "simulator" not in modes.values()
    assert settings.app_env == "production"
    assert settings.demo_stubs is False
    assert settings.dev_jwks_file is None


def test_production_publishes_live_to_meta_only_with_ads_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _production_settings(monkeypatch)

    assert settings.publishing_mode == "live"
    assert settings.ads_mode == "off"
    assert settings.ad_spend_sync_enabled is False
    assert settings.meta_app_mode == "development"
    # LinkedIn and TikTok stay in test mode with no credentials; Threads has none either.
    assert settings.linkedin_app_mode == "development"
    assert settings.linkedin_client_id is None
    assert settings.tiktok_app_audit == "unaudited"
    assert settings.tiktok_client_key is None
    assert settings.threads_app_id is None
    check_publishing_settings(settings)


def test_production_holds_validation_off_and_generates_live(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _production_settings(monkeypatch)

    assert settings.generation_mode == "live"
    # Off, never the simulator, until the per-call spend reservation passes a near-limit staging
    # run (Vishnu, 11 Dec).
    assert settings.validation_model_mode == "off"
    assert settings.image_validation_mode == "off"
    assert image_judge_model_id(settings) is None
    # The go-live stack (10 Dec) stays set, so going live changes only the two modes: text on
    # Mistral with Sonnet 4.6 behind it, images on Sonnet 4.6.
    assert settings.bedrock_validation_model_id == STAGING_MODEL
    assert settings.bedrock_validation_fallback_model_id == "us.anthropic.claude-sonnet-4-6"
    assert settings.bedrock_image_model_id == "us.anthropic.claude-sonnet-4-6"
    assert "haiku" not in str(settings.model_dump()).lower()
    assert set(settings.enabled_image_models) <= PINNED_MODELS.keys()
    assert settings.generation_prompt_templates_enabled is True
    # Held off with the rest of the production video change until the staging results are in
    # (Vishnu's review of api#154, 16 Dec). Owner: Firoz. Whoever turns production video on sets
    # VIDEO_PROMPT_TEMPLATES_ENABLED to "true" in values-production.yaml and flips this to True.
    assert settings.video_prompt_templates_enabled is False


@pytest.mark.parametrize("environment", ["staging", "production"])
def test_validation_spend_caps_are_prabhus_go_live_figures(
    monkeypatch: pytest.MonkeyPatch, environment: str
) -> None:
    # Prabhu's cost check, 10 Dec: the same caps on staging, which validates live too.
    if environment == "staging":
        settings = _staging_settings(monkeypatch)
    else:
        settings = _production_settings(monkeypatch)

    assert settings.validation_max_cost_usd_per_check == Decimal("0.05")
    assert settings.validation_daily_budget_usd_per_tenant == Decimal(15)
    assert settings.video_validation_max_cost_usd_per_minute == Decimal("0.50")


def test_production_meta_callback_is_on_the_prod_stage(monkeypatch: pytest.MonkeyPatch) -> None:
    config = meta_config(_production_settings(monkeypatch))

    assert config is not None
    assert urlsplit(config.redirect_uri).hostname == (
        f"{STAND_INS['API_GATEWAY_ID']}.execute-api.us-east-1.amazonaws.com"
    )
    assert urlsplit(config.redirect_uri).path == PRODUCTION_CALLBACK_PREFIX + CALLBACK_PATH


def test_production_replicas() -> None:
    # API 2 for availability; one of each worker (GuardDuty scans prod uploads from 12 Dec).
    assert _replicas("api") == 2
    assert _replicas("worker") == 1
    assert _replicas("mediaWorker") == 1
    assert _replicas("policyWorker") == 1
    assert _ad_spend_value(PRODUCTION, "enabled") == "false"


def test_the_guard_finds_every_production_placeholder() -> None:
    assert _placeholder_names(_production_text()) == PRODUCTION_VALUES_PLACEHOLDERS
    assert _placeholder_names(_workflow_text()) == PRODUCTION_WORKFLOW_PLACEHOLDERS


def test_the_guard_refuses_production_values_until_they_are_filled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DB_HOST", "nrc-prod.proxy-REPLACE_AFTER_TF_APPLY_RDS_PROXY_ID.example")
    values = CHART / PRODUCTION

    assert check_placeholders.main([str(values), "--env", "DB_HOST"]) == 1
    errors = capsys.readouterr().err
    assert "REPLACE_AFTER_TF_APPLY_COGNITO_USER_POOL_ID" in errors
    assert "$DB_HOST:1: REPLACE_AFTER_TF_APPLY_RDS_PROXY_ID" in errors

    filled = tmp_path / PRODUCTION
    filled.write_text(_filled(_production_text()), encoding="utf-8")
    monkeypatch.setenv("DB_HOST", "nrc-prod.proxy-abc123.us-east-1.rds.amazonaws.com")
    assert check_placeholders.main([str(filled), "--env", "DB_HOST"]) == 0


def test_the_guard_refuses_an_unset_infra_name(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("ADMIN_SECRET", raising=False)

    assert check_placeholders.main(["--env", "ADMIN_SECRET"]) == 1
    assert "ADMIN_SECRET is not set" in capsys.readouterr().err


def test_the_guard_passes_the_filled_staging_values() -> None:
    assert check_placeholders.main([str(CHART / "values-staging.yaml")]) == 0


def test_production_deploy_is_manual_and_guarded() -> None:
    # Only workflow_dispatch: never on push, pull request or a schedule. The guard runs before CI
    # and again in the deploy job, against the values file and the infra names.
    workflow = _workflow_text()
    trigger = re.search(r"^on:\n((?:  .*\n|\n)*?)(?=^\S)", workflow, re.MULTILINE)
    guard = 'python3 -m scripts.check_placeholders "$VALUES" --env DB_HOST --env ADMIN_SECRET'

    assert trigger is not None
    assert trigger.group(1).strip() == "workflow_dispatch:"
    assert workflow.count(guard) == 2
    assert "needs: [placeholders]\n" in workflow
    assert "needs: [placeholders, checks]\n" in workflow
    assert "VALUES: deploy/helm/nrc-marketing-api/values-production.yaml\n" in workflow
    assert "CUTOVER: refuse\n" in workflow
