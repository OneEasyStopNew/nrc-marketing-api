"""SIMULATED video judge and transcriber for local runs and tests. Make no network calls.

Local and demo only (Settings refuse VIDEO_VALIDATION_MODE=simulator elsewhere). They prove the
plumbing, never judging quality: the judge watches nothing and says PASS with the explanation
"SIMULATED", so a run that used them must never count as evidence. It is recognisable by the model
and engine strings, which start with "simulator:". The OCR simulator is SimulatedOcr (ocr.py).
"""

import json
from decimal import Decimal
from typing import Final

from app.services.providers.video import (
    SIMULATED_TRANSCRIBE_ENGINE_VERSION,
    SIMULATED_VIDEO_JUDGE_MODEL_ID,
    BeforeCall,
    CostKind,
    JudgePrompt,
    TimedWord,
    Transcript,
    VideoJudgeReply,
    VideoLocation,
)

SIMULATED_EXPLANATION: Final = "SIMULATED"
SIMULATED_TRANSCRIPT_TEXT: Final = "SIMULATED transcript: no speech was recognised."
# Each simulated word is shown this long, one after the other.
_WORD_STEP_MS: Final = 400
_WORD_SHOWN_MS: Final = 300


class SimulatedVideoJudge:
    is_simulated = True
    model_id = SIMULATED_VIDEO_JUDGE_MODEL_ID

    def __repr__(self) -> str:
        return "SimulatedVideoJudge()"

    def estimate_cost_usd(self, *, duration_ms: int, max_output_tokens: int) -> Decimal:
        return Decimal(0)

    async def judge(
        self, video: VideoLocation, prompt: JudgePrompt, *, duration_ms: int
    ) -> VideoJudgeReply:
        # Not a verdict: it looks at nothing. Every rule asked about gets the same labelled PASS.
        answer = {
            "results": [
                {
                    "rule_id": rule_id,
                    "result": "PASS",
                    "explanation": SIMULATED_EXPLANATION,
                    "evidence_node_keys": [],
                    "findings": [],
                }
                for rule_id in prompt.rule_ids
            ],
            "not_assessed": [],
        }
        return VideoJudgeReply(
            raw=json.dumps(answer),
            stop_reason="end_turn",
            model_id=self.model_id,
            attempts=1,
            latency_ms=0,
            cost_usd=Decimal(0),
            cost_kind=CostKind.SIMULATED,
            estimated_output_tokens=0,
            is_simulated=True,
        )


class SimulatedTranscriber:
    is_simulated = True
    engine_version = SIMULATED_TRANSCRIBE_ENGINE_VERSION

    def __repr__(self) -> str:
        return "SimulatedTranscriber()"

    async def transcribe(
        self, media: VideoLocation, job_token: str, *, on_wait: BeforeCall | None = None
    ) -> Transcript:
        if on_wait is not None:
            # One "poll", so a local run exercises the lease renewal a real wait needs.
            await on_wait()
        words = tuple(
            TimedWord(part, index * _WORD_STEP_MS, index * _WORD_STEP_MS + _WORD_SHOWN_MS)
            for index, part in enumerate(SIMULATED_TRANSCRIPT_TEXT.split())
        )
        return Transcript(
            text=SIMULATED_TRANSCRIPT_TEXT,
            languages=frozenset({"en"}),
            words=words,
            engine_version=self.engine_version,
            latency_ms=0,
            # Labelled simulated, so no language check runs; the words count as sure.
            word_confidences=tuple(1.0 for _ in words),
        )

    async def identify_languages(
        self, media: VideoLocation, job_token: str, *, on_wait: BeforeCall | None = None
    ) -> frozenset[str]:
        return frozenset({"en"})
