"""Prepare the evaluation clips for the options that need frames or audio files (NRC-9).

Runs in the Docker image of docker/video-eval.Dockerfile (ffmpeg is not on the laptop), from the
repo root, after scripts.video_eval_fixtures wrote the clips:

    docker run --rm -v "$PWD":/work -w /work nrc-video-eval \
        python -m scripts.video_eval_prepare scripts/data/video_eval/clips \
        scripts/data/video_eval/prep

Per clip it writes <prep>/<clip id>/:
- pool/<n>.jpg: every decoded frame, with its real presentation time in index.json (so a variable
  frame rate clip keeps the original timebase),
- audio.wav: 16 kHz mono (absent when the clip has no audio or the audio does not decode),
- index.json: codec, whether audio exists and decodes, frame times, scene cuts and the frames the
  baseline (option A) would send: scene changes, a fixed interval, and denser frames around cuts.
Nothing here calls AWS.
"""

import argparse
import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Final

from pydantic import BaseModel, ConfigDict

from scripts.video_eval_fixtures import DATA_DIR, DEFAULT_CLIPS_DIR, LABELS_FILE, LabelFile

DEFAULT_PREP_DIR: Final = DATA_DIR / "prep"
# ffmpeg scene score above which two frames count as a cut (0 to 1). The synthetic scenes differ
# little (their real cuts score 0.03 to 0.17), so the usual 0.3 finds none; real footage needs
# its own tuning, which is a finding of the evaluation, not a settled value.
SCENE_THRESHOLD: Final = 0.03
# Fixed sampling between cuts, and the denser frames either side of a cut or text change.
INTERVAL_MS: Final = 2000
AROUND_CUT_MS: Final = 250
# Most frames the baseline sends to the vision model for one clip (one Converse call).
MAX_SELECTED_FRAMES: Final = 20
JPEG_QUALITY: Final = "5"
AUDIO_RATE: Final = "16000"
_PTS_TIME: Final = re.compile(r"pts_time:(-?[0-9.]+)")
MS: Final = 1000


class Probe(BaseModel):
    model_config = ConfigDict(extra="ignore")
    codec_name: str | None = None


class ProbeStreams(BaseModel):
    model_config = ConfigDict(extra="ignore")
    streams: list[Probe] = []


class ClipIndex(BaseModel):
    model_config = ConfigDict(extra="forbid")
    video_codec: str
    has_audio: bool
    audio_decodes: bool
    frame_ms: list[int]
    scene_cuts_ms: list[int]
    selection_a_ms: list[int]


def times_from_showinfo(log: str) -> list[int]:
    """Presentation times in ms, in output order, from ffmpeg's showinfo lines."""
    return [round(float(m.group(1)) * MS) for m in _PTS_TIME.finditer(log)]


def select_frames(
    frame_ms: list[int],
    cuts_ms: list[int],
    *,
    interval_ms: int = INTERVAL_MS,
    around_ms: int = AROUND_CUT_MS,
    limit: int = MAX_SELECTED_FRAMES,
) -> list[int]:
    """Frame times the baseline samples: the first frame, one every interval_ms, each cut's frame
    and one either side of it. When there are more than limit, the cut frames are kept first and
    the interval frames thinned evenly, so a cut is never dropped to keep an interval."""
    if not frame_ms:
        return []

    def nearest(target: int) -> int:
        return min(frame_ms, key=lambda t: abs(t - target))

    wanted_cuts = {nearest(c + d) for c in cuts_ms for d in (-around_ms, 0, around_ms)}
    interval = {nearest(t) for t in range(0, frame_ms[-1] + 1, interval_ms)}
    cuts = sorted(wanted_cuts)
    if len(cuts) >= limit:
        return cuts[:limit]
    rest = sorted(interval - wanted_cuts)
    room = limit - len(cuts)
    if len(rest) > room:
        step = len(rest) / room
        rest = [rest[int(i * step)] for i in range(room)]
    return sorted(set(cuts) | set(rest))


