"""The web app's zod schemas for the workspace searches, mirrored field by field.

Source: nrc-marketing-web PR #17, src/api/workspace.ts (DraftSummarySchema, DraftPageSchema,
ApprovalRequestSchema, ApprovalPageSchema and the DraftValidation, ReviewState and ApprovalCheck
enums). The web app parses every response with these; a response that fails them is a
CONTRACT_MISMATCH on screen. check() applies the same rules: every required key present, the
right JSON type, null only where nullable, enum values only from the enum, ISO date-times with an
offset (z.iso.datetime({ offset: true })), non-negative or positive integers where asked, and
counts keyed only by enum values. Extra keys are allowed (z.object strips them).
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final

DRAFT_VALIDATION: Final = ("NOT_RUN", "PASS", "FAIL", "NEEDS_REVIEW", "STALE", "RUNNING")
REVIEW_STATE: Final = (
    "NOT_SUBMITTED",
    "PENDING",
    "APPROVED",
    "CHANGES_REQUESTED",
    "REJECTED",
    "STALE",
)
CHECK_OUTCOME: Final = ("PASS", "FAIL", "NEEDS_REVIEW")
APPROVAL_CHECK: Final = ("PASS", "FAIL", "NEEDS_REVIEW", "STALE")
# zod 4's ISO date-time with an offset: Z or ±hh:mm, optional fractional seconds.
_ISO_DATETIME = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:\d{2})", re.ASCII
)


@dataclass(frozen=True, slots=True)
class Field:
    kind: str  # "string", "int", "bool", "datetime", "enum", "object"
    nullable: bool = False
    optional: bool = False
    enum: tuple[str, ...] = ()
    minimum: int | None = None
    shape: Mapping[str, Field] | None = None


DRAFT_SUMMARY: Final = {
    "id": Field("string"),
    "study_id": Field("string"),
    "study_title": Field("string"),
    "version": Field("int"),
    "prompt_preview": Field("string"),
    "caption_preview": Field("string", nullable=True),
    "updated_at": Field("datetime"),
    "created_at": Field("datetime", optional=True),
    "created_by": Field("string"),
    "validation": Field("enum", enum=DRAFT_VALIDATION),
    "review": Field("enum", enum=REVIEW_STATE),
    "has_image": Field("bool"),
}
APPROVAL_REQUEST: Final = {
    "approval_id": Field("string"),
    "creative_id": Field("string"),
    "creative_version": Field("int"),
    "study_title": Field("string"),
    "caption": Field("string"),
    "prompt": Field("string"),
    "channel_label": Field("string"),
    "submitted_by": Field("string"),
    "submitted_at": Field("datetime"),
    "due_at": Field("datetime", nullable=True),
    "state": Field("enum", enum=REVIEW_STATE),
    "validation": Field(
        "object",
        shape={
            "outcome": Field("enum", enum=CHECK_OUTCOME),
            "is_current": Field("bool"),
            "run_id": Field("string"),
            "open_findings": Field("int"),
        },
    ),
    "decided_by": Field("string", nullable=True),
    "decided_at": Field("datetime", nullable=True),
    "reason": Field("string", nullable=True),
    "is_own": Field("bool"),
}


def _check_value(path: str, value: object, field: Field) -> list[str]:
    if value is None:
        return [] if field.nullable else [f"{path}: null is not allowed"]
    match field.kind:
        case "string":
            ok = isinstance(value, str)
        case "int":
            ok = isinstance(value, int) and not isinstance(value, bool)
            if ok and field.minimum is not None and isinstance(value, int):
                ok = value >= field.minimum
        case "bool":
            ok = isinstance(value, bool)
        case "datetime":
            ok = isinstance(value, str) and _ISO_DATETIME.fullmatch(value) is not None
        case "enum":
            ok = value in field.enum
        case "object":
            if not isinstance(value, dict) or field.shape is None:
                return [f"{path}: expected an object"]
            return check_object(path, value, field.shape)
        case _:
            raise ValueError(f"unknown field kind {field.kind!r}")
    return [] if ok else [f"{path}: {value!r} is not a valid {field.kind}"]


def check_object(path: str, body: Mapping[str, object], shape: Mapping[str, Field]) -> list[str]:
    errors: list[str] = []
    for name, field in shape.items():
        if name not in body:
            if not field.optional:
                errors.append(f"{path}.{name}: missing")
            continue
        errors += _check_value(f"{path}.{name}", body[name], field)
    return errors


def check_page(
    body: Mapping[str, object], item: Mapping[str, Field], keys: tuple[str, ...]
) -> list[str]:
    """Problems with a DraftPage (item=DRAFT_SUMMARY, keys=DRAFT_VALIDATION) or an ApprovalPage
    (APPROVAL_REQUEST, REVIEW_STATE) body under the web app's schema; empty when it parses."""
    errors = check_object(
        "page",
        body,
        {
            "total": Field("int", minimum=0),
            "page": Field("int", minimum=1),
            "page_size": Field("int", minimum=1),
        },
    )
    items = body.get("items")
    if not isinstance(items, list):
        errors.append("page.items: expected an array")
    else:
        for index, row in enumerate(items):
            if not isinstance(row, dict):
                errors.append(f"page.items[{index}]: expected an object")
                continue
            errors += check_object(f"page.items[{index}]", row, item)
    counts = body.get("counts")
    if not isinstance(counts, dict):
        errors.append("page.counts: expected an object")
    else:
        for key, count in counts.items():
            if key not in keys:
                errors.append(f"page.counts: {key!r} is not an enum value")
            errors += _check_value(f"page.counts.{key}", count, Field("int", minimum=0))
    return errors
