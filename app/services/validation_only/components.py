"""Component validators wired from what main has today (NRC-40).

- caption: NRC-7's caption validation job on the worker, which stores a run for each version
  (validation_only.captions).
- disclosures: FACT-02 (the study's required wording) is the caption check's result alone; wording
  only in the media (an image's OCR text, a video's on-screen text and speech) is shown as
  information. The legacy REC-07 also passes on media text.
- image: NRC-8's image validation job on each uploaded image (validation_only.media_checks).
- video: NRC-9's video validation job on each uploaded video (validation_only.media_checks).
- cross-media: the caption, each image's OCR text and each video's on-screen text and speech read
  together by a cross-media validation job on the worker (CrossMediaValidator).
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Final
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.models import ValidationRun
from app.models.enums import Outcome, ValidationInputKind
from app.models.validation_only import ComponentKind, ComponentStatus
from app.schemas.policies import PolicyBundleRead, PolicyRule
from app.schemas.tenancy import StudyFacts
from app.schemas.validation_only import MediaCheck
from app.schemas.validations import CoverageGap, RuleResult, RuleResultValue
from app.services import rules, validations
from app.services.jobs import TERMINAL_STATES
from app.services.policy_context import PolicyContextProvider
from app.services.policy_context.manifest import MAX_STATEMENT_CHARS
from app.services.validation_only import job_admission
from app.services.validation_only.captions import (
    NO_FACTS,
    CaptionRulesValidator,
)
from app.services.validation_only.cross_media_jobs import judged_only
from app.services.validation_only.cross_media_keys import (
    cross_media_reuse_key,
    cross_media_statement,
    cross_media_target,
)
from app.services.validation_only.media_checks import (
    IMAGE,
    NO_SNAPSHOT_DETAIL,
    VIDEO,
    MediaSpec,
    UploadedMediaValidator,
)
from app.services.validation_only.ports import (
    ComponentResult,
    ComponentValidator,
    ValidationSubject,
)

DISCLOSURE_PROVIDER: Final = "nrc7-rules"
# The policy's disclosure rule: the bundle's FACT-02, or REC-07, its legacy id (the demo seed).
_DISCLOSURE_RULE_IDS: Final = (rules.BUNDLE_DISCLOSURE_RULE_ID, rules.DISCLOSURE_RULE_ID)
CAPTION_PENDING_DETAIL: Final = (
    "Waiting for the caption check, which judges the study's required disclosure."
)
NO_DISCLOSURE_RULE_DETAIL: Final = (
    "The policy has no FACT-02 rule (the study's required disclosure wording)."
)
NOT_JUDGED_REASON: Final = "The caption check did not judge {rule_id}."
DOUBTFUL_REASON: Final = (
    "Only text read with low confidence or by the simulated OCR could have the required "
    "disclosure ({labels}), so it needs review."
)
NOT_SETTLED_DETAIL: Final = (
    "The caption check could not settle the required disclosure, and the media text does not "
    "have it."
)
_DETAIL: Final[Mapping[RuleResultValue, str]] = {
    RuleResultValue.PASS: "Required disclosure found.",
    RuleResultValue.FAIL: "The required disclosure is missing from the caption and the media text.",
}
CAPTION_NOT_CHECKED_DETAIL: Final = (
    "The caption could not be checked, and FACT-02 is decided by the caption alone."
)
_CAPTION_ONLY_DETAIL: Final[Mapping[RuleResultValue, str]] = {
    RuleResultValue.FAIL: "The required disclosure is missing from the caption.",
    RuleResultValue.UNABLE_TO_ASSESS: "The caption check could not settle the required disclosure.",
    RuleResultValue.NEEDS_REVIEW: "The caption check left the required disclosure to a person.",
}
# Media is read by its own component; the caption's result comes from the caption check.
_EXTRACTORS: Final = (ComponentKind.IMAGE, ComponentKind.VIDEO)
# Which unread component the disclosure check reports first: a pending one makes it wait.
_UNREAD_RANK: Final[Mapping[ComponentStatus, int]] = {
    ComponentStatus.PENDING: 0,
    ComponentStatus.EXTRACTION_FAILED: 1,
    ComponentStatus.RULES_MISSING: 2,
}


@dataclass(frozen=True, slots=True)
class DisclosureCoverageValidator:
    """The policy's disclosure rule over the whole content.

    FACT-02 (the study's required wording) is decided by the caption alone: the result is the
    caption check's FACT-02 result, and this waits while that check runs. Wording found only
    in the media (image text, an image run's judgement, video text) is added to the detail as
    information and never changes the outcome, so unread, doubtful or pending media does not
    block or change it either.

    The legacy REC-07 (the demo seed) keeps the NRC-40 decision (see disclosures): the caption
    or the media can pass it. Found anywhere: PASS. Not found and every media item read: the
    caption check's result. Not found while some media was not read: that component's status.
    Not found reliably while some image text was read with low confidence or by the simulated
    OCR: needs review. Never a pass on unread or doubtful media.
    """

    component: ComponentKind = ComponentKind.DISCLOSURES

    async def check(
        self,
        db: AsyncSession,
        subject: ValidationSubject,
        earlier: Mapping[ComponentKind, ComponentResult],
        previous: ComponentResult | None,
    ) -> ComponentResult:
        if subject.policy is None:
            return _rules_missing(self.component, "The tenant has no active policy.")
        by_id = {rule.rule_id: rule for rule in subject.policy.rules}
        rule = next((by_id[key] for key in _DISCLOSURE_RULE_IDS if key in by_id), None)
        if rule is None:
            return _rules_missing(self.component, NO_DISCLOSURE_RULE_DETAIL)

        caption = earlier.get(ComponentKind.CAPTION)
        if caption is not None and caption.status is ComponentStatus.PENDING:
            return ComponentResult(
                component=self.component,
                status=ComponentStatus.PENDING,
                detail=CAPTION_PENDING_DETAIL,
                waits_on=caption.waits_on,
            )
        judged: RuleResult | None = None
        unread: list[ComponentResult] = []
        if caption is not None and caption.status is ComponentStatus.COMPLETED:
            judged = next(
                (item for item in caption.rule_results if item.rule_id == rule.rule_id), None
            )
        elif caption is not None and caption.status is not ComponentStatus.NOT_APPLICABLE:
            unread.append(caption)
        facts = subject.study_facts or NO_FACTS
        captions_only = rule.rule_id == rules.BUNDLE_DISCLOSURE_RULE_ID
        if captions_only and unread:
            return ComponentResult(
                component=self.component,
                status=unread[0].status,
                detail=CAPTION_NOT_CHECKED_DETAIL,
                waits_on=unread[0].waits_on,
            )
        value, reason = _caption_value(judged, caption, rule.rule_id)
        # FACT-02's result is the caption's. Media is read only to add an information line.
        if captions_only and value is RuleResultValue.PASS:
            return _completed(self.component, rule, value, reason, _DETAIL[value])
        read = await _read_media(db, subject, earlier, rule)
        if captions_only:
            return _completed(
                self.component,
                rule,
                value,
                reason,
                " ".join(filter(None, (_CAPTION_ONLY_DETAIL.get(value), _media_note(read, facts)))),
            )
        unread.extend(read.unread)
        found = (
            (judged is not None and judged.result is RuleResultValue.PASS)
            or bool(read.judged)
            or any(_has_disclosure(text, rule.rule_id, facts) for _, text in read.texts)
        )
        if not found and unread:
            first = min(unread, key=lambda result: _UNREAD_RANK.get(result.status, 3))
            return ComponentResult(
                component=self.component,
                status=first.status,
                detail=f"The required disclosure was not found in the text read so far, and the "
                f"{first.component.value} content could not be read.",
                waits_on=first.waits_on,
            )
        if found:
            value, reason = RuleResultValue.PASS, None
        elif read.unsure:
            value = RuleResultValue.UNABLE_TO_ASSESS
            reason = DOUBTFUL_REASON.format(labels=", ".join(label for label, _ in read.unsure))
        return _completed(
            self.component, rule, value, reason, _DETAIL.get(value, NOT_SETTLED_DETAIL)
        )


async def _video_texts(
    db: AsyncSession, subject: ValidationSubject, video: ComponentResult
) -> list[str] | None:
    # Each video's text when every video was read in full and with confidence; None otherwise
    # (its NRC-9 run's own disclosure results decide then, as an image's do).
    if video.status is not ComponentStatus.COMPLETED or not video.media_checks:
        return None
    media = await _media_texts(db, subject, VIDEO, video)
    if media.unread or media.unsure:
        return None
    return [part.text for part in media.parts]


def _completed(
    component: ComponentKind,
    rule: PolicyRule,
    value: RuleResultValue,
    reason: str | None,
    detail: str,
) -> ComponentResult:
    return ComponentResult(
        component=component,
        status=ComponentStatus.COMPLETED,
        outcome=rules.outcome_of([(rule, value)]),
        detail=detail,
        rule_results=(
            RuleResult(
                rule_id=rule.rule_id,
                rule_version=rule.rule_version,
                mandatory=rule.mandatory,
                result=value,
                reason=reason,
            ),
        ),
        provider=DISCLOSURE_PROVIDER,
    )


@dataclass(frozen=True, slots=True)
class _MediaRead:
    # What the media shows of the disclosure: each text (label, text) read reliably or with
    # doubt, the media whose own run passed the rule, and the media that was not read.
    texts: list[tuple[str, str]]
    unsure: list[tuple[str, str]]
    judged: list[str]
    unread: list[ComponentResult]


async def _read_media(
    db: AsyncSession,
    subject: ValidationSubject,
    earlier: Mapping[ComponentKind, ComponentResult],
    rule: PolicyRule,
) -> _MediaRead:
    read = _MediaRead([], [], [], [])
    for kind in _EXTRACTORS:
        result = earlier.get(kind)
        if result is None or result.status is ComponentStatus.NOT_APPLICABLE:
            continue
        label = f"the {kind.value}"
        media_judged = _disclosure_judged(result, rule)
        # A video's speech and on-screen text, read in full, count as one more text.
        video = await _video_texts(db, subject, result) if kind is ComponentKind.VIDEO else None
        if result.status is ComponentStatus.COMPLETED and result.extracted_text is not None:
            read.texts.append((label, result.extracted_text))
        elif video is not None:
            read.texts.extend((label, text) for text in video)
        elif media_judged is not None:
            if media_judged:
                read.judged.append(label)
        elif kind is ComponentKind.IMAGE and result.media_checks:
            # The text each image's NRC-8 run kept (that run does not judge FACT-02).
            media = await _media_texts(db, subject, IMAGE, result)
            read.texts.extend(
                (part.label, part.text) for part in media.parts if part.label not in media.unsure
            )
            read.unsure.extend(
                (part.label, part.text) for part in media.parts if part.label in media.unsure
            )
            read.unread.extend(media.unread)
        elif result.status is ComponentStatus.COMPLETED:
            # Completed without reporting its text: treat as unreadable, never as clean.
            read.unread.append(
                replace(
                    result,
                    status=ComponentStatus.EXTRACTION_FAILED,
                    outcome=None,
                    detail="It reported no text.",
                )
            )
        else:
            read.unread.append(result)
    return read


def _media_note(read: _MediaRead, facts: StudyFacts) -> str | None:
    # Information only: wording the media shows never changes FACT-02, which checks captions.
    rule_id = rules.BUNDLE_DISCLOSURE_RULE_ID
    sure = read.judged + [
        label for label, text in read.texts if _has_disclosure(text, rule_id, facts)
    ]
    doubtful = [label for label, text in read.unsure if _has_disclosure(text, rule_id, facts)]
    notes = []
    if sure:
        notes.append(f"The wording is in {' and '.join(sure)}, but the rule checks captions only.")
    if doubtful:
        notes.append(
            f"The wording may be in {' and '.join(doubtful)} (text read with low confidence or "
            "by the simulated OCR), but the rule checks captions only."
        )
    return " ".join(notes) or None


def _caption_value(
    judged: RuleResult | None, caption: ComponentResult | None, rule_id: str
) -> tuple[RuleResultValue, str | None]:
    # The caption check's result, or FAIL without a caption.
    if judged is not None:
        return judged.result, judged.reason
    if caption is None or caption.status is ComponentStatus.NOT_APPLICABLE:
        return RuleResultValue.FAIL, None
    return RuleResultValue.UNABLE_TO_ASSESS, NOT_JUDGED_REASON.format(rule_id=rule_id)


def _has_disclosure(text: str, rule_id: str, facts: StudyFacts) -> bool:
    # FACT-02 with no required wording finds nothing missing, which is not finding it.
    if rule_id == rules.BUNDLE_DISCLOSURE_RULE_ID and not any(
        wording.strip() for wording in facts.required_disclosures
    ):
        return False
    return not rules.TEXT_CHECKS[rule_id](text, facts)


def _disclosure_judged(result: ComponentResult, rule: PolicyRule) -> bool | None:
    """Whether a media component that keeps no text found the disclosure, from its own results.

    Each media item is judged on its own (a carousel needs it in one image, like one text).
    True: some item passed the rule. False: every item was judged on it (PASS or FAIL) and
    none passed. None: it has text, did not complete, or left the rule unjudged on an item.
    """
    if result.status is not ComponentStatus.COMPLETED or result.extracted_text is not None:
        return None
    items = [check.rule_results for check in result.media_checks] or [list(result.rule_results)]
    values = [
        next((item.result for item in rule_results if item.rule_id == rule.rule_id), None)
        for rule_results in items
    ]
    if any(value not in {RuleResultValue.PASS, RuleResultValue.FAIL} for value in values):
        return None
    return RuleResultValue.PASS in values


def _rules_missing(component: ComponentKind, detail: str) -> ComponentResult:
    return ComponentResult(component=component, status=ComponentStatus.RULES_MISSING, detail=detail)


CROSS_MEDIA_PROVIDER: Final = "nrc7-rules-across+nrc5-context"
CROSS_MEDIA_JOB_PROVIDER: Final = "nrc7-cross-media-job"
CROSS_MEDIA_WAITS_ON: Final = "NRC-7 cross-media validation job (worker)"
CROSS_MEDIA_NO_TEXT_DETAIL: Final = (
    "Fewer than two texts have words in them, so nothing could be split or contradicted across "
    "the caption and the media."
)
TEXT_NOT_KEPT_DETAIL: Final = (
    "The text of {label} could not be read, so it was not checked with the other texts."
)
TEXT_UNSURE_GAP: Final = (
    "The text read from {label} may be wrong (words read with low confidence, or by the "
    "SIMULATED OCR engine) or incomplete (part of a video not read), so the check across texts "
    "can't pass."
)
WAITING_DETAIL: Final = "Waiting for the worker's NRC-7 cross-media validation job."
WAITING_FOR_SLOT_DETAIL: Final = (
    "The tenant's validation limit or daily budget is reached; refresh the report later to queue "
    "the cross-media validation job."
)
JOB_STOPPED_GAP: Final = (
    "The cross-media validation job did not finish ({reason}), so only the code checks ran here "
    "and the semantic rules stay unassessed; a person must review them."
)
RUN_DETAIL: Final = (
    "Caption and media text read together by an NRC-7 cross-media validation job on the worker: "
    "the code checks, then the model check of the semantic rules they left open when it is on. "
    "Policy context manifest {manifest}."
)


@dataclass(frozen=True, slots=True)
class _MediaTexts:
    # What the image or video component's runs kept: the texts read, the items that were not
    # (each as a result saying why), and the labels of texts that may be wrong or incomplete.
    parts: list[rules.TextPart]
    unread: list[ComponentResult]
    unsure: list[str]


@dataclass(frozen=True, slots=True)
class _Read:
    # What one cross-media check works from: the policy and target, the texts read (the ones with
    # words in them, the caption first) and what of the media was not read, or not with confidence.
    policy: PolicyBundleRead
    target: validations.Target
    texts: list[rules.TextPart]
    media: _MediaTexts


@dataclass(frozen=True, slots=True)
class CrossMediaValidator:
    """The caption and each media item's text read together (NRC-40 cross-media).

    Each text is checked on its own by its component; this reads them together, with the text
    each image's NRC-8 run and each video's NRC-9 run (on-screen text and speech) kept
    (result.ocr). A cross-media validation job on the worker (app.services.validation_only.
    cross_media_jobs) checks them, queued like the caption's job: reuse a finished run, join a
    running job, else queue within the tenant's limit and daily budget. The job reports what no
    text shows alone (a prohibited phrase or study fact split across two texts, age ranges that
    differ) and asks the model about the semantic rules (CHV-01, FED-02 to FED-09). Disclosure
    rules are left out: the disclosures component judges them (FACT-02 on the caption alone,
    the legacy REC-07 on the caption or an image).

    Never a pass on text not read: an item still being checked keeps it PENDING, one whose text
    was not read makes it EXTRACTION_FAILED (or that item's status) unless a FAIL was found, and
    text read with low confidence, by a simulated reader, or from a video not read in full can't
    pass. Only texts that are all read, and read with confidence, queue a job; otherwise the
    request runs the code checks alone (no model), which can't pass. A job that stops without a
    run is held at NEEDS_REVIEW at best, with a coverage gap.
    """

    context_provider: PolicyContextProvider
    context_timeout_seconds: float
    settings: Settings
    component: ComponentKind = ComponentKind.CROSS_MEDIA

    async def check(
        self,
        db: AsyncSession,
        subject: ValidationSubject,
        earlier: Mapping[ComponentKind, ComponentResult],
        previous: ComponentResult | None,
    ) -> ComponentResult:
        policy = subject.policy
        if policy is None:
            return _rules_missing(self.component, "The tenant has no active policy.")
        images = await _media_texts(db, subject, IMAGE, earlier.get(ComponentKind.IMAGE))
        videos = await _media_texts(db, subject, VIDEO, earlier.get(ComponentKind.VIDEO))
        media = _MediaTexts(
            [*images.parts, *videos.parts],
            [*images.unread, *videos.unread],
            [*images.unsure, *videos.unsure],
        )
        caption = (
            [] if subject.caption is None else [rules.TextPart("the caption", subject.caption)]
        )
        texts = [part for part in (*caption, *media.parts) if part.text.strip()]
        if len(texts) < 2:
            if media.unread:
                return self._unread(media.unread)
            return ComponentResult(
                component=self.component,
                status=ComponentStatus.COMPLETED,
                outcome=Outcome.PASS,
                detail=CROSS_MEDIA_NO_TEXT_DETAIL,
                provider=CROSS_MEDIA_PROVIDER,
            )
        target = cross_media_target(subject)
        if target is None:
            # Unreachable while media needs a snapshot to be read; never a pass without one.
            return ComponentResult(
                component=self.component,
                status=ComponentStatus.NOT_AVAILABLE,
                detail=NO_SNAPSHOT_DETAIL,
            )
        read = _Read(policy, target, texts, media)
        if previous is not None and previous.job_id is not None:
            return await self._from_job(db, subject, read, previous.job_id)
        if media.unread or media.unsure:
            # No job for text that is not final, or that can't pass anyway: nothing to pay for.
            return await self._in_request(db, subject, read)
        return await self._queued(db, subject, read)

    async def _queued(
        self, db: AsyncSession, subject: ValidationSubject, read: _Read
    ) -> ComponentResult:
        # This version's run from the cross-media job: a reused run, a joined job, or a new one.
        now = datetime.now(tz=UTC)
        admitted = await job_admission.admit(
            db,
            subject,
            job_kind=validations.CROSS_MEDIA_JOB_KIND,
            key=cross_media_reuse_key(
                read.texts, read.target, read.policy, self.settings, now.date()
            ),
            target=read.target,
            policy=read.policy,
            settings=self.settings,
            now=now,
        )
        if admitted.run is not None:
            return _from_run(admitted.run, job_id=None)
        return _waiting(admitted.job_id)

    async def _from_job(
        self, db: AsyncSession, subject: ValidationSubject, read: _Read, job_id: UUID
    ) -> ComponentResult:
        # The job's state now; its stored run once it succeeded, if it checked the texts read
        # now. A run stored for another version of this creative (a joined job) is copied here.
        job, run = await job_admission.job_and_run(
            db, subject, job_id, validations.CROSS_MEDIA_JOB_KIND
        )
        if job is not None and job.state not in TERMINAL_STATES:
            return _waiting(job.id)
        statement_hash = validations.input_hash(
            ValidationInputKind.TEXT, cross_media_statement(read.texts)
        )
        if job is None or run is None or run.outcome is None or run.input_hash != statement_hash:
            reason = job_admission.stopped_reason(job)
            return await self._stopped(db, subject, read, job_id, reason)
        if run.client_creative_version != subject.version:
            run = await job_admission.copied(db, subject, run)
        return _from_run(run, job_id=job.id)

    async def _stopped(
        self, db: AsyncSession, subject: ValidationSubject, read: _Read, job_id: UUID, reason: str
    ) -> ComponentResult:
        # The code checks' result, held from passing, with a gap saying why.
        inline = await self._in_request(db, subject, read)
        if inline.outcome is None:
            return inline
        return replace(
            inline,
            outcome=rules.strictest([inline.outcome, Outcome.NEEDS_REVIEW]),
            coverage_gaps=(
                *inline.coverage_gaps,
                CoverageGap(reason=JOB_STOPPED_GAP.format(reason=reason)),
            ),
            job_id=job_id,
        )

    async def _in_request(
        self, db: AsyncSession, subject: ValidationSubject, read: _Read
    ) -> ComponentResult:
        # The code checks in the request, never the model.
        media = read.media
        evaluation, gaps, detail = await self._evaluate(
            db, subject, read.policy, read.target, read.texts
        )
        if media.unread and evaluation.outcome is not Outcome.FAIL:
            return self._unread(media.unread)
        if media.unsure:
            evaluation = rules.without_pass(evaluation)
            gaps.extend(
                CoverageGap(reason=TEXT_UNSURE_GAP.format(label=label)) for label in media.unsure
            )
        gaps.extend(
            CoverageGap(reason=item.detail or TEXT_NOT_KEPT_DETAIL.format(label="a media item"))
            for item in media.unread
        )
        return ComponentResult(
            component=self.component,
            status=ComponentStatus.COMPLETED,
            outcome=evaluation.outcome,
            detail=detail,
            rule_results=tuple(evaluation.rule_results),
            findings=tuple(evaluation.findings),
            coverage_gaps=(*evaluation.coverage_gaps, *gaps),
            provider=CROSS_MEDIA_PROVIDER,
        )

    async def _evaluate(
        self,
        db: AsyncSession,
        subject: ValidationSubject,
        policy: PolicyBundleRead,
        target: validations.Target,
        texts: list[rules.TextPart],
    ) -> tuple[rules.Evaluation, list[CoverageGap], str]:
        # The rules the policy context selects for the texts together (the caption's path), or the
        # legacy rules without context; disclosure rules left out either way.
        # The statement only adds evidence (rules are selected by scope, not by it), so long
        # media text is cut to its limit rather than losing the policy context.
        statement = rules.ACROSS_SEPARATOR.join(part.text for part in texts)[:MAX_STATEMENT_CHARS]
        stored, gaps = await validations.gather_context(
            db,
            subject.tenant_id,
            subject.actor,
            self.context_provider,
            self.context_timeout_seconds,
            ValidationInputKind.TEXT,
            statement,
            target,
            policy,
            datetime.now(tz=UTC),
        )
        if stored is None:
            legacy = {
                rule_id: rule
                for rule_id, rule in rules.applicable_rules(
                    policy, ValidationInputKind.TEXT
                ).items()
                if rule_id not in _DISCLOSURE_RULE_IDS
            }
            across = rules.evaluate_text_across(texts, legacy, target.facts)
            evaluation = rules.apply_missing_policy_context(
                across, judged_only(legacy, across), validations.CONTEXT_UNAVAILABLE_RULE
            )
            detail = "Caption and media text read together with the legacy phrase checks."
            return evaluation, gaps, detail
        selected = [
            rule
            for rule in await validations.graph_rules(
                db, subject.tenant_id, stored.manifest, policy
            )
            if rule.rule_id not in _DISCLOSURE_RULE_IDS
        ]
        across = rules.evaluate_graph_rules_across(texts, selected, target.facts)
        evaluation = rules.apply_policy_context(
            across, judged_only({rule.rule_id: rule for rule in selected}, across), stored.manifest
        )
        detail = (
            "Caption and media text read together by NRC-7's code checks: phrases and study facts "
            "split across them, and age ranges that differ (no model check in a request). "
            f"Policy context manifest {stored.id}."
        )
        return evaluation, gaps, detail

    def _unread(self, unread: list[ComponentResult]) -> ComponentResult:
        # The worst unread item decides: a pending one makes the report wait.
        first = min(unread, key=lambda result: _UNREAD_RANK.get(result.status, 3))
        return ComponentResult(
            component=self.component,
            status=first.status,
            detail=first.detail,
            waits_on=first.waits_on,
        )


def _from_run(run: ValidationRun, *, job_id: UUID | None) -> ComponentResult:
    # No text here: the run's rules, findings and gaps only (the media text is never returned).
    result = validations.StoredResult.model_validate(run.result)
    if run.outcome is None:
        raise ValueError(f"cross-media run {run.id} has no outcome")
    return ComponentResult(
        component=ComponentKind.CROSS_MEDIA,
        status=ComponentStatus.COMPLETED,
        outcome=run.outcome,
        detail=RUN_DETAIL.format(manifest=run.context_manifest_id or "none"),
        rule_results=tuple(result.rule_results),
        findings=tuple(result.findings),
        coverage_gaps=tuple(result.coverage_gaps),
        provider=CROSS_MEDIA_JOB_PROVIDER,
        job_id=job_id,
        validation_run_id=run.id,
    )


def _waiting(job_id: UUID | None) -> ComponentResult:
    # No provider: nothing was checked in this request, so no usage row (the job's run logs one
    # when a refresh reads it).
    return ComponentResult(
        component=ComponentKind.CROSS_MEDIA,
        status=ComponentStatus.PENDING,
        detail=WAITING_DETAIL if job_id is not None else WAITING_FOR_SLOT_DETAIL,
        waits_on=CROSS_MEDIA_WAITS_ON,
        job_id=job_id,
    )


async def _media_texts(
    db: AsyncSession, subject: ValidationSubject, spec: MediaSpec, media: ComponentResult | None
) -> _MediaTexts:
    # The text each item's stored run kept (an image's OCR, a video's on-screen text and speech),
    # read in one query, and what was not read.
    if media is None or media.status is ComponentStatus.NOT_APPLICABLE:
        return _MediaTexts([], [], [])
    if not media.media_checks:
        # Not checked at all (switched off, no rules, no snapshot): the component's own status.
        return _MediaTexts([], [] if media.status is ComponentStatus.COMPLETED else [media], [])
    runs = await _runs(db, subject, media.media_checks)
    several = len(media.media_checks) > 1
    texts = _MediaTexts([], [], [])
    for check in media.media_checks:
        label = f"{spec.noun} {check.position}" if several else f"the {spec.noun}"
        run = None if check.validation_run_id is None else runs.get(check.validation_run_id)
        ocr = None if run is None else validations.StoredResult.model_validate(run.result).ocr
        if check.status is ComponentStatus.COMPLETED and ocr is not None:
            texts.parts.append(rules.TextPart(label, ocr.text))
            if ocr.low_confidence_words or ocr.is_simulated or not ocr.complete:
                texts.unsure.append(label)
        elif check.status is ComponentStatus.COMPLETED:
            # Checked, but its run kept no text (it could not be read, or ran before text was
            # kept): never read, so never a pass.
            texts.unread.append(
                ComponentResult(
                    component=spec.component,
                    status=ComponentStatus.EXTRACTION_FAILED,
                    detail=TEXT_NOT_KEPT_DETAIL.format(label=label),
                )
            )
        else:
            texts.unread.append(
                ComponentResult(
                    component=spec.component,
                    status=check.status,
                    detail=check.detail,
                    waits_on=spec.waits_on if check.status is ComponentStatus.PENDING else None,
                )
            )
    return texts


async def _runs(
    db: AsyncSession, subject: ValidationSubject, checks: Sequence[MediaCheck]
) -> dict[UUID, ValidationRun]:
    # The stored runs of this creative's completed media checks, by id.
    run_ids = [
        check.validation_run_id
        for check in checks
        if check.status is ComponentStatus.COMPLETED and check.validation_run_id is not None
    ]
    if not run_ids:
        return {}
    found = await db.scalars(
        select(ValidationRun).where(
            ValidationRun.tenant_id == subject.tenant_id,
            ValidationRun.client_creative_id == subject.creative_id,
            ValidationRun.id.in_(run_ids),
        )
    )
    return {run.id: run for run in found}


def default_validators(
    context_provider: PolicyContextProvider, context_timeout_seconds: float, settings: Settings
) -> dict[ComponentKind, ComponentValidator]:
    return {
        ComponentKind.CAPTION: CaptionRulesValidator(
            context_provider, context_timeout_seconds, settings
        ),
        ComponentKind.IMAGE: UploadedMediaValidator(settings, IMAGE),
        ComponentKind.VIDEO: UploadedMediaValidator(settings, VIDEO),
        ComponentKind.DISCLOSURES: DisclosureCoverageValidator(),
        ComponentKind.CROSS_MEDIA: CrossMediaValidator(
            context_provider, context_timeout_seconds, settings
        ),
    }
