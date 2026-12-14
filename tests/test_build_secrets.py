# deploy/build-secrets.sh, the deploy step that builds the k8s Secrets, run by bash against stub
# aws, kubectl and jq (tests/deploy_stubs.py). No AWS or cluster access; all values are fake.

import hashlib
import itertools
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Final

import pytest

from tests import deploy_stubs

ROOT: Final = Path(__file__).resolve().parent.parent
SCRIPT: Final = ROOT / "deploy" / "build-secrets.sh"
STUBS: Final = Path(deploy_stubs.__file__).resolve()
SECRET_IDS: Final = {
    "APP_SECRET": "nrc/stg/db-app",
    "WORKER_SECRET": "nrc/stg/db-worker",
    "ADMIN_SECRET": "arn:aws:secretsmanager:us-east-1:000000000000:secret:rds!cluster-x",
    "META_SECRET": "nrc/stg/meta",
    "THREADS_SECRET": "nrc/stg/threads",
    "LINKEDIN_SECRET": "nrc/stg/linkedin",
    "X_SECRET": "nrc/stg/x",
}
THREADS_ID: Final = SECRET_IDS["THREADS_SECRET"]
# A marker standing in for secret values: it may appear only in ::add-mask:: lines.
FAKE_VALUE: Final = "stub-value-not-a-credential"
STALE: Final = "THREADS_APP_ID=old\nTHREADS_APP_SECRET=old-stub-value\n"
POD_TEMPLATES: Final = ("api.yaml", "worker.yaml")
HASH_BLOCK: Final = (
    "        {{- with .Values.channelSecretsHash }}\n"
    "        # Channel Secrets hash: a change rolls the pods (envFrom is read at start).\n"
    "        checksum/channel-secrets: {{ . | quote }}\n"
    "        {{- end }}\n"
)
DELETE_THREADS: Final = (
    "kubectl -n nrc-marketing delete secret marketing-threads --ignore-not-found"
)


def _bash() -> str:
    found = shutil.which("bash")
    # On Windows, System32's bash is WSL, which can't run these stubs: Git Bash is needed.
    if found is None or "system32" in found.lower():
        pytest.skip("needs bash (Git Bash on Windows)")
    return found


@dataclass
class Deploy:
    root: Path

    @property
    def state(self) -> Path:
        return self.root / "state"

    def put(self, secret_id: str, value: dict[str, str]) -> None:
        self._entry(secret_id, ".json").write_text(json.dumps(value), encoding="utf-8")

    def rotate_after_first_read(self, secret_id: str, value: dict[str, str]) -> None:
        # The entry's current version changes right after the next read of it (mid-run).
        self._entry(secret_id, ".rotate").write_text(json.dumps(value), encoding="utf-8")

    def deny(self, secret_id: str) -> None:
        self._entry(secret_id, ".denied").touch()

    def existing(self, name: str, data: str) -> None:
        (self.state / "secrets" / name).write_text(data, encoding="utf-8")

    def secrets(self) -> dict[str, str]:
        folder = self.state / "secrets"
        return {path.name: path.read_text(encoding="utf-8") for path in folder.iterdir()}

    def calls(self) -> list[str]:
        return (self.state / "calls.log").read_text(encoding="utf-8").splitlines()

    def channel_hash(self) -> str:
        # What the step hands to the next workflow steps ($GITHUB_ENV) after the last run.
        lines = (self.root / "github_env").read_text(encoding="utf-8").splitlines()
        assert len(lines) == 1, lines
        name, _, value = lines[0].partition("=")
        assert name == "CHANNEL_SECRETS_HASH"
        return value

    def run(self) -> subprocess.CompletedProcess[str]:
        (self.root / "github_env").unlink(missing_ok=True)
        env = os.environ | SECRET_IDS
        env |= {
            "PATH": f"{self.root / 'bin'}{os.pathsep}{os.environ['PATH']}",
            "STUB_STATE": str(self.state),
            "RUNNER_TEMP": (self.root / "runner").as_posix(),
            "GITHUB_ENV": (self.root / "github_env").as_posix(),
            "NAMESPACE": "nrc-marketing",
            "DB_HOST": "db.invalid",
            "DB_NAME": "marketing",
            # Git Bash: hand the arguments to the stubs unchanged.
            "MSYS_NO_PATHCONV": "1",
        }
        return subprocess.run(  # noqa: S603  # fixed argv: bash and the script under test
            [_bash(), SCRIPT.as_posix()],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=120,
            check=False,
        )

    def _entry(self, secret_id: str, suffix: str) -> Path:
        return self.state / "aws" / f"{deploy_stubs.entry_name(secret_id)}{suffix}"


