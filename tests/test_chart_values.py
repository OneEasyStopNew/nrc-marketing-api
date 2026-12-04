# The Helm chart's values (NRC-26) checked against the app they deploy: the staging settings are
# ones the app accepts, and the media worker's /tmp and memory fit what the worker does. Offline:
# the files are read as text (the CI chart job renders the chart itself).

import importlib.util
import re
from typing import Final

import pytest

from app.core.config import Settings
from tests.conftest import ROOT

CHART: Final = ROOT / "deploy" / "helm" / "nrc-marketing-api"
MEBIBYTE: Final = 1024 * 1024
# Staging env keys the app doesn't read on this branch yet; until they arrive pydantic-settings
# ignores them. The Meta settings and WEB_APP_URL come with NRC-13 (#33), the image validation
# settings with NRC-8 (#36) and APPROVAL_VALIDITY_DAYS with NRC-12 (#43).
# PYTHONDONTWRITEBYTECODE is for Python itself.
NOT_SETTINGS: Final = frozenset(
    {
        "PYTHONDONTWRITEBYTECODE",
        "META_OAUTH_REDIRECT_URI",
        "META_APP_MODE",
        "WEB_APP_URL",
        "IMAGE_VALIDATION_MODE",
        "BEDROCK_IMAGE_MODEL_ID",
        "APPROVAL_VALIDITY_DAYS",
    }
)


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
