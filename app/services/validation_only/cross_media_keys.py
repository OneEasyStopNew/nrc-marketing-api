# What the cross-media job checks and how it is keyed (NRC-40): the post's target and its reuse
# key. Kept apart from the component and the worker so each can be replaced on its own; both
# the request (the component) and the worker call them, and must get the same answers.

import hashlib
import json
from collections.abc import Sequence
from datetime import date
from typing import Final

from app.core.config import Settings
from app.models.enums import ValidationInputKind
from app.schemas.policies import PolicyBundleRead
from app.services import rules, validations
from app.services.validation_only.media_checks import snapshot_target
from app.services.validation_only.ports import ValidationSubject

# Bump when the statement's layout or this key's parts change, so a stored run is not reused.
CROSS_MEDIA_KEY_VERSION: Final = 1
# First line of the text the judge reads: the caption's guidance speaks of one caption, and this
# says what it is given instead.
STATEMENT_PREAMBLE: Final = (
    "The texts of one post, each under its label: the caption and the words read from its images "
    "and videos. Judge them together, as the post a reader sees."
)


def cross_media_target(subject: ValidationSubject) -> validations.Target | None:
    # What validations.gather_context reads of the post and its study snapshot, and what the
    # worker reads back with validations.load_client_target. None without an approved snapshot.
    return snapshot_target(subject)


def cross_media_statement(parts: Sequence[rules.TextPart]) -> str:
    # The texts in the order they were read (the caption, the images, the videos), as the judge
    # reads them, and what the run's input hash covers.
    labelled = (f"[{part.label}]\n{part.text}" for part in parts)
    return "\n\n".join((STATEMENT_PREAMBLE, *labelled))


def cross_media_reuse_key(
    parts: Sequence[rules.TextPart],
    target: validations.Target,
    policy: PolicyBundleRead,
    settings: Settings,
    day: date,
) -> str:
    # Everything the result depends on: the validations.reuse_key of the statement (its text hash,
    # policy bundle, study snapshot, evaluation version, judge model, prompt and the day), and
    # the set of text sources, so another split of the same words is another key.
    base = validations.reuse_key(
        ValidationInputKind.TEXT, cross_media_statement(parts), target, policy, settings, day
    )
    parts_of_key = {
        "cross_media": CROSS_MEDIA_KEY_VERSION,
        "base": base,
        "sources": [part.label for part in parts],
    }
    return hashlib.sha256(json.dumps(parts_of_key, sort_keys=True).encode()).hexdigest()
