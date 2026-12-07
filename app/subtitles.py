"""Subtitle decoding, normalization and timing helpers."""

from __future__ import annotations

import html
import re
import warnings
from typing import Tuple

import pysubs2

# Patterns for non-dialogue cues (translator credits, SDH sound-only tags, music
# notes) stripped only from the temporary copy passed to the aligner.
NOISE_ONLY_RE = re.compile(
    "|".join(
        [
            r"^\s*(?:\[[^\]]+\]|\([^)]+\)|♪[^♪]*♪|♫[^♫]*♫)\s*$",
            r"(?:https?://|www\.)\S+",
            r"\b(?:opensubtitles|subscene|addic7ed|synced\s+and\s+corrected|sync\s+by|legendas\s+por|traduzido\s+por)\b",
        ]
    ),
    re.IGNORECASE,
)

_CUE_RE = re.compile(
    r"(?:^|\r?\n)((?:\d+:)?\d{2}:\d{2}[.,]\d{3})[ \t]+-->[ \t]+((?:\d+:)?\d{2}:\d{2}[.,]\d{3})[^\r\n]*\r?\n([\s\S]*?)(?=\r?\n[ \t]*\r?\n|$)"
)


class SubtitleError(ValueError):
    """Raised when a subtitle payload cannot be interpreted."""


def decode_subtitle_bytes(data: bytes) -> str:
    if not data:
        raise SubtitleError("empty-subtitle")
    for encoding in ("utf-8-sig", "utf-16", "cp1252", "latin-1"):
        try:
            text = data.decode(encoding)
            if "\x00" not in text:
                return text
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("utf-8", errors="replace")


def _format_timestamp(timestamp: str) -> str:
    return ("00:" if len(timestamp.split(":")) == 2 else "") + timestamp.replace(".", ",")


def _regex_to_srt(text: str) -> str:
    cues = list(_CUE_RE.finditer(text))
    if not cues:
        raise SubtitleError("subtitle-format-unsupported")
    blocks = []
    for index, match in enumerate(cues, start=1):
        body = match.group(3).strip()
        if not body:
            continue
        blocks.append(
            f"{index}\n{_format_timestamp(match.group(1))} --> {_format_timestamp(match.group(2))}\n{body}\n\n"
        )
    if not blocks:
        raise SubtitleError("subtitle-has-no-cues")
    return "".join(blocks)


def _pysubs_to_srt(subs: pysubs2.SSAFile) -> str:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return subs.to_string("srt")


def normalize_to_srt(text: str) -> str:
    """Return SRT text without changing cue timings."""
    if not text or not text.strip():
        raise SubtitleError("empty-subtitle")
    cleaned = text.replace("\ufeff", "").replace("\x00", "").strip()
    if not cleaned:
        raise SubtitleError("empty-subtitle")

    try:
        if "-->" in cleaned:
            srt = _regex_to_srt(cleaned)
        elif "[Events]" in cleaned or cleaned.startswith("[Script Info]"):
            subs = pysubs2.SSAFile.from_string(cleaned, format_="ass")
            srt = _pysubs_to_srt(subs)
        else:
            subs = pysubs2.SSAFile.from_string(cleaned)
            srt = _pysubs_to_srt(subs)
    except SubtitleError:
        raise
    except Exception as exc:  # pysubs2 raises several format-specific errors
        raise SubtitleError(f"subtitle-format-unsupported: {exc}") from exc

    if not srt.strip() or "-->" not in srt:
        raise SubtitleError("subtitle-has-no-cues")
    # Normalize Windows line endings so downstream parsers are predictable.
    return srt.replace("\r\n", "\n").replace("\r", "\n")


def clean_for_alignment(srt_text: str) -> str:
    """Strip obvious non-dialogue cues to improve speech alignment."""
    blocks = [block for block in re.split(r"\n\s*\n", srt_text.strip()) if block.strip()]
    if len(blocks) < 5:
        return srt_text

    kept: list[tuple[str, str]] = []
    for block in blocks:
        lines = block.split("\n")
        if len(lines) < 3:
            continue
        timing_line = lines[1] if lines[0].strip().isdigit() else lines[0]
        body_lines = lines[2:] if lines[0].strip().isdigit() else lines[1:]
        body = html.unescape(re.sub(r"<[^>]+>", "", "\n".join(body_lines))).strip()
        if not body or NOISE_ONLY_RE.search(body):
            continue
        kept.append((timing_line, body))

    # Safety guard: never discard more than half of the cues.
    if len(kept) < max(5, len(blocks) // 2):
        return srt_text

    return "".join(
        f"{index}\n{timing_line}\n{body}\n\n"
        for index, (timing_line, body) in enumerate(kept, start=1)
    )


def shift_srt(srt_text: str, offset_ms: int) -> str:
    """Shift every cue by offset_ms, clamping cues that would start before 0."""
    try:
        subs = pysubs2.SSAFile.from_string(srt_text, format_="srt")
    except Exception as exc:
        raise SubtitleError(f"subtitle-parse-failed: {exc}") from exc
    delta = int(offset_ms)
    for line in subs:
        line.start = max(0, int(line.start) + delta)
        line.end = max(line.start + 1, int(line.end) + delta)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        result = subs.to_string("srt")
    return result.replace("\r\n", "\n").replace("\r", "\n")


def cue_count(srt_text: str) -> int:
    return sum(1 for line in srt_text.splitlines() if "-->" in line)


def normalize_language(value: str) -> str:
    raw = (value or "").strip().lower().replace("_", "-")
    aliases = {
        "pob": "pt-br",
        "pb": "pt-br",
        "ptbr": "pt-br",
        "pt-br": "pt-br",
        "por": "pt",
        "pt": "pt",
        "eng": "en",
        "en": "en",
        "spa": "es",
        "es": "es",
        "deu": "de",
        "ger": "de",
        "fra": "fr",
        "fre": "fr",
        "ita": "it",
        "jpn": "ja",
        "rus": "ru",
        "kor": "ko",
        "chi": "zh",
        "zho": "zh",
    }
    return aliases.get(raw, raw)


def language_priority(lang: str, preferred: list[str]) -> int:
    normalized = normalize_language(lang)
    for index, candidate in enumerate(preferred):
        candidate_norm = normalize_language(candidate)
        if normalized == candidate_norm or (
            candidate_norm and normalized.startswith(candidate_norm + "-")
        ):
            return index
    return len(preferred) + 1


def parse_subtitle_extras(segment: str) -> Tuple[str, dict[str, str]]:
    """Parse the Stremio extras path segment into a clean dict.

    The input may be a raw path fragment such as
    ``videoHash=abc&videoSize=42&filename=Movie.mkv``.
    """
    extras: dict[str, str] = {}
    segment = (segment or "").strip()
    if segment.endswith(".json"):
        segment = segment[: -len(".json")]
    for chunk in segment.split("&"):
        if not chunk:
            continue
        key, _, value = chunk.partition("=")
        key = key.strip()
        if key in {"videoHash", "videoSize", "filename"}:
            extras[key] = value
    return segment, extras
