#!/usr/bin/env python3
"""
Fast, progressive subtitle-to-media alignment worker powered by ffsubsync.

Key design choices:
- Streams audio directly from FFmpeg in 1-second chunks with non-blocking
  stall detection and a wall-clock budget, so it never hangs waiting for
  gigabytes of a live HTTP(S) stream to buffer.
- Checks alignment progressively at 120s / 180s / 240s / 300s / ... and stops
  FFmpeg the instant a rock-solid match is found (typically 0.5-2s on local or
  already-buffered media).
- Uses zero-mean, overlap-normalized FFT cross-correlation with both peak
  Z-score and peak-to-second-peak ratio gating, eliminating silence-on-silence
  bias and positive/negative offset asymmetry on partial streams.
- Caches extracted reference speech vectors (.npz) in SyncSubs's own cache
  directory so switching subtitle tracks on the same video aligns in < 0.3s.
- Checks standard framerate ratios (23.976 / 24 / 25 fps) on the in-memory
  speech vector at zero extra audio-decoding cost to warn about FPS drift.
- Emits a single structured JSON payload on stdout.
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

# Keep stdout strictly reserved for JSON output.
logging.basicConfig(stream=sys.stderr, level=logging.WARNING)
for _name in ("ffsubsync", "ffsubsync.ffsubsync", "ffsubsync.speech_transformers"):
    logging.getLogger(_name).setLevel(logging.ERROR)

from ffsubsync.constants import FRAMERATE_RATIOS, SAMPLE_RATE, is_remote_url
from ffsubsync.ffmpeg_utils import ffmpeg_bin_path, subprocess_args
from ffsubsync.speech_transformers import (
    VideoSpeechTransformer,
    _make_webrtcvad_detector,
    make_subtitle_speech_pipeline,
)

FRAME_RATE = 48000
BYTES_PER_SAMPLE = 2
FRAME_BYTES = BYTES_PER_SAMPLE * FRAME_RATE // SAMPLE_RATE  # 960 bytes = 10ms
CHUNK_BYTES = FRAME_BYTES * SAMPLE_RATE  # 96,000 bytes = 1.0s of audio
EARLY_CHECKPOINTS_S = (120.0, 180.0, 240.0, 300.0, 420.0, 540.0)


def _atomic_save_npz(path: str, **arrays: Any) -> None:
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".speech-", suffix=".npz", dir=parent)
    os.close(fd)
    try:
        np.savez_compressed(tmp_path, **arrays)
        os.replace(tmp_path, path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def _load_cached_speech(
    cache_path: Optional[str], min_speech_seconds: float
) -> Optional[Tuple[np.ndarray, str]]:
    if not cache_path or not os.path.isfile(cache_path):
        return None
    try:
        with np.load(cache_path, allow_pickle=False) as data:
            speech = np.asarray(data["speech"], dtype=np.float32)
            method = str(data["method"].item()) if "method" in data else "cached"
        speech_seconds = float(np.sum(speech > 0.5)) / float(SAMPLE_RATE)
        if len(speech) > 0 and speech_seconds >= min_speech_seconds:
            return speech, f"{method}:cached"
    except Exception:
        return None
    return None


def _terminate_process(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=1.5)
    except Exception:
        try:
            proc.kill()
            proc.wait(timeout=1.5)
        except Exception:
            pass


def _correlate_offset(
    ref_speech: np.ndarray,
    sub_speech: np.ndarray,
    max_offset_samples: int,
) -> Tuple[float, int, float, float]:
    """Zero-mean, overlap-normalized FFT cross-correlation.

    Returns (raw_score, best_offset_samples, peak_zscore, peak_ratio) using the
    exact same offset sign convention as ffsubsync.aligners.FFTAligner.
    """
    ref_raw = np.asarray(ref_speech, dtype=np.float64)
    sub_raw = np.asarray(sub_speech, dtype=np.float64)

    if len(ref_raw) == 0 or len(sub_raw) == 0:
        return 0.0, 0, 0.0, 1.0

    # Trim subtitle vector to the reachable window of the reference prefix.
    max_sub_len = len(ref_raw) + max_offset_samples + 2 * SAMPLE_RATE
    if len(sub_raw) > max_sub_len:
        sub_raw = sub_raw[:max_sub_len]

    if float(np.std(ref_raw)) < 1e-6 or float(np.std(sub_raw)) < 1e-6:
        return 0.0, 0, 0.0, 1.0

    ref = ref_raw - float(np.mean(ref_raw))
    sub = sub_raw - float(np.mean(sub_raw))

    total_bits = math.log(len(sub) + len(ref), 2)
    total_length = int(2 ** math.ceil(total_bits))
    extra_zeros = total_length - len(sub) - len(ref)

    sub_padded = np.concatenate((np.zeros(extra_zeros + len(ref), dtype=np.float64), sub))
    ref_padded = np.flip(
        np.concatenate((ref, np.zeros(len(sub) + extra_zeros, dtype=np.float64))), 0
    )

    convolve = np.fft.irfft(
        np.fft.rfft(sub_padded) * np.fft.rfft(ref_padded),
        n=total_length,
    )

    center = len(convolve) - 1 - len(sub)
    lo = max(0, center - max_offset_samples)
    hi = min(len(convolve), center + max_offset_samples + 1)
    if hi <= lo:
        return 0.0, 0, 0.0, 1.0

    offs = center - np.arange(lo, hi, dtype=np.int64)
    overlap = np.minimum(len(ref), len(sub) + offs) - np.maximum(0, offs)
    min_overlap = min(len(ref), max(30 * SAMPLE_RATE, int(0.40 * len(ref))))
    valid = overlap >= min_overlap
    if not np.any(valid):
        return 0.0, 0, 0.0, 1.0

    window_raw = convolve[lo:hi]
    # Normalize by sqrt(overlap) so background variance is uniform across lags.
    window_norm = np.where(valid, window_raw / np.sqrt(np.maximum(overlap, 1.0)), -1e18)

    rel_best = int(np.argmax(window_norm))
    best_offset_samples = int(offs[rel_best])
    best_raw_score = float(window_raw[rel_best])
    best_norm = float(window_norm[rel_best])

    guard = int(2.5 * SAMPLE_RATE)
    bg_mask = valid.copy()
    bg_mask[max(0, rel_best - guard) : min(len(window_norm), rel_best + guard + 1)] = False
    bg = window_norm[bg_mask]

    if len(bg) >= 20:
        std = float(np.std(bg))
        mean = float(np.mean(bg))
        z_score = (best_norm - mean) / std if std > 1e-6 else 0.0
        second_peak = float(np.max(bg))
        if best_norm > 0 and second_peak > 0:
            peak_ratio = best_norm / second_peak
        elif best_norm > 0:
            peak_ratio = 10.0
        else:
            peak_ratio = 0.0
    else:
        z_score = 0.0
        peak_ratio = 1.0

    return best_raw_score, best_offset_samples, float(z_score), float(peak_ratio)


def _extract_embedded_subtitles(
    reference: str,
    ffmpeg_path: Optional[str],
    min_speech_seconds: float,
) -> Optional[Tuple[np.ndarray, str]]:
    if is_remote_url(reference):
        return None
    try:
        sub_ref = VideoSpeechTransformer(
            vad="subs_then_webrtc",
            sample_rate=SAMPLE_RATE,
            frame_rate=FRAME_RATE,
            non_speech_label=0.0,
            ffmpeg_path=ffmpeg_path,
            ref_stream=None,
            vlc_mode=False,
        )
        sub_ref.try_fit_using_embedded_subs(reference)
        speech = np.asarray(sub_ref.transform(), dtype=np.float32)
        speech_seconds = float(np.sum(speech > 0.5)) / float(SAMPLE_RATE)
        if len(speech) > 0 and speech_seconds >= min_speech_seconds:
            return speech, "embedded-subtitles"
    except Exception:
        return None
    return None


def _http_headers_option(headers: Optional[Dict[str, str]]) -> List[str]:
    if not headers:
        return []
    allowed = {
        "authorization",
        "cookie",
        "referer",
        "user-agent",
        "origin",
        "accept",
        "accept-language",
    }
    lines: List[str] = []
    user_agent = ""
    for key, value in headers.items():
        name = str(key).strip()
        text = str(value).replace("\r", "").replace("\n", "").strip()
        if not name or not text:
            continue
        lowered = name.lower()
        if lowered not in allowed and not lowered.startswith("x-"):
            continue
        if lowered == "user-agent":
            user_agent = text
        lines.append(f"{name}: {text}")
    options: List[str] = []
    if user_agent:
        options.extend(["-user_agent", user_agent])
    if lines:
        options.extend(["-headers", "\r\n".join(lines) + "\r\n"])
    return options


def _stream_reference_audio(
    reference: str,
    audio_stream: Optional[str],
    ffmpeg_path: Optional[str],
    sub_speech: np.ndarray,
    max_duration: float,
    max_offset_samples: int,
    max_offset_seconds: float,
    min_score: float,
    min_zscore: float,
    min_peak_ratio: float,
    min_speech_seconds: float,
    wall_budget_seconds: float,
    stall_timeout_seconds: float,
    headers: Optional[Dict[str, str]] = None,
) -> Tuple[np.ndarray, str, bool]:
    """Stream mono PCM from FFmpeg with stall detection and progressive early-stop.

    Returns (ref_speech, method, partial).
    `partial` is True if reading stopped early due to HTTP stall or wall-clock
    budget before reaching EOF / max_duration (and without an early-stop match).
    """
    ref_stream = audio_stream or None
    if ref_stream and not ref_stream.startswith("0:"):
        ref_stream = f"0:{ref_stream}"

    ffmpeg_bin = ffmpeg_bin_path("ffmpeg", False, ffmpeg_resources_path=ffmpeg_path)
    cmd = [
        ffmpeg_bin,
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
    ]
    if is_remote_url(reference):
        # Prevent FFmpeg from issuing HTTP Range seeks to the tail of a partially
        # buffered multi-GB container (e.g. MKV Cues / MP4 moov at EOF), which
        # would stall before decoding a single byte of audio.
        cmd.extend(["-seekable", "0"])
        cmd.extend(_http_headers_option(headers))
        cmd.extend(["-rw_timeout", "15000000"])
        cmd.extend(["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "2"])
    cmd.extend(
        [
            "-i",
            reference,
            "-vn",
            "-sn",
            "-dn",
        ]
    )
    if max_duration and max_duration > 0:
        cmd.extend(["-t", f"{max_duration:.2f}"])
    if ref_stream:
        cmd.extend(["-map", ref_stream])
    cmd.extend(
        [
            "-f",
            "s16le",
            "-ac",
            "1",
            "-acodec",
            "pcm_s16le",
            "-af",
            "aresample=async=1",
            "-ar",
            str(FRAME_RATE),
            "-",
        ]
    )

    detector = _make_webrtcvad_detector(SAMPLE_RATE, FRAME_RATE, 0.0)
    proc = subprocess.Popen(cmd, **subprocess_args(include_stdout=True))
    chunk_queue: "queue.Queue[Optional[bytes]]" = queue.Queue(maxsize=32)

    def _reader() -> None:
        try:
            assert proc.stdout is not None
            while True:
                data = proc.stdout.read(CHUNK_BYTES)
                if not data:
                    break
                chunk_queue.put(data)
        except Exception:
            pass
        finally:
            try:
                chunk_queue.put(None, timeout=1.0)
            except Exception:
                pass

    thread = threading.Thread(target=_reader, daemon=True)
    thread.start()

    speech_chunks: List[np.ndarray] = []
    residual = b""
    total_samples = 0
    total_speech_samples = 0.0
    checkpoint_idx = 0
    started_at = time.monotonic()
    partial = False
    early_stopped = False

    try:
        while True:
            elapsed = time.monotonic() - started_at
            remaining_wall = wall_budget_seconds - elapsed
            if remaining_wall <= 0:
                partial = True
                break

            decoded_seconds = total_samples / float(SAMPLE_RATE)
            if decoded_seconds == 0.0:
                wait_timeout = min(12.0, remaining_wall)
            elif decoded_seconds < 45.0:
                wait_timeout = min(max(stall_timeout_seconds, 5.0), remaining_wall)
            else:
                wait_timeout = min(stall_timeout_seconds, remaining_wall)

            try:
                chunk = chunk_queue.get(timeout=max(0.1, wait_timeout))
            except queue.Empty:
                partial = True
                break

            if chunk is None:
                break

            buf = residual + chunk
            usable = (len(buf) // FRAME_BYTES) * FRAME_BYTES
            residual = buf[usable:]
            if usable == 0:
                continue

            vad_out = np.asarray(
                detector(np.frombuffer(buf[:usable], dtype=np.uint8)),
                dtype=np.float32,
            )
            speech_chunks.append(vad_out)
            total_samples += len(vad_out)
            total_speech_samples += float(np.sum(vad_out > 0.5))

            decoded_seconds = total_samples / float(SAMPLE_RATE)
            speech_seconds = total_speech_samples / float(SAMPLE_RATE)

            # Progressive early-stop check at predefined duration milestones.
            while (
                checkpoint_idx < len(EARLY_CHECKPOINTS_S)
                and decoded_seconds >= EARLY_CHECKPOINTS_S[checkpoint_idx]
            ):
                checkpoint_idx += 1
                if speech_seconds < min_speech_seconds:
                    continue
                ref_so_far = np.concatenate(speech_chunks)
                score, offset_samples, z_score, peak_ratio = _correlate_offset(
                    ref_so_far, sub_speech, max_offset_samples
                )
                offset_s = offset_samples / float(SAMPLE_RATE)
                if abs(offset_s) >= max_offset_seconds - 0.1:
                    continue
                rock_solid = (
                    decoded_seconds >= 180.0
                    and score >= max(min_score, 1000.0)
                    and z_score >= max(min_zscore + 0.8, 5.0)
                    and peak_ratio >= max(min_peak_ratio + 0.25, 1.80)
                ) or (
                    decoded_seconds >= 120.0
                    and score >= max(min_score, 1000.0)
                    and z_score >= 6.5
                    and peak_ratio >= 2.10
                )
                if rock_solid:
                    early_stopped = True
                    break

            if early_stopped:
                break
    finally:
        _terminate_process(proc)
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass

    if not speech_chunks:
        return np.zeros(0, dtype=np.float32), "audio-vad", True

    return (
        np.concatenate(speech_chunks),
        "audio-vad:fast" if early_stopped else "audio-vad",
        partial and not early_stopped,
    )


def _detect_fps_drift(
    ref_speech: np.ndarray,
    subtitle_path: str,
    base_score: float,
    base_zscore: float,
    base_ratio: float,
    max_offset_samples: int,
    min_zscore: float,
    min_peak_ratio: float,
) -> Tuple[bool, float]:
    """Check whether a standard framerate conversion beats 1.0x significantly."""
    ref_duration_s = len(ref_speech) / float(SAMPLE_RATE)
    if ref_duration_s < 180.0:
        return False, 1.0

    ratios = list(FRAMERATE_RATIOS) + [1.0 / r for r in FRAMERATE_RATIOS]
    best_ratio = 1.0
    best_alt_score = base_score
    best_alt_z = base_zscore
    best_alt_ratio = base_ratio

    for ratio in ratios:
        try:
            sub_pipe = make_subtitle_speech_pipeline(
                fmt="srt",
                encoding="utf-8",
                scale_factor=float(ratio),
            )
            sub_speech = np.asarray(sub_pipe.fit_transform(subtitle_path), dtype=np.float32)
            score, _, z, peak_ratio = _correlate_offset(
                ref_speech, sub_speech, max_offset_samples
            )
            if score > best_alt_score:
                best_alt_score = score
                best_alt_z = z
                best_alt_ratio = peak_ratio
                best_ratio = float(ratio)
        except Exception:
            continue

    is_drift = (
        best_ratio != 1.0
        and best_alt_score > max(base_score * 1.25, base_score + 400.0)
        and best_alt_z >= max(min_zscore, base_zscore + 1.5)
        and best_alt_ratio >= max(min_peak_ratio, base_ratio + 0.25)
    )
    return is_drift, round(best_ratio, 5) if is_drift else 1.0


def _evaluate(
    ref_speech: np.ndarray,
    sub_speech: np.ndarray,
    method: str,
    partial: bool,
    args: argparse.Namespace,
) -> Dict[str, Any]:
    speech_seconds = float(np.sum(ref_speech > 0.5)) / float(SAMPLE_RATE)
    ref_duration_seconds = float(len(ref_speech)) / float(SAMPLE_RATE)

    if len(ref_speech) == 0 or speech_seconds < args.min_speech_seconds:
        if len(ref_speech) == 0:
            reason = "no-audio"
        elif ref_duration_seconds <= 150.0 and speech_seconds < 1.0:
            reason = "media-placeholder"
        else:
            reason = "insufficient-speech"
        return {
            "ok": False,
            "reason": reason,
            "speechSeconds": round(speech_seconds, 2),
            "refDurationSeconds": round(ref_duration_seconds, 2),
            "method": method,
            "partial": bool(partial),
        }

    max_offset_samples = int(abs(args.max_offset) * SAMPLE_RATE)
    score, offset_samples, z_score, peak_ratio = _correlate_offset(
        ref_speech, sub_speech, max_offset_samples
    )
    offset_seconds = offset_samples / float(SAMPLE_RATE)
    offset_ms = int(round(offset_seconds * 1000.0))

    if abs(offset_seconds) >= args.max_offset - 0.1:
        return {
            "ok": False,
            "reason": "offset-out-of-range",
            "score": round(score, 2),
            "zScore": round(z_score, 2),
            "peakRatio": round(peak_ratio, 2),
            "offsetMs": offset_ms,
            "speechSeconds": round(speech_seconds, 2),
            "refDurationSeconds": round(ref_duration_seconds, 2),
            "method": method,
            "partial": bool(partial),
        }

    confident = (
        score >= args.min_score
        and z_score >= args.min_zscore
        and peak_ratio >= args.min_peak_ratio
    )
    fps_drift, detected_scale = _detect_fps_drift(
        ref_speech=ref_speech,
        subtitle_path=args.subtitle,
        base_score=score,
        base_zscore=z_score,
        base_ratio=peak_ratio,
        max_offset_samples=max_offset_samples,
        min_zscore=args.min_zscore,
        min_peak_ratio=args.min_peak_ratio,
    )

    payload: Dict[str, Any] = {
        "ok": bool(confident),
        "score": round(score, 2),
        "zScore": round(z_score, 2),
        "peakRatio": round(peak_ratio, 2),
        "offsetMs": offset_ms,
        "speechSeconds": round(speech_seconds, 2),
        "refDurationSeconds": round(ref_duration_seconds, 2),
        "method": method,
        "partial": bool(partial),
        "fpsDrift": bool(fps_drift),
        "detectedScale": detected_scale,
    }
    if not confident:
        payload["reason"] = "fps-drift-mismatch" if fps_drift else "low-confidence"
    return payload


def run(args: argparse.Namespace) -> Dict[str, Any]:
    sub_pipe = make_subtitle_speech_pipeline(
        fmt="srt",
        encoding="utf-8",
        scale_factor=1.0,
    )
    sub_speech = np.asarray(sub_pipe.fit_transform(args.subtitle), dtype=np.float32)
    if len(sub_speech) == 0 or float(np.sum(sub_speech > 0.5)) < 1.0:
        return {
            "ok": False,
            "reason": "empty-subtitle-speech",
            "partial": False,
        }

    # 1. Try cached speech vector first.
    cached = _load_cached_speech(args.speech_cache, args.min_speech_seconds)
    if cached is not None:
        cached_speech, cached_method = cached
        cached_result = _evaluate(cached_speech, sub_speech, cached_method, False, args)
        cached_dur = len(cached_speech) / float(SAMPLE_RATE)
        # Reuse cache if confident, or if cache already covers a full window.
        if cached_result.get("ok") or cached_dur >= min(args.max_duration, 300.0):
            return cached_result

    # 2. Optional embedded-subtitles reference (only when explicitly enabled on local files).
    ref_speech: Optional[np.ndarray] = None
    method = "audio-vad"
    partial = False

    if args.prefer_embedded_subs:
        embedded = _extract_embedded_subtitles(
            reference=args.reference,
            ffmpeg_path=args.ffmpeg_path or None,
            min_speech_seconds=args.min_speech_seconds,
        )
        if embedded is not None:
            ref_speech, method = embedded

    # 3. Progressive streaming audio VAD.
    if ref_speech is None:
        ref_speech, method, partial = _stream_reference_audio(
            reference=args.reference,
            audio_stream=args.audio_stream or None,
            ffmpeg_path=args.ffmpeg_path or None,
            sub_speech=sub_speech,
            max_duration=args.max_duration,
            max_offset_samples=int(abs(args.max_offset) * SAMPLE_RATE),
            max_offset_seconds=args.max_offset,
            min_score=args.min_score,
            min_zscore=args.min_zscore,
            min_peak_ratio=args.min_peak_ratio,
            min_speech_seconds=args.min_speech_seconds,
            wall_budget_seconds=args.wall_budget,
            stall_timeout_seconds=args.stall_timeout,
            headers=args.headers,
        )

    result = _evaluate(ref_speech, sub_speech, method, partial, args)

    # Cache speech vector when confident or when we have a substantial non-partial span.
    speech_seconds = float(np.sum(ref_speech > 0.5)) / float(SAMPLE_RATE)
    ref_duration_s = float(len(ref_speech)) / float(SAMPLE_RATE)
    if (
        args.speech_cache
        and speech_seconds >= args.min_speech_seconds
        and (result.get("ok") or (not partial and ref_duration_s >= 240.0))
    ):
        try:
            _atomic_save_npz(
                args.speech_cache,
                speech=ref_speech.astype(np.float32),
                method=np.array(method),
            )
        except Exception:
            pass

    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="Align subtitles against media reference.")
    parser.add_argument("--reference", required=True)
    parser.add_argument("--subtitle", required=True)
    parser.add_argument("--audio-stream", default="")
    parser.add_argument("--ffmpeg-path", default="")
    parser.add_argument("--speech-cache", default="")
    parser.add_argument("--max-duration", type=float, default=600.0)
    parser.add_argument("--max-offset", type=float, default=120.0)
    parser.add_argument("--prefer-embedded-subs", action="store_true")
    parser.add_argument("--min-zscore", type=float, default=4.2)
    parser.add_argument("--min-peak-ratio", type=float, default=1.55)
    parser.add_argument("--min-score", type=float, default=400.0)
    parser.add_argument("--min-speech-seconds", type=float, default=10.0)
    parser.add_argument("--wall-budget", type=float, default=22.0)
    parser.add_argument("--stall-timeout", type=float, default=3.5)
    parser.add_argument("--headers", default="{}", help="JSON object of HTTP headers for remote media")
    args = parser.parse_args()

    try:
        parsed_headers = json.loads(args.headers or "{}")
        args.headers = parsed_headers if isinstance(parsed_headers, dict) else {}
    except Exception:
        args.headers = {}

    try:
        result = run(args)
    except Exception as exc:
        result = {
            "ok": False,
            "reason": "aligner-failed",
            "detail": str(exc),
        }

    sys.stdout.write(json.dumps(result) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
