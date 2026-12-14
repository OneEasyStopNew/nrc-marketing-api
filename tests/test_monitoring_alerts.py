# deploy/monitoring/alerts.yaml (NRC-26) checked against the app: every log-line alert matches a
# line the app logs today, under the logger name its process really uses, and links a runbook.
# Offline: the file is read as text and the app's log calls are found with ast.

import ast
import re
from collections.abc import Mapping
from dataclasses import dataclass
from functools import cache
from typing import Final

import pytest

from tests.conftest import ROOT

ALERTS: Final = ROOT / "deploy" / "monitoring" / "alerts.yaml"
APP: Final = ROOT / "app"
SEVERITIES: Final = frozenset({"info", "warning", "critical"})
STATUSES: Final = frozenset({"aws-metric", "log-line", "sql", "not-emitted"})
LOG_METHODS: Final = frozenset({"debug", "info", "warning", "error", "exception", "critical"})
PLACEHOLDER: Final = re.compile(r"%[sdr]")
MESSAGE: Final = re.compile(r'\$\.message = "([^"]+)"')
LOGGER: Final = re.compile(r'\$\.logger = "([^"]+)"')
# A code the filter waits for (code=PAUSE_UNCONFIRMED): the app must have that literal.
CODE: Final = re.compile(r"=([A-Z][A-Z0-9_]{2,})")
# publication metric=<name>: logged by the worker's _metric(name, ...), one line per metric.
METRIC_PREFIX: Final = "publication metric="
MAIN_GUARD: Final = 'if __name__ == "__main__":'
# Paging alerts: an ad that may still be spending.
CRITICAL: Final = frozenset({"AdPauseRefused", "AdPauseUnconfirmed", "AdSpendSyncRefusedToStart"})


@dataclass(frozen=True, slots=True)
class Alert:
    name: str
    fields: Mapping[str, str]
    log: str | None


@dataclass(frozen=True, slots=True)
class AppLogs:
    formats: Mapping[str, tuple[str, ...]]
    entry_modules: frozenset[str]
    constants: frozenset[str]
    metrics: frozenset[str]


def _alerts() -> list[Alert]:
    text = ALERTS.read_text(encoding="utf-8")
    alerts = []
    for block in re.split(r"^  - (?=name: )", text, flags=re.MULTILINE)[1:]:
        fields = dict(re.findall(r"^(?:    )?(\w+): (.+)$", block, re.MULTILINE))
        log = re.search(r"^      log: '(.+)'$", block, re.MULTILINE)
        alerts.append(Alert(fields["name"], fields, None if log is None else log.group(1)))
    return alerts


def _format_of(call: ast.Call) -> str | None:
    # logger.<level>("format", ...) or logger.log(level, "format", ...).
    func = call.func
    if not (isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name)):
        return None
    if func.value.id != "logger":
        return None
    position = 0 if func.attr in LOG_METHODS else 1 if func.attr == "log" else None
    if position is None or len(call.args) <= position:
        return None
    arg = call.args[position]
    return arg.value if isinstance(arg, ast.Constant) and isinstance(arg.value, str) else None


@cache
def _app_logs() -> AppLogs:
    formats: dict[str, tuple[str, ...]] = {}
    entry_modules: set[str] = set()
    constants: set[str] = set()
    metrics: set[str] = set()
    for path in APP.rglob("*.py"):
        module = ".".join(path.relative_to(ROOT).with_suffix("").parts)
        source = path.read_text(encoding="utf-8")
        if MAIN_GUARD in source:
            entry_modules.add(module)
        found = []
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                constants.add(node.value)
            if not isinstance(node, ast.Call):
                continue
            if (fmt := _format_of(node)) is not None:
                found.append(fmt)
            if isinstance(node.func, ast.Name) and node.func.id == "_metric" and node.args:
                first = node.args[0]
                if isinstance(first, ast.Constant) and isinstance(first.value, str):
                    metrics.add(first.value)
        formats[module] = tuple(found)
    return AppLogs(formats, frozenset(entry_modules), frozenset(constants), frozenset(metrics))


