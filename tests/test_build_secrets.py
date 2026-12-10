# deploy/build-secrets.sh, the deploy step that builds the k8s Secrets, run by bash against stub
# aws, kubectl and jq (tests/deploy_stubs.py). No AWS or cluster access; all values are fake.

import json
import os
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

    def deny(self, secret_id: str) -> None:
        self._entry(secret_id, ".denied").touch()

    def existing(self, name: str, data: str) -> None:
        (self.state / "secrets" / name).write_text(data, encoding="utf-8")

    def secrets(self) -> dict[str, str]:
        folder = self.state / "secrets"
        return {path.name: path.read_text(encoding="utf-8") for path in folder.iterdir()}

    def calls(self) -> list[str]:
        return (self.state / "calls.log").read_text(encoding="utf-8").splitlines()

    def run(self) -> subprocess.CompletedProcess[str]:
        env = os.environ | SECRET_IDS
        env |= {
            "PATH": f"{self.root / 'bin'}{os.pathsep}{os.environ['PATH']}",
            "STUB_STATE": str(self.state),
            "RUNNER_TEMP": (self.root / "runner").as_posix(),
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
