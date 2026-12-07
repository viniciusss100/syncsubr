#!/usr/bin/env python3
"""Align a subtitle against another subtitle (e.g. an embedded track).

Uses the same speech-activity representation and statistical gating as the
FFmpeg/ffsubsync aligner, but the reference comes from a subtitle file instead
of an audio stream. This is fast and works well for releases whose external
subtitles are from a slightly different cut.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from argparse import Namespace

import numpy as np

logging.basicConfig(stream=sys.stderr, level=logging.WARNING)
for _name in ("ffsubsync", "ffsubsync.ffsubsync", "ffsubsync.speech_transformers"):
    logging.getLogger(_name).setLevel(logging.ERROR)

from ffsubsync.speech_transformers import make_subtitle_speech_pipeline

try:
    from .aligner import _evaluate
except ImportError:  # executed directly as `python app/subalign.py`
    from aligner import _evaluate


def _speech(path: str) -> np.ndarray:
    pipeline = make_subtitle_speech_pipeline(fmt="srt", encoding="utf-8", scale_factor=1.0)
    return np.asarray(pipeline.fit_transform(path), dtype=np.float32)


def main() -> int:
    parser = argparse.ArgumentParser(description="Align subtitle against a reference subtitle.")
    parser.add_argument("--reference-subtitle", required=True)
    parser.add_argument("--subtitle", required=True)
    parser.add_argument("--max-offset", type=float, default=120.0)
    parser.add_argument("--min-zscore", type=float, default=4.2)
    parser.add_argument("--min-peak-ratio", type=float, default=1.55)
    parser.add_argument("--min-score", type=float, default=400.0)
    parser.add_argument("--min-speech-seconds", type=float, default=10.0)
    args = parser.parse_args()

    try:
        reference = _speech(args.reference_subtitle)
        target = _speech(args.subtitle)
        speech_seconds = float(np.sum(reference > 0.5)) / 100.0
        if len(reference) == 0 or speech_seconds < args.min_speech_seconds:
            result = {
                "ok": False,
                "reason": "insufficient-reference-speech",
                "speechSeconds": round(speech_seconds, 2),
                "method": "embedded-subtitles",
            }
        else:
            evaluate_args = Namespace(
                subtitle=args.subtitle,
                max_offset=args.max_offset,
                min_zscore=args.min_zscore,
                min_peak_ratio=args.min_peak_ratio,
                min_score=args.min_score,
                min_speech_seconds=args.min_speech_seconds,
            )
            result = _evaluate(reference, target, "embedded-subtitles", False, evaluate_args)
    except Exception as exc:
        result = {"ok": False, "reason": "embedded-aligner-failed", "detail": str(exc)[:400]}

    sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