def _globs_overlap(left: str, right: str) -> bool:
    # True when some string matches both patterns ("*" = any text, on either side).
    @cache
    def overlap(i: int, j: int) -> bool:
        if i == len(left) and j == len(right):
            return True
        if i < len(left) and left[i] == "*":
            return overlap(i + 1, j) or (j < len(right) and overlap(i, j + 1))
        if j < len(right) and right[j] == "*":
            return overlap(i, j + 1) or (i < len(left) and overlap(i + 1, j))
        return i < len(left) and j < len(right) and left[i] == right[j] and overlap(i + 1, j + 1)

    return overlap(0, 0)


def _logged(pattern: str, formats: tuple[str, ...]) -> bool:
    return any(_globs_overlap(pattern, PLACEHOLDER.sub("*", fmt)) for fmt in formats)


LOG_ALERTS: Final = [alert for alert in _alerts() if alert.log is not None]


def test_every_alert_has_a_known_severity_status_and_a_unique_name() -> None:
    alerts = _alerts()
    names = [alert.name for alert in alerts]

    assert len(names) == len(set(names))
    for alert in alerts:
        assert alert.fields["severity"] in SEVERITIES, alert.name
        assert alert.fields["status"] in STATUSES, alert.name
        assert alert.fields.get("threshold"), alert.name


def test_every_runbook_exists_with_its_section() -> None:
    for alert in _alerts():
        path, _, anchor = alert.fields["runbook"].partition("#")
        doc = ROOT / path

        assert doc.is_file(), f"{alert.name}: {path}"
        if anchor:
            headings = re.findall(r"^#+ (.+)$", doc.read_text(encoding="utf-8"), re.MULTILINE)
            slugs = {re.sub(r"[^a-z0-9 -]", "", h.lower()).replace(" ", "-") for h in headings}
            assert anchor in slugs, f"{alert.name}: no section #{anchor} in {path}"


@pytest.mark.parametrize("alert", LOG_ALERTS, ids=lambda alert: alert.name)
def test_log_alert_matches_a_line_the_app_logs(alert: Alert) -> None:
    assert alert.log is not None
    logs = _app_logs()
    logger = LOGGER.search(alert.log)
    if logger is None:
        formats = tuple(fmt for found in logs.formats.values() for fmt in found)
    else:
        # A module run with python -m logs as "__main__", so a filter on its name never fires.
        assert logger.group(1) in logs.formats, f"{alert.name}: no module {logger.group(1)}"
        assert logger.group(1) not in logs.entry_modules, f"{alert.name}: {logger.group(1)}"
        formats = logs.formats[logger.group(1)]
    messages = MESSAGE.findall(alert.log)

    assert messages, alert.name
    for message in messages:
        assert _logged(message, formats), f"{alert.name}: nothing logs {message!r}"
        for code in CODE.findall(message):
            assert code in logs.constants, f"{alert.name}: the app never uses {code}"
        if message.startswith(METRIC_PREFIX):
            metric = message.removeprefix(METRIC_PREFIX).split(" ", 1)[0]
            assert metric in logs.metrics, f"{alert.name}: no _metric({metric!r})"


def test_publishing_and_ads_alerts_page_when_an_ad_may_still_spend() -> None:
    by_name = {alert.name: alert for alert in _alerts()}
    expected = {
        "PublicationOutcomeUnknown",
        "AdRunOutcomeUnknown",
        "AdPauseUnconfirmed",
        "AdPauseRefused",
        "AdSpendSyncFailing",
        "AdSpendSyncRefusedToStart",
    }

    assert expected <= set(by_name)
    for name in expected:
        assert by_name[name].fields["status"] == "log-line", name
        wanted = "critical" if name in CRITICAL else "warning"
        assert by_name[name].fields["severity"] == wanted, name


def test_a_pattern_must_match_the_logged_text() -> None:
    # The matcher itself: a wrong word or a code the line can't carry does not pass.
    formats = ("ad run outcome unknown run=%s code=%s",)

    assert _logged("ad run outcome unknown run=*", formats)
    assert _logged("*code=PAUSE_UNCONFIRMED", formats)
    assert not _logged("ad run outcome lost run=*", formats)
    assert not _logged("ad run outcome unknown", formats)
