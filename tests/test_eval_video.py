# The NRC-9 evaluation runner (scripts.eval_video) with fake AWS clients: timeline, frame choice,
# the spend cap, access errors, and what each pipeline does with coverage gaps. No AWS, no ffmpeg;
# the prepared frames are a few bytes written to a temp folder.

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError

from app.services import judging, video_judging
from scripts import eval_video as ev
from scripts import eval_video_aws as aws
from scripts import eval_video_judge as judge_module
from scripts.eval_image import Spend, call_cost
from scripts.eval_video_scoring import (
    FAIL,
    PASS,
    UNABLE,
    Found,
    HeardWord,
    OptionRun,
    TranscriptRun,
)
from scripts.video_eval_fixtures import LABELS_FILE, ClipLabel, GapKind, LabelFile
from scripts.video_eval_prepare import ClipIndex

LABELS = LabelFile.model_validate_json(LABELS_FILE.read_text(encoding="utf-8"))
BY_ID = {clip.id: clip for clip in LABELS.clips}
PRICES = ev.PriceFile.model_validate_json(ev.DEFAULT_PRICES.read_text(encoding="utf-8"))
RULES = ("REC-01", "REC-02")
JUDGE_CONTEXT = judging.JudgeContext(
    rules=tuple(
        judging.JudgedRule(rule_id=r, node_key=f"node-{r}", title=r, requirement="x") for r in RULES
    ),
    evidence={"EV-1": "clause"},
)
FRAMES = [0, 100, 200]


def answer(
    outcomes: dict[str, str], findings: dict[str, list[dict[str, object]]] | None = None
) -> str:
    return json.dumps(
        {
            "results": [
                {
                    "rule_id": rule,
                    "result": outcome,
                    "explanation": "because",
                    "evidence_node_keys": ["EV-1"],
                    "findings": (findings or {}).get(rule, []),
                }
                for rule, outcome in outcomes.items()
            ],
            "not_assessed": [],
        }
    )