@pytest.fixture
def deploy(tmp_path: Path) -> Deploy:
    # The database and Meta entries exist; the channel entries are up to each test.
    for folder in ("bin", "runner", "state/aws", "state/secrets"):
        (tmp_path / folder).mkdir(parents=True)
    python = Path(sys.executable).as_posix()
    for tool in ("aws", "kubectl", "jq"):
        wrapper = tmp_path / "bin" / tool
        wrapper.write_text(
            f'#!/usr/bin/env bash\nexec "{python}" -I "{STUBS.as_posix()}" {tool} "$@"\n',
            encoding="utf-8",
            newline="\n",
        )
        wrapper.chmod(0o755)
    deploy = Deploy(tmp_path)
    login = {"username": "app_user", "password": f"p@ss/{FAKE_VALUE}"}
    for key in ("APP_SECRET", "WORKER_SECRET", "ADMIN_SECRET"):
        deploy.put(SECRET_IDS[key], login)
    deploy.put(
        SECRET_IDS["META_SECRET"],
        {"app_id": "1234", "app_secret": FAKE_VALUE, "token_encryption_key": FAKE_VALUE},
    )
    return deploy


def _unmasked(output: str) -> list[str]:
    return [line for line in output.splitlines() if not line.startswith("::add-mask::")]


def test_a_missing_source_with_no_secret_leaves_the_channel_off(deploy: Deploy) -> None:
    result = deploy.run()

    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    built = deploy.secrets()
    assert sorted(built) == [
        "marketing-db-admin",
        "marketing-db-app",
        "marketing-db-worker",
        "marketing-meta",
    ]
    assert DELETE_THREADS in deploy.calls()
    assert (
        "::notice::nrc/stg/threads is not in Secrets Manager yet: no Secret marketing-threads, "
        "that channel stays off"
    ) in result.stdout.splitlines()
    # The database URL carries the password URL-encoded; no value reaches the log.
    assert (
        f"DATABASE_URL=postgresql+asyncpg://app_user:p%40ss%2F{FAKE_VALUE}@db.invalid"
        in (built["marketing-db-app"])
    )
    assert not any(FAKE_VALUE in line for line in _unmasked(result.stdout))


def test_a_missing_source_deletes_the_secret_left_from_an_earlier_deploy(deploy: Deploy) -> None:
    deploy.existing("marketing-threads", STALE)
    deploy.existing("marketing-linkedin", STALE)

    result = deploy.run()

    assert result.returncode == 0, result.stderr
    built = deploy.secrets()
    assert "marketing-threads" not in built
    assert "marketing-linkedin" not in built
    assert (
        "::notice::nrc/stg/threads is not in Secrets Manager: deleted the old Secret "
        "marketing-threads, that channel is off"
    ) in result.stdout.splitlines()


def test_a_present_source_builds_the_secret(deploy: Deploy) -> None:
    deploy.existing("marketing-threads", STALE)
    deploy.put(THREADS_ID, {"app_id": "987654321", "app_secret": FAKE_VALUE})

    result = deploy.run()

    assert result.returncode == 0, result.stderr
    assert deploy.secrets()["marketing-threads"] == (
        f"THREADS_APP_ID=987654321\nTHREADS_APP_SECRET={FAKE_VALUE}\n"
    )
    assert DELETE_THREADS not in deploy.calls()
    assert "Secret marketing-threads updated" in result.stdout.splitlines()
    assert not any(FAKE_VALUE in line for line in _unmasked(result.stdout))


def test_access_denied_stops_the_deploy(deploy: Deploy) -> None:
    deploy.existing("marketing-threads", STALE)
    deploy.deny(THREADS_ID)

    result = deploy.run()

    assert result.returncode == 1
    assert "reading secret nrc/stg/threads failed" in result.stderr
    # Stopped there: nothing deleted, and the channels after it are not touched.
    assert deploy.secrets()["marketing-threads"] == STALE
    assert not any("nrc/stg/linkedin" in call for call in deploy.calls())


def _hash_after(deploy: Deploy) -> str:
    result = deploy.run()
    assert result.returncode == 0, result.stderr
    return deploy.channel_hash()


def _pod_annotations(template: str, channel_hash: str) -> dict[str, str]:
    # What `helm template --set-string channelSecretsHash=<hash>` puts on the pod template:
    # the chart's block, checked as text (Helm is not installed here; CI renders it for real).
    text = (ROOT / "deploy" / "helm" / "nrc-marketing-api" / "templates" / template).read_text(
        encoding="utf-8"
    )
    assert HASH_BLOCK in text, template
    rendered = HASH_BLOCK.replace("{{ . | quote }}", f'"{channel_hash}"')
    return {
        key: value.strip('"')
        for key, value in re.findall(r"^ +([\w/.-]+): (.+)$", rendered, re.MULTILINE)
    }


def test_the_channel_hash_is_stable_while_the_sources_are_unchanged(deploy: Deploy) -> None:
    deploy.put(THREADS_ID, {"app_id": "987654321", "app_secret": FAKE_VALUE})

    first = _hash_after(deploy)

    assert re.fullmatch(r"[0-9a-f]{64}", first)
    assert _hash_after(deploy) == first


