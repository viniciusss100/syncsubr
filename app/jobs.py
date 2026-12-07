"""Subtitle sync job queue and execution."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import signal
import sys
import time
from pathlib import Path
from typing import Any

import httpx

from . import config, db, upstream
from .subtitles import (
    SubtitleError,
    clean_for_alignment,
    cue_count,
    decode_subtitle_bytes,
    normalize_to_srt,
    shift_srt,
)

log = logging.getLogger("syncsubr.jobs")

ALIGNER_SCRIPT = Path(__file__).with_name("aligner.py")
SUBALIGN_SCRIPT = Path(__file__).with_name("subalign.py")
TEXT_SUB_CODECS = {
    "subrip",
    "srt",
    "ass",
    "ssa",
    "mov_text",
    "webvtt",
    "text",
    "microdvd",
    "mpl2",
    "subviewer",
    "subviewer1",
    "sami",
    "realtext",
    "jacosub",
    "vplayer",
    "pjs",
    "stl",
}
_URL_RE = re.compile(r"https?://\S+")


def sanitize_detail(value: Any) -> str:
    return _URL_RE.sub("[url]", str(value or ""))[:500]
RETRYABLE_REASONS = {
    "media-not-found",
    "aligner-failed",
    "job-error",
    "insufficient-speech",
    "empty-subtitle-speech",
}


def make_video_key(
    content_type: str,
    content_id: str,
    filename: str,
    video_size: int | None,
    video_hash: str,
) -> str:
    material = json.dumps(
        [content_type, content_id, (filename or "").casefold(), video_size or 0, (video_hash or "").casefold()],
        ensure_ascii=False,
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:24]


def make_job_id(subtitle_url: str, video_key: str) -> str:
    material = f"{subtitle_url}|{video_key}".encode("utf-8")
    return hashlib.sha256(material).hexdigest()[:20]


def make_media_key(job: dict[str, Any], audio_stream: str) -> str:
    video_hash = str(job.get("media_hash") or "").casefold()
    if video_hash:
        material = f"hash:{video_hash}|{audio_stream}"
    else:
        material = "|".join(
            [
                "file",
                str(job.get("media_filename") or "").casefold(),
                str(job.get("media_size") or ""),
                str(job.get("type") or ""),
                str(job.get("video_id") or ""),
                audio_stream,
            ]
        )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:24]


def media_headers(value: Any) -> dict[str, str]:
    if isinstance(value, dict):
        return {str(key): str(val) for key, val in value.items() if val is not None}
    if isinstance(value, str) and value:
        try:
            parsed = json.loads(value)
            if isinstance(parsed, dict):
                return {str(key): str(val) for key, val in parsed.items() if val is not None}
        except (TypeError, ValueError):
            pass
    return {}


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def prune_speech_cache(max_entries: int) -> None:
    if max_entries <= 0:
        return
    try:
        files = sorted(
            config.SPEECH_DIR.glob("*.npz"),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )
        for stale in files[max_entries:]:
            stale.unlink(missing_ok=True)
    except OSError:
        pass


async def fetch_subtitle_text(url: str, cfg: dict[str, Any]) -> str:
    timeout = httpx.Timeout(15, connect=6)
    headers = {
        "User-Agent": str(cfg.get("user_agent") or "SyncSubr/1.0"),
        "Accept": "text/plain, application/x-subrip, */*",
    }
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
        response = await client.get(url, headers=headers)
        if response.status_code != 200:
            raise SubtitleError(f"subtitle-http-{response.status_code}")
        if len(response.content) > int(cfg.get("max_subtitle_bytes", 8 * 1024 * 1024)):
            raise SubtitleError("subtitle-too-large")
        text = decode_subtitle_bytes(response.content)
    return normalize_to_srt(text)


def _parse_aligner_output(stdout: str, stderr: str) -> dict[str, Any]:
    lines = [line for line in (stdout or "").strip().splitlines() if line.strip()]
    if not lines:
        return {"ok": False, "reason": "aligner-failed", "detail": sanitize_detail(stderr)}
    try:
        parsed = json.loads(lines[-1])
        if isinstance(parsed, dict) and isinstance(parsed.get("ok"), bool):
            if not parsed.get("detail") and stderr.strip():
                parsed["detail"] = sanitize_detail(stderr.strip().splitlines()[-1])
            elif parsed.get("detail"):
                parsed["detail"] = sanitize_detail(parsed["detail"])
            return parsed
    except (TypeError, ValueError):
        pass
    return {"ok": False, "reason": "aligner-failed", "detail": sanitize_detail(stderr)}


def _aligner_args(
    media_url: str,
    subtitle_path: Path,
    speech_cache_path: Path,
    cfg: dict[str, Any],
    headers: dict[str, str],
) -> list[str]:
    return [
        sys.executable,
        str(ALIGNER_SCRIPT),
        "--reference",
        media_url,
        "--subtitle",
        str(subtitle_path),
        "--audio-stream",
        str(cfg.get("audio_stream") or "a:0"),
        "--speech-cache",
        str(speech_cache_path),
        "--max-duration",
        str(float(cfg.get("sample_duration_seconds", 600))),
        "--max-offset",
        str(float(cfg.get("max_offset_seconds", 120))),
        "--min-zscore",
        str(float(cfg.get("min_zscore", 4.2))),
        "--min-peak-ratio",
        str(float(cfg.get("min_peak_ratio", 1.55))),
        "--min-score",
        str(float(cfg.get("min_score", 400))),
        "--min-speech-seconds",
        str(float(cfg.get("min_speech_seconds", 10))),
        "--wall-budget",
        str(float(cfg.get("wall_budget_seconds", 22))),
        "--stall-timeout",
        str(float(cfg.get("stall_timeout_seconds", 3.5))),
        "--headers",
        json.dumps(headers or {}, ensure_ascii=False),
    ]


async def _run_aligner(args: list[str], timeout_seconds: float) -> tuple[dict[str, Any], str]:
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_seconds)
    except asyncio.TimeoutError:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=5)
        except asyncio.TimeoutError:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        return {"ok": False, "reason": "aligner-timeout"}, "aligner-timeout"
    stdout = stdout_b.decode("utf-8", errors="replace")
    stderr = stderr_b.decode("utf-8", errors="replace")
    return _parse_aligner_output(stdout, stderr), stderr


def _ffmpeg_http_options(headers: dict[str, str] | None) -> list[str]:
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
    lines: list[str] = []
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
    options: list[str] = []
    if user_agent:
        options.extend(["-user_agent", user_agent])
    if lines:
        options.extend(["-headers", "\r\n".join(lines) + "\r\n"])
    return options


async def _run_capture(args: list[str], timeout: float) -> tuple[int, bytes, str]:
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=5)
        except asyncio.TimeoutError:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        return 124, b"", "timeout"
    return int(proc.returncode or 0), stdout, stderr.decode("utf-8", errors="replace")


def _reference_candidates(streams: list[dict[str, Any]]) -> list[dict[str, Any]]:
    candidates = [
        stream
        for stream in streams
        if stream.get("codec_type") == "subtitle"
        and str(stream.get("codec_name") or "").lower() in TEXT_SUB_CODECS
    ]

    def rank(stream: dict[str, Any]) -> int:
        tags = stream.get("tags") if isinstance(stream.get("tags"), dict) else {}
        lang = str(tags.get("language") or "").lower()
        title = str(tags.get("title") or "").lower()
        score = 0
        if lang in {"eng", "en", "und", ""}:
            score += 20
        if "sdh" in title or "forced" in title or "commentary" in title:
            score -= 10
        if "full" in title:
            score += 2
        return score

    return sorted(candidates, key=rank, reverse=True)[:2]


async def _extract_embedded_references(
    media_url: str,
    headers: dict[str, str],
    cfg: dict[str, Any],
    work_dir: Path,
    *,
    probe_timeout: float = 25,
    extract_timeout: float = 45,
) -> list[Path]:
    if not media_url:
        return []
    probe = [
        "ffprobe",
        "-v",
        "error",
        "-rw_timeout",
        "15000000",
        *_ffmpeg_http_options(headers),
        "-show_entries",
        "stream=index,codec_type,codec_name:stream_tags=language,title,filename",
        "-of",
        "json",
        media_url,
    ]
    code, stdout, _stderr = await _run_capture(probe, timeout=probe_timeout)
    if code != 0 or not stdout:
        return []
    try:
        streams = json.loads(stdout.decode("utf-8", errors="replace")).get("streams", [])
    except (TypeError, ValueError):
        return []
    if not isinstance(streams, list):
        return []

    max_duration = float(cfg.get("sample_duration_seconds", 600))
    references: list[Path] = []
    for index, stream in enumerate(_reference_candidates(streams)):
        command = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-seekable",
            "0",
            *_ffmpeg_http_options(headers),
            "-i",
            media_url,
            "-map",
            f"0:{int(stream['index'])}",
            "-t",
            f"{max_duration:.2f}",
            "-f",
            "srt",
            "-",
        ]
        code, stdout, _stderr = await _run_capture(command, timeout=extract_timeout)
        if code != 0 or b"-->" not in stdout:
            continue
        try:
            text = normalize_to_srt(decode_subtitle_bytes(stdout))
        except Exception:
            continue
        path = work_dir / f"embedded-reference-{index}.srt"
        _atomic_write(path, text)
        references.append(path)
        if len(references) >= 2:
            break
    return references


async def _alternative_reference_streams(
    job: dict[str, Any],
    selected_url: str,
    cfg: dict[str, Any],
) -> list[dict[str, Any]]:
    streams, _error = await upstream.get_streams_cached(
        str(job.get("type") or ""),
        str(job.get("video_id") or ""),
        cfg=cfg,
    )
    candidates: list[tuple[float, dict[str, Any]]] = []
    seen: set[str] = set()
    for stream in streams:
        url = str(stream.get("url") or "")
        if not url or url == selected_url or url in seen:
            continue
        seen.add(url)
        name = str(stream.get("filename") or "").casefold()
        if not name or ".m3u8" in url.lower():
            continue
        try:
            size = int(stream.get("video_size") or 0)
        except (TypeError, ValueError):
            size = 0
        if size < 80_000_000 or size > 3_500_000_000:
            continue
        quality = 3.0
        for marker, score in (("480p", 0.0), ("720p", 1.0), ("1080p", 2.0)):
            if marker in name:
                quality = score
                break
        if "aios." in url:
            quality += 0.25
        candidates.append((quality * 10_000_000_000 + size, stream))
    candidates.sort(key=lambda item: item[0])
    return [stream for _score, stream in candidates[:3]]


def _subalign_args(reference: Path, subtitle: Path, cfg: dict[str, Any]) -> list[str]:
    return [
        sys.executable,
        str(SUBALIGN_SCRIPT),
        "--reference-subtitle",
        str(reference),
        "--subtitle",
        str(subtitle),
        "--max-offset",
        str(float(cfg.get("max_offset_seconds", 120))),
        "--min-zscore",
        str(float(cfg.get("min_zscore", 4.2))),
        "--min-peak-ratio",
        str(float(cfg.get("min_peak_ratio", 1.55))),
        "--min-score",
        str(float(cfg.get("min_score", 400))),
        "--min-speech-seconds",
        str(float(cfg.get("min_speech_seconds", 10))),
    ]


def _apply_alignment(job_id: str, srt_text: str, result: dict[str, Any], cfg: dict[str, Any]) -> bool:
    offset_ms = int(result.get("offsetMs") or 0)
    max_offset_ms = int(float(cfg.get("max_offset_seconds", 120)) * 1000)
    if abs(offset_ms) >= max_offset_ms - 100:
        return False
    synced_text = shift_srt(srt_text, offset_ms)
    synced_path = config.SYNCED_DIR / f"{job_id}.srt"
    _atomic_write(synced_path, synced_text)
    db.update_job(
        job_id,
        status="done",
        synced_path=str(synced_path),
        offset_ms=offset_ms,
        score=result.get("score"),
        z_score=result.get("zScore"),
        peak_ratio=result.get("peakRatio"),
        fps_drift=bool(result.get("fpsDrift")),
        detected_scale=result.get("detectedScale"),
        reason="",
        detail="",
        completed_at=time.time(),
    )
    log.info(
        "job %s synced via %s: offset=%+dms z=%.2f ratio=%.2f",
        job_id,
        result.get("method") or "audio",
        offset_ms,
        float(result.get("zScore") or 0),
        float(result.get("peakRatio") or 0),
    )
    return True


class JobManager:
    def __init__(self, workers: int = 2) -> None:
        self.workers = max(1, min(int(workers), 8))
        self._queue: asyncio.PriorityQueue[tuple[int, int, str]] = asyncio.PriorityQueue()
        self._sequence = 0
        self._events: dict[str, asyncio.Event] = {}
        self._queued: set[str] = set()
        self._running: set[str] = set()
        self._tasks: list[asyncio.Task[None]] = []
        self._media_locks: dict[str, asyncio.Lock] = {}
        self._stopping = False

    async def start(self) -> None:
        self._stopping = False
        self._tasks = [asyncio.create_task(self._worker(), name=f"syncsubr-worker-{i}") for i in range(self.workers)]
        log.info("job manager started with %d worker(s)", self.workers)

    async def stop(self) -> None:
        self._stopping = True
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

    def _event_for(self, job_id: str) -> asyncio.Event:
        event = self._events.get(job_id)
        if event is None:
            event = asyncio.Event()
            self._events[job_id] = event
        return event

    def notify(self, job_id: str) -> None:
        event = self._events.get(job_id)
        if event is not None:
            event.set()

    def enqueue(self, job_id: str, priority: int = 0, force: bool = False) -> None:
        job = db.get_job(job_id)
        if not job:
            return
        event = self._event_for(job_id)
        synced_path = Path(job.get("synced_path") or "")
        if not force and job.get("status") == "done" and synced_path.is_file():
            event.set()
            return
        if job_id in self._queued or job_id in self._running:
            return
        if job.get("status") == "failed" and not force and int(job.get("attempts") or 0) >= 2:
            event.set()
            return
        if job.get("status") == "done" and not synced_path.is_file():
            db.update_job(job_id, status="pending", reason="", detail="")
        elif job.get("status") == "failed" and force:
            db.update_job(job_id, status="pending", reason="", detail="", attempts=0)
        event.clear()
        self._sequence += 1
        self._queued.add(job_id)
        self._queue.put_nowait((int(priority), self._sequence, job_id))

    async def wait(self, job_id: str, timeout: float, priority: int = 0, force: bool = False) -> dict[str, Any] | None:
        job = db.get_job(job_id)
        if not job:
            return None
        event = self._event_for(job_id)
        if job.get("status") == "done" and Path(job.get("synced_path") or "").is_file():
            return job
        self.enqueue(job_id, priority=priority, force=force)
        try:
            await asyncio.wait_for(event.wait(), timeout=max(0.0, timeout))
        except asyncio.TimeoutError:
            pass
        return db.get_job(job_id)

    async def retry(self, job_id: str) -> dict[str, Any] | None:
        db.update_job(job_id, status="pending", reason="", detail="", attempts=0)
        self.enqueue(job_id, priority=0, force=True)
        return await self.wait(job_id, timeout=5)

    async def _worker(self) -> None:
        while not self._stopping:
            try:
                _priority, _sequence, job_id = await self._queue.get()
            except asyncio.CancelledError:
                return
            self._queued.discard(job_id)
            self._running.add(job_id)
            try:
                await self._execute(job_id)
            except asyncio.CancelledError:
                db.update_job(job_id, status="failed", reason="cancelled")
                raise
            except Exception as exc:  # never let a worker die
                log.exception("job %s crashed: %s", job_id, type(exc).__name__)
                db.update_job(job_id, status="failed", reason="job-error", detail=str(exc)[:500])
            finally:
                self._running.discard(job_id)
                self.notify(job_id)
                self._events.pop(job_id, None)
                self._queue.task_done()

    def _media_lock(self, key: str) -> asyncio.Lock:
        lock = self._media_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._media_locks[key] = lock
        return lock

    async def _execute(self, job_id: str) -> None:
        job = db.get_job(job_id)
        if not job:
            return
        if job.get("status") == "done" and Path(job.get("synced_path") or "").is_file():
            return

        cfg = config.load_config()
        db.update_job(job_id, status="running", attempts=int(job.get("attempts") or 0) + 1, reason="", detail="")
        job = db.get_job(job_id) or job

        media_url = str(job.get("media_url") or "")
        headers = media_headers(job.get("media_headers"))
        if not media_url:
            chosen, error = await upstream.resolve_media(
                str(job.get("type") or ""),
                str(job.get("video_id") or ""),
                str(job.get("media_filename") or ""),
                job.get("media_size"),
                str(job.get("media_hash") or ""),
                cfg=cfg,
            )
            if not chosen and int(job.get("attempts") or 0) <= 1:
                # The cached stream list may be older than the debrid link. One
                # forced refresh usually fixes expired/unavailable media URLs.
                chosen, error = await upstream.resolve_media(
                    str(job.get("type") or ""),
                    str(job.get("video_id") or ""),
                    str(job.get("media_filename") or ""),
                    job.get("media_size"),
                    str(job.get("media_hash") or ""),
                    cfg=cfg,
                    force_refresh=True,
                )
            if not chosen:
                db.update_job(job_id, status="failed", reason=error or "media-not-found")
                return
            media_url = str(chosen["url"])
            headers = media_headers(chosen.get("headers"))
            db.update_job(job_id, media_url=media_url, media_headers=headers)
            job = db.get_job(job_id) or job

        media_key = make_media_key(job, str(cfg.get("audio_stream") or "a:0"))
        lock = self._media_lock(media_key)
        async with lock:
            await self._execute_locked(job_id, media_url, headers, cfg, media_key)

    async def _execute_locked(
        self,
        job_id: str,
        media_url: str,
        headers: dict[str, str],
        cfg: dict[str, Any],
        media_key: str,
    ) -> None:
        job = db.get_job(job_id)
        if not job:
            return
        tmp_dir = config.TMP_DIR / job_id
        try:
            tmp_dir.mkdir(parents=True, exist_ok=True)
            original_path = Path(job.get("original_path") or "")
            if not original_path.is_file():
                srt_text = await fetch_subtitle_text(str(job.get("subtitle_url") or ""), cfg)
                original_path = config.ORIGINALS_DIR / f"{job_id}.srt"
                _atomic_write(original_path, srt_text)
                db.update_job(job_id, original_path=str(original_path))
                job = db.get_job(job_id) or job
            srt_text = original_path.read_text(encoding="utf-8", errors="replace")
            if cue_count(srt_text) == 0:
                raise SubtitleError("subtitle-has-no-cues")

            alignment_text = clean_for_alignment(srt_text)
            if cue_count(alignment_text) == 0:
                alignment_text = srt_text
            subtitle_path = tmp_dir / "selected.srt"
            subtitle_path.write_text(alignment_text, encoding="utf-8")

            embedded_result: dict[str, Any] | None = None
            if bool(cfg.get("prefer_embedded_subtitles", True)):
                selected_size = int(job.get("media_size") or 0)
                alternatives = await _alternative_reference_streams(job, media_url, cfg)
                sources: list[tuple[str, dict[str, str]]] = []
                if selected_size > 4_000_000_000:
                    # Huge 4K files on debrid are slow to scan; try the small
                    # releases first. Their embedded subtitle timing is usually
                    # the same for the same episode.
                    sources.extend(
                        (str(item.get("url") or ""), media_headers(item.get("headers")))
                        for item in alternatives[:3]
                    )
                    sources.append((media_url, headers))
                else:
                    sources.append((media_url, headers))
                    sources.extend(
                        (str(item.get("url") or ""), media_headers(item.get("headers")))
                        for item in alternatives[:2]
                    )
                for source_url, source_headers in sources:
                    if not source_url:
                        continue
                    references = await _extract_embedded_references(
                        source_url,
                        source_headers,
                        cfg,
                        tmp_dir,
                        probe_timeout=6,
                        extract_timeout=10,
                    )
                    for reference in references:
                        candidate, _stderr = await _run_aligner(
                            _subalign_args(reference, subtitle_path, cfg), 30
                        )
                        if candidate.get("ok"):
                            embedded_result = candidate
                            break
                    if embedded_result is not None:
                        break

            if embedded_result is not None and _apply_alignment(job_id, srt_text, embedded_result, cfg):
                return

            speech_path = config.SPEECH_DIR / f"{media_key}.npz"
            args = _aligner_args(media_url, subtitle_path, speech_path, cfg, headers)
            timeout = max(60.0, float(cfg.get("wall_budget_seconds", 22)) + 35.0)
            result, stderr = await _run_aligner(args, timeout)
            prune_speech_cache(int(cfg.get("speech_cache_max_entries", 50)))

            if result.get("ok"):
                if _apply_alignment(job_id, srt_text, result, cfg):
                    return
                raise SubtitleError("offset-out-of-range")

            reason = str(result.get("reason") or "low-confidence")
            detail = sanitize_detail(result.get("detail") or "")
            if not detail and reason in {"insufficient-speech", "media-placeholder", "no-audio"}:
                detail = (
                    f"speech={result.get('speechSeconds')}s "
                    f"ref={result.get('refDurationSeconds')}s "
                    f"method={result.get('method')}"
                )
            if not detail and stderr:
                detail = sanitize_detail(stderr.strip().splitlines()[-1])
            db.update_job(
                job_id,
                status="failed",
                reason=reason,
                detail=detail,
                score=result.get("score"),
                z_score=result.get("zScore"),
                peak_ratio=result.get("peakRatio"),
                fps_drift=bool(result.get("fpsDrift")),
                detected_scale=result.get("detectedScale"),
                completed_at=time.time(),
            )
            log.info("job %s not synced: %s", job_id, reason)
        except SubtitleError as exc:
            db.update_job(job_id, status="failed", reason=str(exc) or "subtitle-error", detail="", completed_at=time.time())
            log.info("job %s failed: %s", job_id, exc)
        except Exception as exc:
            db.update_job(
                job_id,
                status="failed",
                reason="job-error",
                detail=sanitize_detail(exc),
                completed_at=time.time(),
            )
            log.warning("job %s failed: %s", job_id, type(exc).__name__)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)