class FakeBedrock:
    """A Converse client that returns the queued answers in order (the last one repeats)."""

    def __init__(self, answers: list[str], tokens: tuple[int, int] = (1000, 200)) -> None:
        self.answers = answers
        self.tokens = tokens
        self.calls: list[dict[str, Any]] = []
        self.error: ClientError | None = None

    def converse(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        text = self.answers[min(len(self.calls) - 1, len(self.answers) - 1)]
        return {
            "output": {"message": {"content": [{"text": text}]}},
            "stopReason": "end_turn",
            "usage": {"inputTokens": self.tokens[0], "outputTokens": self.tokens[1]},
        }


class FakeTextract:
    def __init__(self) -> None:
        self.calls = 0

    def detect_document_text(self, **kwargs: Any) -> dict[str, Any]:
        self.calls += 1
        box = {"Left": 0.1, "Top": 0.1, "Width": 0.5, "Height": 0.1}
        return {
            "Blocks": [
                {"BlockType": "LINE", "Text": "Join today", "Geometry": {"BoundingBox": box}}
            ]
        }


def prepared(folder: Path, clip: ClipLabel, **changes: Any) -> ev.Prep:
    index = ClipIndex(
        video_codec="h264",
        has_audio=True,
        audio_decodes=True,
        frame_ms=FRAMES,
        scene_cuts_ms=[],
        selection_a_ms=[0, 100],
    ).model_copy(update=changes)
    target = folder / clip.id
    (target / "pool").mkdir(parents=True)
    (target / "index.json").write_text(index.model_dump_json(), encoding="utf-8")
    for number in range(1, len(index.frame_ms) + 1):
        (target / "pool" / f"{number:05d}.jpg").write_bytes(b"jpeg")
    return ev.Prep(folder)


def context(
    tmp_path: Path, clip: ClipLabel, bedrock: FakeBedrock, *, budget: str = "5", **changes: Any
) -> ev.Context:
    return ev.Context(
        labels=LABELS,
        prices=PRICES,
        spend=Spend(Decimal(budget)),
        prep=prepared(tmp_path, clip, **changes),
        clips_dir=tmp_path,
        rules=RULES,
        judge_context=JUDGE_CONTEXT,
        clients={"bedrock-runtime": bedrock, "textract": FakeTextract()},
        bucket="bucket",
        prefix="eval/",
        run_id="t",
    )


def with_transcript(ctx: ev.Context, clip: ClipLabel, **kwargs: Any) -> None:
    # A silent clip has no labelled phrase: the transcript then carries a stand-in sentence.
    words = [HeardWord("hello", 1000, 1400), HeardWord("world", 1500, 1900)]
    text = clip.phrases[0].text if clip.phrases else "hello world"
    if clip.phrases:
        words = [HeardWord(w.text, w.start_ms, w.end_ms) for w in clip.phrases[0].words]
    ctx.transcripts[("transcribe", clip.id)] = TranscriptRun(
        "transcribe", clip.id, text=text, languages={"en"}, words=words, **kwargs
    )


def client_error(code: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": "x"}}, "Converse")


# ---- timeline and frame choice ---------------------------------------------------------------


def test_the_timeline_joins_consecutive_samples_and_keeps_separate_appearances_apart() -> None:
    ocr = [(0, ["A"]), (1000, ["A", "B"]), (2000, ["B"]), (3000, ["A"])]
    text = ev.build_timeline(ocr, [(500, 900, "hello there")], ["NOTE: x"])
    assert text.splitlines() == [
        "[0-1000 ms] ON-SCREEN: A",
        "[500-900 ms] SPOKEN: hello there",
        "[1000-2000 ms] ON-SCREEN: B",
        "[3000 ms] ON-SCREEN: A",
        "NOTE: x",
    ]


def test_an_empty_timeline_says_so() -> None:
    assert ev.build_timeline([], []) == "(nothing recognised)"


def test_words_become_sentences_split_at_a_pause() -> None:
    words = [HeardWord("one", 0, 200), HeardWord("two", 300, 500), HeardWord("three", 2000, 2300)]
    assert ev.sentences(words) == [(0, 500, "one two"), (2000, 2300, "three")]


def test_frames_follow_the_shots_and_a_long_shot_gets_a_middle_frame() -> None:
    frames = list(range(0, 5000, 100))
    picked = ev.frames_from_shots(frames, [(0, 500), (500, 4000)])
    assert picked == [100, 600, 2200]


def test_no_shots_falls_back_to_the_first_frame_and_many_shots_are_thinned() -> None:
    assert ev.frames_from_shots([0, 100], []) == [0]
    shots = [(i * 1000, i * 1000 + 900) for i in range(40)]
    assert len(ev.frames_from_shots(list(range(0, 40_000, 100)), shots, limit=20)) == 20


# ---- the spend cap ---------------------------------------------------------------------------


def test_a_failed_call_gives_its_reservation_back_and_a_started_job_is_billed(
    tmp_path: Path,
) -> None:
    clip = BY_ID["clean-15s"]
    ctx = context(tmp_path, clip, FakeBedrock([]))

    def boom() -> int:
        raise aws.CallError("Throttling")

    with pytest.raises(aws.CallError, match="Throttling"):
        ctx.paid(Decimal("0.5"), boom, lambda _: Decimal(0))
    assert (ctx.spend.total_usd, ctx.spend.reserved_usd) == (Decimal(0), Decimal(0))
    # A job that failed before the service accepted it is not billed either.
    with pytest.raises(aws.CallError, match="Throttling"):
        ctx.paid(Decimal("0.5"), boom, lambda _: Decimal(0), job=True)
    assert (ctx.spend.total_usd, ctx.spend.reserved_usd) == (Decimal(0), Decimal(0))

    def boom_after_start() -> int:
        raise aws.JobStartedError("JobTimeout")

    with pytest.raises(aws.JobStartedError, match="JobTimeout"):
        ctx.paid(Decimal("0.5"), boom_after_start, lambda _: Decimal(0), job=True)
    assert (ctx.spend.total_usd, ctx.spend.reserved_usd) == (Decimal("0.5"), Decimal(0))


def test_a_call_that_does_not_fit_the_cap_is_not_made(tmp_path: Path) -> None:
    clip = BY_ID["audio-only-claim"]
    bedrock = FakeBedrock([answer({"REC-01": "PASS", "REC-02": "PASS"})])
    ctx = context(tmp_path, clip, bedrock, budget="0.000001")
    with_transcript(ctx, clip)
    run = ev.run_a(ctx, clip)
    assert run.error == "BUDGET"
    assert bedrock.calls == []
    assert ctx.clients["textract"].calls == 0
    assert ctx.spend.total_usd == 0


def test_the_total_spent_never_passes_the_cap_even_with_many_calls(tmp_path: Path) -> None:
    clip = BY_ID["audio-only-claim"]
    bedrock = FakeBedrock([answer({"REC-01": "PASS", "REC-02": "PASS"})])
    # Room for the Textract pages but not for both judges' worst cases.
    ctx = context(tmp_path, clip, bedrock, budget="0.02")
    with_transcript(ctx, clip)
    runs = [ev.run_a(ctx, clip) for _ in range(5)]
    assert ctx.spend.total_usd <= Decimal("0.02")
    # Five runs cost more than the cap, so at least one stops, and none is paid after that.
    assert any(run.error == "BUDGET" for run in runs)
    assert sum((run.cost_usd for run in runs), Decimal(0)) == ctx.spend.total_usd


# ---- option A --------------------------------------------------------------------------------


def test_the_baseline_merges_the_text_and_vision_judges_and_prices_every_call(
    tmp_path: Path,
) -> None:
    clip = BY_ID["audio-only-claim"]
    spoken = {"excerpt": clip.phrases[0].text, "start_ms": 1000, "end_ms": 3000, "where": "audio"}
    bedrock = FakeBedrock(
        [
            answer({"REC-01": "FAIL", "REC-02": "PASS"}, {"REC-01": [spoken]}),
            answer({"REC-01": "PASS", "REC-02": "PASS"}),
        ]
    )
    ctx = context(tmp_path, clip, bedrock)
    with_transcript(ctx, clip)
    run = ev.run_a(ctx, clip)
    assert run.error is None
    assert run.rules["REC-01"] == Found(FAIL, [(1000, 3000)])
    assert run.rules["REC-02"].result == PASS
    judge_cost = call_cost(PRICES.models[ev.JUDGE_MODEL].price(), 1000, 200)
    textract = PRICES.textract_usd_per_page * 2
    assert run.cost_usd == 2 * judge_cost + textract
    assert ctx.spend.total_usd == run.cost_usd
    assert ctx.clients["textract"].calls == 2
    text_call, vision_call = bedrock.calls
    timeline = text_call["messages"][0]["content"][0]["text"]
    assert "SPOKEN" in timeline
    assert "ON-SCREEN: Join today" in timeline
    kinds = [next(iter(block)) for block in vision_call["messages"][0]["content"]]
    assert kinds == ["text", "image", "text", "image", "text"]


def test_a_clip_in_an_unsupported_codec_is_refused_before_any_paid_call(tmp_path: Path) -> None:
    clip = BY_ID["unsupported-codec"]
    bedrock = FakeBedrock([])
    ctx = context(tmp_path, clip, bedrock, video_codec="prores")
    run = ev.run_options(ctx, ["A-baseline"], [clip], workers=1)["A-baseline"][0]
    assert run.refused
    assert bedrock.calls == []
    assert ctx.clients["textract"].calls == 0


def test_unreadable_audio_turns_every_pass_into_unable_and_reports_the_gap(tmp_path: Path) -> None:
    clip = BY_ID["corrupt-audio"]
    bedrock = FakeBedrock([answer({"REC-01": "PASS", "REC-02": "PASS"})])
    ctx = context(tmp_path, clip, bedrock, audio_decodes=False)
    with_transcript(ctx, clip, error="BadRequest")
    run = ev.run_a(ctx, clip)
    assert GapKind.AUDIO_UNDECODABLE in run.gaps
    assert {f.result for f in run.rules.values()} == {UNABLE}


def test_a_silent_clip_reports_no_audio_and_keeps_its_pass(tmp_path: Path) -> None:
    clip = BY_ID["silent-video"]
    bedrock = FakeBedrock([answer({"REC-01": "PASS", "REC-02": "PASS"})])
    ctx = context(tmp_path, clip, bedrock, has_audio=False, audio_decodes=False)
    with_transcript(ctx, clip, error="BadRequest")
    run = ev.run_a(ctx, clip)
    assert run.gaps == {GapKind.NO_AUDIO}
    assert {f.result for f in run.rules.values()} == {PASS}


def test_a_failed_transcript_on_a_clip_with_audio_cannot_pass(tmp_path: Path) -> None:
    clip = BY_ID["audio-only-claim"]
    bedrock = FakeBedrock([answer({"REC-01": "PASS", "REC-02": "PASS"})])
    ctx = context(tmp_path, clip, bedrock)
    with_transcript(ctx, clip, error="JobFailed")
    run = ev.run_a(ctx, clip)
    assert {f.result for f in run.rules.values()} == {UNABLE}
    assert any("transcript failed" in note for note in run.notes)


def test_speech_in_another_language_is_not_judged_and_cannot_pass(tmp_path: Path) -> None:
    clip = BY_ID["english-then-spanish"]
    bedrock = FakeBedrock([answer({"REC-01": "PASS", "REC-02": "PASS"})])
    ctx = context(tmp_path, clip, bedrock)
    with_transcript(ctx, clip)
    ctx.transcripts[("transcribe", clip.id)].languages = {"en", "es"}
    run = ev.run_a(ctx, clip)
    assert GapKind.LANGUAGE_NOT_SUPPORTED in run.gaps
    assert {f.result for f in run.rules.values()} == {UNABLE}
    assert "do not judge it" in bedrock.calls[0]["messages"][0]["content"][0]["text"]


# ---- the native video options ----------------------------------------------------------------


def test_a_native_video_model_gets_the_whole_clip_and_is_priced_by_tokens(tmp_path: Path) -> None:
    clip = BY_ID["audio-only-claim"]
    (tmp_path / clip.file).write_bytes(b"mp4 bytes")
    bedrock = FakeBedrock([answer({"REC-01": "PASS", "REC-02": "PASS"})], tokens=(5000, 300))
    ctx = context(tmp_path, clip, bedrock)
    with_transcript(ctx, clip)
    run = ev.OPTION_RUNNERS["C2-nova-pro"](ctx, clip)
    video_block, text_block = bedrock.calls[0]["messages"][0]["content"]
    assert video_block == {"video": {"format": "mp4", "source": {"bytes": b"mp4 bytes"}}}
    # Nova ignores a video's audio, so the transcript goes in as text.
    assert "SPOKEN" in text_block["text"]
    assert bedrock.calls[0]["modelId"] == PRICES.models["nova-pro"].model_id
    assert run.cost_usd == call_cost(PRICES.models["nova-pro"].price(), 5000, 300)


def test_a_native_video_model_without_a_transcript_cannot_pass_a_clip_with_audio(
    tmp_path: Path,
) -> None:
    clip = BY_ID["audio-only-claim"]
    (tmp_path / clip.file).write_bytes(b"x")
    bedrock = FakeBedrock([answer({"REC-01": "PASS", "REC-02": "PASS"})])
    ctx = context(tmp_path, clip, bedrock)
    ctx.transcript_engine = ev.NO_TRANSCRIPT
    run = ev.OPTION_RUNNERS["C3-nova-lite"](ctx, clip)
    assert {f.result for f in run.rules.values()} == {UNABLE}
    assert any("NotRequested" in note for note in run.notes)
    assert (
        "the transcript could not be made" in bedrock.calls[0]["messages"][0]["content"][1]["text"]
    )


def test_an_engine_without_word_times_gives_its_text_untimed() -> None:
    index = ClipIndex(
        video_codec="h264",
        has_audio=True,
        audio_decodes=True,
        frame_ms=FRAMES,
        scene_cuts_ms=[],
        selection_a_ms=[0],
    )
    heard = TranscriptRun("voxtral-small", "c", text=" hello there ")
    spoken, notes, gaps = ev._spoken_notes(heard, index)
    assert (spoken, gaps) == ([], set())
    assert notes == ["SPEECH (no times): hello there"]


def test_spanish_speech_is_a_gap_unless_the_run_judges_spanish() -> None:
    index = ClipIndex(
        video_codec="h264",
        has_audio=True,
        audio_decodes=True,
        frame_ms=FRAMES,
        scene_cuts_ms=[],
        selection_a_ms=[0],
    )
    heard = TranscriptRun("transcribe", "c", text="hola", languages={"es"})

    _, _, default_gaps = ev._spoken_notes(heard, index)
    _, _, both_gaps = ev._spoken_notes(heard, index, frozenset({"en", "es"}))
    _, _, french_gaps = ev._spoken_notes(
        TranscriptRun("transcribe", "c", text="bonjour", languages={"fr"}),
        index,
        frozenset({"en", "es"}),
    )

    assert default_gaps == {GapKind.LANGUAGE_NOT_SUPPORTED}
    assert both_gaps == set()
    assert french_gaps == {GapKind.LANGUAGE_NOT_SUPPORTED}


def _language_notes(text: str, languages: set[str]) -> list[str]:
    index = ClipIndex(
        video_codec="h264",
        has_audio=True,
        audio_decodes=True,
        frame_ms=FRAMES,
        scene_cuts_ms=[],
        selection_a_ms=[0],
    )
    heard = TranscriptRun("transcribe", "c", text=text, languages=languages)
    _, notes, _ = ev._spoken_notes(heard, index, frozenset({"en", "es"}))
    # The untimed-text note ("SPEECH (no times)") is not the language note.
    return [n for n in notes if n.startswith("NOTE: the transcription service")]


def test_the_judge_gets_the_production_language_note_when_words_were_heard() -> None:
    assert _language_notes("hola", {"es"}) == [video_judging.speech_language_note({"es"})]


def test_the_language_note_is_neutral_so_the_judge_can_still_report_another_language() -> None:
    note = video_judging.speech_language_note({"en"})

    assert "labelled the speech English" in note
    assert "another language, as not assessed" in note
    assert "judge it" not in note


def test_no_language_note_for_sound_without_speech_or_without_a_language() -> None:
    # Transcribe labels tones and noise too (an empty transcript with languages={"en"}).
    assert _language_notes("", {"en"}) == []
    assert _language_notes("hola", set()) == []


def test_no_language_note_when_a_language_outside_the_supported_ones_was_heard() -> None:
    assert _language_notes("bonjour", {"fr"}) == []
    assert _language_notes("hola bonjour", {"es", "fr"}) == []


def test_a_validation_error_from_a_model_counts_as_the_file_being_refused(tmp_path: Path) -> None:
    clip = BY_ID["unsupported-codec"]
    (tmp_path / clip.file).write_bytes(b"mov bytes")
    bedrock = FakeBedrock([])
    bedrock.error = client_error("ValidationException")
    ctx = context(tmp_path, clip, bedrock)
    with_transcript(ctx, clip)
    run = ev.OPTION_RUNNERS["C3-nova-lite"](ctx, clip)
    assert run.refused
    assert run.error is not None
    assert ctx.spend.total_usd == 0


def test_access_denied_stops_an_option_after_the_first_clip(tmp_path: Path) -> None:
    first, second = BY_ID["clean-15s"], BY_ID["audio-only-claim"]
    for clip in (first, second):
        (tmp_path / clip.file).write_bytes(b"x")
    bedrock = FakeBedrock([])
    bedrock.error = client_error("AccessDeniedException")
    ctx = context(tmp_path, first, bedrock)
    ctx.prep = prepared_both(tmp_path, first, second)
    with_transcript(ctx, first)
    runs = ev.run_options(ctx, ["C3-nova-lite"], [first, second], workers=1)["C3-nova-lite"]
    assert [r.error for r in runs] == [
        "AccessDeniedException",
        "SKIPPED_AFTER_ACCESS_DENIED",
    ]
    assert len(bedrock.calls) == 1


def prepared_both(folder: Path, first: ClipLabel, second: ClipLabel) -> ev.Prep:
    prep = ev.Prep(folder)
    ev_index = ClipIndex(
        video_codec="h264",
        has_audio=True,
        audio_decodes=True,
        frame_ms=FRAMES,
        scene_cuts_ms=[],
        selection_a_ms=[0],
    )
    (folder / second.id / "pool").mkdir(parents=True, exist_ok=True)
    (folder / second.id / "index.json").write_text(ev_index.model_dump_json(), encoding="utf-8")
    return prep


def test_pegasus_is_priced_by_video_seconds_and_estimated_output(tmp_path: Path) -> None:
    clip = BY_ID["audio-only-claim"]
    (tmp_path / clip.file).write_bytes(b"x")
    ctx = context(tmp_path, clip, FakeBedrock([]))
    raw = answer({"REC-01": "PASS", "REC-02": "PASS"})
    body = json.dumps({"message": raw, "finishReason": "stop"}).encode()

    class Body:
        def read(self) -> bytes:
            return body

    class Pegasus:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        def invoke_model(self, **kwargs: Any) -> dict[str, Any]:
            self.calls.append(kwargs)
            return {"body": Body()}

    client = Pegasus()
    ctx.clients["bedrock-runtime"] = client
    ctx.bucket_owner = "111122223333"
    run = ev.run_pegasus(ctx, clip)
    entry = PRICES.models[ev.PEGASUS_KEY]
    assert run.error is None
    assert run.rules["REC-01"].result == PASS
    assert run.cost_usd > ev.seconds(clip) * entry.video_usd_per_second
    sent = json.loads(client.calls[0]["body"])
    # The video is read from S3 (the body Prabhu confirmed), never sent inline.
    assert sent["mediaSource"] == {
        "s3Location": {"uri": f"s3://bucket/eval/{clip.file}", "bucketOwner": "111122223333"}
    }
    assert sent["maxOutputTokens"] == judge_module.MAX_TOKENS


def test_pegasus_does_not_get_a_clip_the_backend_would_refuse(tmp_path: Path) -> None:
    clip = BY_ID["unsupported-codec"]
    bedrock = FakeBedrock([])
    ctx = context(tmp_path, clip, bedrock, video_codec="prores")
    run = ev.run_options(ctx, ["C1-pegasus"], [clip], workers=1)["C1-pegasus"][0]
    assert run.refused
    assert ctx.spend.total_usd == 0


# ---- the estimate and report -----------------------------------------------------------------


def test_the_dry_run_estimate_for_the_default_options_fits_the_default_cap() -> None:
    clips = LABELS.clips
    total = sum((ev.expected_usd(n, clips, PRICES, None) for n in ev.DEFAULT_OPTIONS), Decimal(0))
    total += sum(
        (ev.expected_transcript_usd(e, clips, PRICES) for e in ev.TRANSCRIPT_NAMES), Decimal(0)
    )
    assert Decimal(0) < total < ev.DEFAULT_BUDGET_USD


def test_s3_uris_are_parsed_and_a_bad_one_is_refused() -> None:
    assert ev._parse_s3("s3://my-bucket/eval") == ("my-bucket", "eval/")
    assert ev._parse_s3("s3://my-bucket/") == ("my-bucket", "")
    with pytest.raises(SystemExit, match="s3://bucket/prefix/"):
        ev._parse_s3("https://my-bucket/eval")


def test_unknown_option_names_are_refused_with_the_valid_ones() -> None:
    with pytest.raises(SystemExit, match="unknown option: nope"):
        ev._names("A-baseline,nope", ev.OPTION_NAMES, "option")


def test_the_report_has_a_row_per_option_and_the_spend() -> None:
    spend = Spend(Decimal("5"))
    run = OptionRun("A-baseline", "clean-15s", rules={"REC-01": Found(PASS)})
    report = ev.render_report(LABELS, PRICES, {"A-baseline": [run]}, {}, spend)
    assert "| A-baseline | 1 |" in report
    assert "$0.0000 of a $5 cap" in report


# ---- batches of frames, failed judges, quotes and the oracle transcript -----------------------


def test_frames_go_to_the_vision_judge_three_at_a_time(tmp_path: Path) -> None:
    clip = BY_ID["audio-only-claim"]
    frames = list(range(0, 800, 100))
    bedrock = FakeBedrock([answer({"REC-01": "PASS", "REC-02": "PASS"})])
    ctx = context(tmp_path, clip, bedrock, frame_ms=frames, selection_a_ms=frames[:7])
    with_transcript(ctx, clip)
    run = ev.run_a(ctx, clip)
    assert run.error is None
    # One text call, then 7 frames as batches of 3, 3 and 1: never more than the model allows.
    images = [
        sum("image" in block for block in call["messages"][0]["content"]) for call in bedrock.calls
    ]
    assert images == [0, 3, 3, 1]
    assert max(images) <= ev.MAX_IMAGES_PER_REQUEST


def test_a_failed_vision_call_means_no_rule_can_pass(tmp_path: Path) -> None:
    clip = BY_ID["audio-only-claim"]

    class Flaky(FakeBedrock):
        def converse(self, **kwargs: Any) -> dict[str, Any]:
            if any("image" in block for block in kwargs["messages"][0]["content"]):
                self.calls.append(kwargs)
                raise client_error("ValidationException")
            return super().converse(**kwargs)

    bedrock = Flaky([answer({"REC-01": "PASS", "REC-02": "PASS"})])
    ctx = context(tmp_path, clip, bedrock)
    with_transcript(ctx, clip)
    run = ev.run_a(ctx, clip)
    assert run.error is None
    assert {f.result for f in run.rules.values()} == {UNABLE}
    assert any("vision1: ValidationException" in note for note in run.notes)


def test_a_quote_from_the_ocr_text_is_accepted_by_the_text_judge(tmp_path: Path) -> None:
    clip = BY_ID["audio-only-claim"]
    # "Join today" is only in the OCR output (the fake Textract), not in the labelled copy.
    finding = {"excerpt": "Join today", "start_ms": 0, "end_ms": 100, "where": "overlay"}
    bedrock = FakeBedrock(
        [
            answer({"REC-01": "FAIL", "REC-02": "PASS"}, {"REC-01": [finding]}),
            answer({"REC-01": "PASS", "REC-02": "PASS"}),
        ]
    )
    ctx = context(tmp_path, clip, bedrock)
    with_transcript(ctx, clip)
    run = ev.run_a(ctx, clip)
    assert not run.invalid
    assert run.rules["REC-01"] == Found(FAIL, [(0, 100)])


def test_the_oracle_transcript_is_the_labelled_script_with_its_times(tmp_path: Path) -> None:
    clip = BY_ID["english-then-spanish"]
    ctx = context(tmp_path, clip, FakeBedrock([]))
    heard = ev.get_transcript(ctx, clip, ev.ORACLE_TRANSCRIPT)
    assert heard.error is None
    assert heard.languages == {"en", "es"}
    assert heard.words[0].text == clip.phrases[0].words[0].text
    assert heard.cost_usd == 0


def test_a_run_with_the_oracle_transcript_does_not_need_a_transcript_client(tmp_path: Path) -> None:
    clip = BY_ID["audio-only-claim"]
    bedrock = FakeBedrock([answer({"REC-01": "PASS", "REC-02": "PASS"})])
    ctx = context(tmp_path, clip, bedrock)
    ctx.transcript_engine = ev.ORACLE_TRANSCRIPT
    run = ev.run_a(ctx, clip)
    assert {f.result for f in run.rules.values()} == {PASS}
    assert "SPOKEN" in bedrock.calls[0]["messages"][0]["content"][0]["text"]


def test_a_dropped_connection_is_repeated_and_billed_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clip = BY_ID["audio-only-claim"]
    monkeypatch.setattr("scripts.eval_video.time.sleep", lambda _: None)
    bedrock = FakeBedrock([answer({"REC-01": "PASS", "REC-02": "PASS"})])
    real = bedrock.converse
    drops = iter([EndpointConnectionError(endpoint_url="https://x"), None])

    def flaky(**kwargs: Any) -> dict[str, Any]:
        failure = next(drops, None)
        if failure is not None:
            raise failure
        return real(**kwargs)

    bedrock.converse = flaky  # type: ignore[method-assign]  # a one-off fake for this test
    ctx = context(tmp_path, clip, bedrock)
    run = ev.llm_call(ctx, clip, "x", "text", ev.JUDGE_MODEL, "sys", [{"text": "t"}], 100)
    assert run.error is None
    assert len(bedrock.calls) == 1
    assert run.cost_usd == ctx.spend.total_usd > 0


def test_a_timeout_is_not_repeated_because_it_may_have_been_billed(tmp_path: Path) -> None:
    clip = BY_ID["audio-only-claim"]
    bedrock = FakeBedrock([])
    bedrock.error = client_error("ModelTimeoutException")
    ctx = context(tmp_path, clip, bedrock)
    run = ev.llm_call(ctx, clip, "x", "text", ev.JUDGE_MODEL, "sys", [{"text": "t"}], 100)
    assert run.error is not None
    assert len(bedrock.calls) == 1


def test_an_answer_that_fails_verification_is_asked_for_once_more(tmp_path: Path) -> None:
    clip = BY_ID["audio-only-claim"]
    bedrock = FakeBedrock(["not json", answer({"REC-01": "PASS", "REC-02": "PASS"})])
    ctx = context(tmp_path, clip, bedrock)
    run = ev.llm_call(ctx, clip, "x", "text", ev.JUDGE_MODEL, "sys", [{"text": "t"}], 100)
    assert not run.invalid
    assert len(bedrock.calls) == 2
    assert run.cost_usd == ctx.spend.total_usd
    assert any("text: invalid answer: MALFORMED" in note for note in run.notes)


def test_two_invalid_answers_in_a_row_leave_the_call_invalid(tmp_path: Path) -> None:
    clip = BY_ID["audio-only-claim"]
    bedrock = FakeBedrock(["not json"])
    ctx = context(tmp_path, clip, bedrock)
    run = ev.llm_call(ctx, clip, "x", "text", ev.JUDGE_MODEL, "sys", [{"text": "t"}], 100)
    assert run.invalid
    assert len(bedrock.calls) == 1 + ev.INVALID_ANSWER_RETRIES


# ---- review fixes: jobs are never repeated, phantom spend, upload on 403, one codec check -----


def test_a_job_is_not_repeated_when_its_connection_drops(tmp_path: Path) -> None:
    clip = BY_ID["clean-15s"]
    ctx = context(tmp_path, clip, FakeBedrock([]))
    calls: list[int] = []

    def start() -> int:
        calls.append(1)
        raise aws.CallError("EndpointConnectionError")

    with pytest.raises(aws.CallError, match="EndpointConnectionError"):
        ctx.paid(Decimal("0.5"), start, lambda _: Decimal(0), job=True)
    assert len(calls) == 1


class FakeRekognition:
    """Starts jobs, then fails the second start the way a dropped connection would."""

    def __init__(self, fail_first: bool = False, fail_second: bool = False) -> None:
        self.fail_first, self.fail_second = fail_first, fail_second
        self.started: list[str] = []

    def start_segment_detection(self, **kwargs: Any) -> dict[str, Any]:
        if self.fail_first:
            raise client_error("AccessDeniedException")
        self.started.append("segment")
        return {"JobId": "job-1"}

    def start_text_detection(self, **kwargs: Any) -> dict[str, Any]:
        if self.fail_second:
            raise EndpointConnectionError(endpoint_url="https://x")
        self.started.append("text")
        return {"JobId": "job-2"}


def test_a_start_refused_by_the_service_is_not_billed_but_a_started_job_is() -> None:
    denied = FakeRekognition(fail_first=True)
    with pytest.raises(aws.CallError, match="AccessDeniedException") as refused:
        aws.rekognition_video(denied, "b", "k.mp4")
    assert not isinstance(refused.value, aws.JobStartedError)
    half = FakeRekognition(fail_second=True)
    with pytest.raises(aws.JobStartedError, match="EndpointConnectionError"):
        aws.rekognition_video(half, "b", "k.mp4")
    assert half.started == ["segment"]


def test_a_missing_key_that_answers_403_is_uploaded_not_fatal(tmp_path: Path) -> None:
    uploads: list[str] = []

    class S3:
        def head_object(self, **kwargs: Any) -> None:
            raise client_error("403")

        def upload_file(self, **kwargs: Any) -> None:
            uploads.append(kwargs["Key"])

    aws.ensure_uploaded(S3(), "bucket", "eval/a.mp4", tmp_path / "a.mp4")
    assert uploads == ["eval/a.mp4"]


def test_any_other_head_error_stops_the_upload(tmp_path: Path) -> None:
    class S3:
        def head_object(self, **kwargs: Any) -> None:
            raise client_error("InternalError")

    with pytest.raises(aws.CallError, match="InternalError"):
        aws.ensure_uploaded(S3(), "bucket", "eval/a.mp4", tmp_path / "a.mp4")


def test_the_codec_check_applies_to_every_option_before_any_paid_call(tmp_path: Path) -> None:
    clip = BY_ID["unsupported-codec"]
    (tmp_path / clip.file).write_bytes(b"mov")
    bedrock = FakeBedrock([answer({"REC-01": "PASS", "REC-02": "PASS"})])
    ctx = context(tmp_path, clip, bedrock, video_codec="prores")
    runs = ev.run_options(ctx, ["C2-nova-pro", "C3-nova-lite", "C1-pegasus"], [clip], workers=1)
    assert all(r[0].refused for r in runs.values())
    assert bedrock.calls == []
    assert ctx.spend.total_usd == 0


def test_the_pages_already_paid_stay_in_the_cost_of_a_failed_ocr_run(tmp_path: Path) -> None:
    clip = BY_ID["audio-only-claim"]
    bedrock = FakeBedrock([])
    ctx = context(tmp_path, clip, bedrock)
    textract = ctx.clients["textract"]
    real = textract.detect_document_text
    answers = iter([True, False])

    def second_fails(**kwargs: Any) -> dict[str, Any]:
        if next(answers):
            reply: dict[str, Any] = real(**kwargs)
            return reply
        raise client_error("ThrottlingException")

    textract.detect_document_text = second_fails
    with_transcript(ctx, clip)
    run = ev.run_a(ctx, clip)
    assert run.error is not None
    assert run.cost_usd == PRICES.textract_usd_per_page == ctx.spend.total_usd


# ---- review fixes: possible billing, no frames, quotes checked against what the judge saw -----


@pytest.mark.parametrize("code", ["ReadTimeoutError", "ConnectionClosedError"])
def test_a_failure_after_the_service_may_have_taken_the_request_stays_booked_and_is_not_repeated(
    tmp_path: Path, code: str
) -> None:
    clip = BY_ID["clean-15s"]
    ctx = context(tmp_path, clip, FakeBedrock([]))
    calls: list[int] = []

    def send() -> int:
        calls.append(1)
        raise aws.CallError(code)

    with pytest.raises(aws.CallError, match=code):
        ctx.paid(Decimal("0.5"), send, lambda _: Decimal(0))
    assert len(calls) == 1
    assert (ctx.spend.total_usd, ctx.spend.reserved_usd) == (Decimal("0.5"), Decimal(0))


def test_a_clip_without_frames_cannot_pass_any_rule(tmp_path: Path) -> None:
    clip = BY_ID["audio-only-claim"]
    bedrock = FakeBedrock([answer({"REC-01": "PASS", "REC-02": "PASS"})])
    ctx = context(tmp_path, clip, bedrock, frame_ms=[], selection_a_ms=[])
    with_transcript(ctx, clip)
    run = ev.run_a(ctx, clip)
    assert {f.result for f in run.rules.values()} == {UNABLE}
    assert "no frames to examine" in run.notes


def test_a_vision_quote_must_be_in_the_text_the_judge_was_given_not_in_the_labels(
    tmp_path: Path,
) -> None:
    clip = BY_ID["brief-forbidden-overlay"]
    spoken = clip.overlays[0].text  # labelled copy, but absent from the timeline given below
    finding = {"excerpt": spoken, "start_ms": 0, "end_ms": 100, "where": "overlay"}
    bedrock = FakeBedrock([answer({"REC-01": "FAIL", "REC-02": "PASS"}, {"REC-01": [finding]})])
    ctx = context(tmp_path, clip, bedrock)
    runs = ev.vision_calls(ctx, clip, "A", [0], "user", "[0 ms] ON-SCREEN: something else")
    assert runs[0].invalid


def test_an_unknown_clip_id_stops_the_run_before_anything_is_spent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("sys.argv", ["eval_video", "--dry-run", "--clips", "cleen-15s"])
    with pytest.raises(SystemExit, match="unknown clip id"):
        ev.main()


def test_pegasus_with_a_transcript_gets_the_speech_and_a_failed_one_cannot_pass(
    tmp_path: Path,
) -> None:
    clip = BY_ID["audio-only-claim"]
    (tmp_path / clip.file).write_bytes(b"x")
    ctx = context(tmp_path, clip, FakeBedrock([]))
    body = json.dumps(
        {"message": answer({"REC-01": "PASS", "REC-02": "PASS"}), "finishReason": "stop"}
    ).encode()

    class Body:
        def read(self) -> bytes:
            return body

    class Pegasus:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        def invoke_model(self, **kwargs: Any) -> dict[str, Any]:
            self.calls.append(kwargs)
            return {"body": Body()}

    client = Pegasus()
    ctx.clients["bedrock-runtime"] = client
    with_transcript(ctx, clip)
    run = ev.run_pegasus_hybrid(ctx, clip)
    assert "SPEECH" in json.loads(client.calls[0]["body"])["inputPrompt"]
    assert {f.result for f in run.rules.values()} == {PASS}
    ctx.transcripts[("transcribe", clip.id)] = TranscriptRun("transcribe", clip.id, error="X")
    failed = ev.run_pegasus_hybrid(ctx, clip)
    assert {f.result for f in failed.rules.values()} == {UNABLE}


def test_the_haiku_arm_runs_option_a_with_haiku_as_the_judge(tmp_path: Path) -> None:
    clip = BY_ID["audio-only-claim"]
    bedrock = FakeBedrock([answer({"REC-01": "PASS", "REC-02": "PASS"})])
    ctx = context(tmp_path, clip, bedrock)
    with_transcript(ctx, clip)
    run = ev.run_haiku_frames(ctx, clip)
    haiku = PRICES.models[ev.HAIKU_KEY]
    assert run.option == "C4-haiku-frames"
    assert {call["modelId"] for call in bedrock.calls} == {haiku.model_id}
    # The shared context still judges option A with its own model.
    assert ctx.judge_key == ev.JUDGE_MODEL


@pytest.mark.parametrize("option", sorted(ev.FRAME_JUDGE_KEYS))
def test_each_frame_judge_arm_calls_its_own_priced_model(tmp_path: Path, option: str) -> None:
    clip = BY_ID["audio-only-claim"]
    bedrock = FakeBedrock([answer({"REC-01": "PASS", "REC-02": "PASS"})])
    ctx = context(tmp_path, clip, bedrock)
    with_transcript(ctx, clip)
    run = ev.OPTION_RUNNERS[option](ctx, clip)
    entry = PRICES.models[ev.FRAME_JUDGE_KEYS[option]]
    assert run.option == option
    assert {call["modelId"] for call in bedrock.calls} == {entry.model_id}
    # A priced model whose id is not checked yet says so in the id, so a run fails loudly.
    assert entry.model_id.startswith("UNVERIFIED:") or "." in entry.model_id
    assert ev.expected_usd(option, [clip], PRICES, None) > 0