def test_the_channel_hash_follows_a_changed_removed_and_restored_source(deploy: Deploy) -> None:
    nothing = _hash_after(deploy)
    deploy.put(THREADS_ID, {"app_id": "987654321", "app_secret": FAKE_VALUE})
    added = _hash_after(deploy)
    deploy.put(THREADS_ID, {"app_id": "987654321", "app_secret": f"{FAKE_VALUE}-rotated"})
    rotated = _hash_after(deploy)
    deploy.existing("marketing-threads", STALE)
    (deploy.state / "aws" / f"{deploy_stubs.entry_name(THREADS_ID)}.json").unlink()
    removed = _hash_after(deploy)
    deploy.put(THREADS_ID, {"app_id": "987654321", "app_secret": FAKE_VALUE})
    restored = _hash_after(deploy)

    # Every step differs from the one before it: that is what rolls the pods.
    steps = [nothing, added, rotated, removed, restored]
    assert all(before != after for before, after in itertools.pairwise(steps))
    # A source that was never there and one that was removed leave the same pods (no channel).
    assert removed == nothing
    assert restored == added


@pytest.mark.parametrize("secret_key", ["THREADS_SECRET", "LINKEDIN_SECRET", "X_SECRET"])
def test_each_channel_source_moves_the_hash(deploy: Deploy, secret_key: str) -> None:
    before = _hash_after(deploy)

    deploy.put(
        SECRET_IDS[secret_key],
        {"app_id": "1", "app_secret": "2", "client_id": "3", "client_secret": FAKE_VALUE},
    )
    assert _hash_after(deploy) != before


def test_the_database_and_meta_secrets_do_not_move_the_channel_hash(deploy: Deploy) -> None:
    before = _hash_after(deploy)

    deploy.put(SECRET_IDS["APP_SECRET"], {"username": "app_user", "password": "rotated-stub"})

    assert _hash_after(deploy) == before


def test_the_channel_hash_holds_no_secret_value(deploy: Deploy) -> None:
    deploy.put(THREADS_ID, {"app_id": "987654321", "app_secret": FAKE_VALUE})

    result = deploy.run()

    env_file = (deploy.root / "github_env").read_text(encoding="utf-8")
    assert FAKE_VALUE not in env_file
    assert "987654321" not in env_file
    assert f"Channel Secrets state: {deploy.channel_hash()}" in result.stdout.splitlines()
    assert not any(FAKE_VALUE in line for line in _unmasked(result.stdout))


def test_a_second_deploy_at_the_same_commit_with_the_source_removed_changes_both_pods(
    deploy: Deploy,
) -> None:
    # Same image tag and settings both times: only the channel Secrets differ.
    deploy.put(THREADS_ID, {"app_id": "987654321", "app_secret": FAKE_VALUE})
    first = _hash_after(deploy)
    (deploy.state / "aws" / f"{deploy_stubs.entry_name(THREADS_ID)}.json").unlink()
    second = _hash_after(deploy)

    assert "marketing-threads" not in deploy.secrets()
    for template in POD_TEMPLATES:
        before = _pod_annotations(template, first)
        after = _pod_annotations(template, second)
        assert before.keys() == after.keys() == {"checksum/channel-secrets"}, template
        assert before != after, template


def _state_hash(*lines: str) -> str:
    return hashlib.sha256("".join(f"{line}\n" for line in lines).encode()).hexdigest()


def test_a_rotation_mid_run_cannot_split_the_version_from_the_applied_values(
    deploy: Deploy,
) -> None:
    old = {"app_id": "111", "app_secret": f"{FAKE_VALUE}-old"}
    new = {"app_id": "222", "app_secret": f"{FAKE_VALUE}-new"}
    old_version = deploy_stubs.version_id(json.dumps(old))
    new_version = deploy_stubs.version_id(json.dumps(new))
    deploy.put(THREADS_ID, old)
    deploy.rotate_after_first_read(THREADS_ID, new)

    result = deploy.run()

    assert result.returncode == 0, result.stderr
    # Both fields and the version id come from the one read, which saw the old version.
    assert deploy.secrets()["marketing-threads"] == (
        f"THREADS_APP_ID=111\nTHREADS_APP_SECRET={FAKE_VALUE}-old\n"
    )
    reads = [call for call in deploy.calls() if f"--secret-id {THREADS_ID}" in call]
    assert len(reads) == 1, reads
    off = ("marketing-linkedin absent", "marketing-x absent")
    old_hash = _state_hash(f"marketing-threads {old_version}", *off)
    assert deploy.channel_hash() == old_hash
    assert not any(FAKE_VALUE in line for line in _unmasked(result.stdout))

    # The next deploy reads the rotated version, and the hash moves with it.
    second = _hash_after(deploy)
    assert deploy.secrets()["marketing-threads"] == (
        f"THREADS_APP_ID=222\nTHREADS_APP_SECRET={FAKE_VALUE}-new\n"
    )
    assert second == _state_hash(f"marketing-threads {new_version}", *off)
    assert second != old_hash
