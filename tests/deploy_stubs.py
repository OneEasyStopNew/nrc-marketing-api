# Stand-ins for aws, kubectl and jq used by tests/test_build_secrets.py: only the calls
# deploy/build-secrets.sh makes. State lives in files under $STUB_STATE; every call is logged.

import hashlib
import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import quote


def state() -> Path:
    return Path(os.environ["STUB_STATE"])


def entry_name(secret_id: str) -> str:
    # One file per Secrets Manager entry under aws/: <name>.json holds it, <name>.denied
    # refuses access, neither means it was never created.
    return re.sub(r"[^A-Za-z0-9]", "_", secret_id)


def secret_entry(secret_id: str) -> Path:
    return state() / "aws" / entry_name(secret_id)


def k8s_secret(name: str) -> Path:
    return state() / "secrets" / name


def _out(text: str) -> None:
    sys.stdout.write(text + "\n")


def version_id(text: str) -> str:
    # A version id follows the content, as a new Secrets Manager version does.
    return "v-" + hashlib.sha256(text.encode()).hexdigest()[:12]


def aws(args: list[str]) -> int:
    match args:
        case ["secretsmanager", "get-secret-value", "--secret-id", secret_id, *rest]:
            entry = secret_entry(secret_id)
            if entry.with_suffix(".denied").exists():
                sys.stderr.write("An error occurred (AccessDeniedException): not authorized\n")
                return 254
            stored = entry.with_suffix(".json")
            if not stored.exists():
                sys.stderr.write("An error occurred (ResourceNotFoundException): not found\n")
                return 254
            text = stored.read_text(encoding="utf-8")
            # <name>.rotate holds the next version: it becomes current right after this read,
            # so a later read in the same run sees another version (a rotation mid-run).
            rotate = entry.with_suffix(".rotate")
            if rotate.exists():
                stored.write_text(rotate.read_text(encoding="utf-8"), encoding="utf-8")
                rotate.unlink()
            if rest[:1] == ["--query"]:
                versions = {"VersionId": version_id(text)}
                _out(text if rest[1] == "SecretString" else versions.get(rest[1], ""))
            else:
                _out(json.dumps({"VersionId": version_id(text), "SecretString": text}))
            return 0
        case _:
            sys.stderr.write(f"aws stub: unexpected call {args}\n")
            return 2


def kubectl(args: list[str]) -> int:
    if args[:1] == ["-n"]:
        args = args[2:]
    match args:
        case ["create", "secret", "generic", name, env_file, "--dry-run=client", "-o", "yaml"]:
            # A stand-in manifest that the apply call below reads back.
            data = Path(env_file.removeprefix("--from-env-file=")).read_text(encoding="utf-8")
            _out(json.dumps({"name": name, "data": data}))
        case ["apply", "-f", "-"]:
            manifest = json.loads(sys.stdin.read())
            k8s_secret(manifest["name"]).write_text(manifest["data"], encoding="utf-8")
        case ["delete", "secret", name, "--ignore-not-found"]:
            if k8s_secret(name).exists():
                k8s_secret(name).unlink()
                _out(f'secret "{name}" deleted')
        case _:
            sys.stderr.write(f"kubectl stub: unexpected call {args}\n")
            return 2
    return 0


def jq(args: list[str]) -> int:
    match args:
        case ["-rn", "--arg", "v", value, "$v | @uri"]:
            _out(quote(value, safe="-_.~"))
        case ["-er", ".VersionId"]:
            _out(json.loads(sys.stdin.read())["VersionId"])
        case ["-er", "--arg", "k", key, query]:
            data = json.loads(sys.stdin.read())
            if query.startswith(".SecretString | fromjson"):
                data = json.loads(data["SecretString"])
            value = data.get(key)
            if not (isinstance(value, str) and value and not re.search(r"[\r\n]", value)):
                return 1
            _out(value)
        case _:
            sys.stderr.write(f"jq stub: unexpected call {args}\n")
            return 2
    return 0


def main() -> int:
    # LF line endings on every platform: bash keeps a trailing CR from $(...).
    sys.stdout.reconfigure(newline="\n")  # type: ignore[union-attr]  # a TextIOWrapper here
    tool, args = sys.argv[1], sys.argv[2:]
    with (state() / "calls.log").open("a", encoding="utf-8") as log:
        log.write(" ".join([tool, *args]) + "\n")
    return {"aws": aws, "kubectl": kubectl, "jq": jq}[tool](args)


if __name__ == "__main__":
    raise SystemExit(main())
