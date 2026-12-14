# Refuses a deploy while a value that only exists after the Terraform apply is still a
# placeholder (NRC-26, production). Stdlib only: the deploy job runs it with the runner's python3.
#
#   python3 -m scripts.check_placeholders FILE... [--env NAME]...
#
# Exits 1 and names each placeholder (file and line, or environment variable) when any is left.
import argparse
import os
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

PREFIX: Final = "REPLACE_AFTER_TF_APPLY_"
PLACEHOLDER: Final = re.compile(rf"{PREFIX}[A-Z0-9_]+")


@dataclass(frozen=True, slots=True)
class Placeholder:
    source: str
    line: int
    name: str


def find_placeholders(text: str, source: str) -> list[Placeholder]:
    return [
        Placeholder(source, number, match.group(0))
        for number, line in enumerate(text.splitlines(), start=1)
        for match in PLACEHOLDER.finditer(line)
    ]


def _parse(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Fail while Terraform placeholders remain.")
    parser.add_argument("files", nargs="*", type=Path, help="files to scan, e.g. a values file")
    parser.add_argument(
        "--env",
        action="append",
        default=[],
        metavar="NAME",
        help="environment variable that must be set and hold no placeholder",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse(argv)
    found: list[Placeholder] = []
    problems: list[str] = []
    for path in args.files:
        found += find_placeholders(path.read_text(encoding="utf-8"), str(path))
    for name in args.env:
        value = os.environ.get(name, "")
        if not value.strip():
            problems.append(f"{name} is not set")
        found += find_placeholders(value, f"${name}")
    problems += [f"{item.source}:{item.line}: {item.name} is still a placeholder" for item in found]
    for problem in problems:
        print(f"::error::{problem}", file=sys.stderr)
    if problems:
        print(
            f"{len(problems)} value(s) still need the Terraform outputs; "
            "fill them in (docs/deploy.md, Production) before deploying",
            file=sys.stderr,
        )
        return 1
    print("No placeholders left")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