def _tool(name: str) -> str:
    path = shutil.which(name)
    if path is None:
        raise RuntimeError(f"{name} is not installed (run this in the video-eval Docker image)")
    return path


def _ffmpeg(args: list[str]) -> str:
    # Arguments are constants and the case list, never outside input.
    done = subprocess.run(  # noqa: S603
        [_tool("ffmpeg"), "-hide_banner", "-nostdin", *args], capture_output=True, check=False
    )
    log = done.stderr.decode(errors="replace")
    return log if done.returncode == 0 else f"FAILED\n{log}"


def _streams(path: Path, selector: str) -> list[Probe]:
    out = subprocess.run(  # noqa: S603
        [
            _tool("ffprobe"),
            *("-v", "error", "-select_streams", selector, "-of", "json"),
            *("-show_entries", "stream=codec_name", str(path)),
        ],
        capture_output=True,
        check=True,
    ).stdout
    return ProbeStreams.model_validate_json(out).streams


def probe_codec(path: Path) -> str:
    streams = _streams(path, "v:0")
    return (streams[0].codec_name or "unknown") if streams else "unknown"


def has_audio_stream(path: Path) -> bool:
    return bool(_streams(path, "a:0"))


def prepare_clip(clip_path: Path, target: Path) -> ClipIndex:
    pool = target / "pool"
    shutil.rmtree(target, ignore_errors=True)
    pool.mkdir(parents=True)
    frame_log = _ffmpeg(
        [
            "-i",
            str(clip_path),
            "-fps_mode",
            "passthrough",
            "-q:v",
            JPEG_QUALITY,
            "-vf",
            "showinfo",
            str(pool / "%05d.jpg"),
        ]
    )
    frame_ms = times_from_showinfo(frame_log)
    cut_log = _ffmpeg(
        [
            "-i",
            str(clip_path),
            "-fps_mode",
            "passthrough",
            "-vf",
            f"select='gt(scene,{SCENE_THRESHOLD})',showinfo",
            "-f",
            "null",
            "-",
        ]
    )
    cuts = times_from_showinfo(cut_log)
    audio = _ffmpeg(
        # -xerror makes any decoding error a non-zero exit, so the exit code is the verdict
        # (not words in the log).
        [
            *("-xerror", "-i", str(clip_path), "-vn", "-ac", "1"),
            *("-ar", AUDIO_RATE, str(target / "audio.wav")),
        ]
    )
    has_audio = has_audio_stream(clip_path)
    decodes = has_audio and not audio.startswith("FAILED")
    if not decodes:
        (target / "audio.wav").unlink(missing_ok=True)
    index = ClipIndex(
        video_codec=probe_codec(clip_path),
        has_audio=has_audio,
        audio_decodes=decodes,
        frame_ms=frame_ms,
        scene_cuts_ms=cuts,
        selection_a_ms=select_frames(frame_ms, cuts),
    )
    (target / "index.json").write_text(index.model_dump_json(indent=1), encoding="utf-8")
    return index


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("clips", nargs="?", type=Path, default=DEFAULT_CLIPS_DIR)
    parser.add_argument("prep", nargs="?", type=Path, default=DEFAULT_PREP_DIR)
    parser.add_argument("--labels", type=Path, default=LABELS_FILE)
    args = parser.parse_args()
    labels = LabelFile.model_validate_json(args.labels.read_text(encoding="utf-8"))
    for clip in labels.clips:
        index = prepare_clip(args.clips / clip.file, args.prep / clip.id)
        audio = "decodes" if index.audio_decodes else ("broken" if index.has_audio else "none")
        print(
            f"{clip.id}: codec={index.video_codec} frames={len(index.frame_ms)} "
            f"cuts={len(index.scene_cuts_ms)} selected={len(index.selection_a_ms)} audio={audio}"
        )
    print(json.dumps({"prepared": len(labels.clips)}))


if __name__ == "__main__":
    main()
