"""SQLite persistence for SyncSubr jobs and stream-list cache."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from typing import Any, Iterable

from . import config

_LOCK = threading.RLock()

JOB_FIELDS = {
    "video_key",
    "type",
    "video_id",
    "media_filename",
    "media_size",
    "media_hash",
    "subtitle_url",
    "subtitle_lang",
    "subtitle_label",
    "subtitle_addon",
    "media_url",
    "media_headers",
    "status",
    "offset_ms",
    "score",
    "z_score",
    "peak_ratio",
    "fps_drift",
    "detected_scale",
    "reason",
    "detail",
    "original_path",
    "synced_path",
    "attempts",
    "priority",
    "source",
    "created_at",
    "updated_at",
    "completed_at",
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    video_key TEXT NOT NULL DEFAULT '',
    type TEXT NOT NULL DEFAULT '',
    video_id TEXT NOT NULL DEFAULT '',
    media_filename TEXT NOT NULL DEFAULT '',
    media_size INTEGER,
    media_hash TEXT NOT NULL DEFAULT '',
    subtitle_url TEXT NOT NULL DEFAULT '',
    subtitle_lang TEXT NOT NULL DEFAULT '',
    subtitle_label TEXT NOT NULL DEFAULT '',
    subtitle_addon TEXT NOT NULL DEFAULT '',
    media_url TEXT NOT NULL DEFAULT '',
    media_headers TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'pending',
    offset_ms INTEGER,
    score REAL,
    z_score REAL,
    peak_ratio REAL,
    fps_drift INTEGER NOT NULL DEFAULT 0,
    detected_scale REAL,
    reason TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '',
    original_path TEXT NOT NULL DEFAULT '',
    synced_path TEXT NOT NULL DEFAULT '',
    attempts INTEGER NOT NULL DEFAULT 0,
    priority INTEGER NOT NULL DEFAULT 0,
    source TEXT NOT NULL DEFAULT 'addon',
    created_at REAL NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL DEFAULT 0,
    completed_at REAL
);
CREATE INDEX IF NOT EXISTS jobs_created_idx ON jobs(created_at DESC);
CREATE INDEX IF NOT EXISTS jobs_status_idx ON jobs(status);
CREATE INDEX IF NOT EXISTS jobs_video_idx ON jobs(video_key);

CREATE TABLE IF NOT EXISTS stream_cache (
    cache_key TEXT PRIMARY KEY,
    fetched_at REAL NOT NULL,
    streams_json TEXT NOT NULL
);
"""


def _connect() -> sqlite3.Connection:
    config.ensure_dirs()
    conn = sqlite3.connect(config.DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def init_db() -> None:
    with _LOCK:
        conn = _connect()
        try:
            conn.executescript(_SCHEMA)
            conn.commit()
            try:
                os.chmod(config.DB_PATH, 0o600)
            except OSError:
                pass
        finally:
            conn.close()


def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    data = dict(row)
    if data.get("media_headers"):
        try:
            data["media_headers"] = json.loads(data["media_headers"])
        except (TypeError, ValueError):
            data["media_headers"] = {}
    else:
        data["media_headers"] = {}
    return data


def get_job(job_id: str) -> dict[str, Any] | None:
    with _LOCK:
        conn = _connect()
        try:
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            return _row_to_dict(row)
        finally:
            conn.close()


def upsert_job(data: dict[str, Any]) -> dict[str, Any]:
    """Insert a subtitle candidate, preserving any existing sync result."""
    now = time.time()
    payload = {
        "id": data["id"],
        "video_key": data.get("video_key", ""),
        "type": data.get("type", ""),
        "video_id": data.get("video_id", ""),
        "media_filename": data.get("media_filename", "") or "",
        "media_size": data.get("media_size"),
        "media_hash": data.get("media_hash", "") or "",
        "subtitle_url": data.get("subtitle_url", "") or "",
        "subtitle_lang": data.get("subtitle_lang", "") or "",
        "subtitle_label": data.get("subtitle_label", "") or "",
        "subtitle_addon": data.get("subtitle_addon", "") or "",
        "media_url": data.get("media_url", "") or "",
        "media_headers": json.dumps(data.get("media_headers") or {}, ensure_ascii=False),
        "status": data.get("status", "pending") or "pending",
        "offset_ms": data.get("offset_ms"),
        "score": data.get("score"),
        "z_score": data.get("z_score"),
        "peak_ratio": data.get("peak_ratio"),
        "fps_drift": 1 if data.get("fps_drift") else 0,
        "detected_scale": data.get("detected_scale"),
        "reason": data.get("reason", "") or "",
        "detail": data.get("detail", "") or "",
        "original_path": data.get("original_path", "") or "",
        "synced_path": data.get("synced_path", "") or "",
        "attempts": int(data.get("attempts") or 0),
        "priority": int(data.get("priority") or 0),
        "source": data.get("source", "addon") or "addon",
        "created_at": data.get("created_at") or now,
        "updated_at": now,
        "completed_at": data.get("completed_at"),
    }
    with _LOCK:
        conn = _connect()
        try:
            conn.execute(
                """
                INSERT INTO jobs (
                    id, video_key, type, video_id, media_filename, media_size,
                    media_hash, subtitle_url, subtitle_lang, subtitle_label,
                    subtitle_addon, media_url, media_headers, status, offset_ms,
                    score, z_score, peak_ratio, fps_drift, detected_scale, reason,
                    detail, original_path, synced_path, attempts, priority, source,
                    created_at, updated_at, completed_at
                ) VALUES (
                    :id, :video_key, :type, :video_id, :media_filename, :media_size,
                    :media_hash, :subtitle_url, :subtitle_lang, :subtitle_label,
                    :subtitle_addon, :media_url, :media_headers, :status, :offset_ms,
                    :score, :z_score, :peak_ratio, :fps_drift, :detected_scale, :reason,
                    :detail, :original_path, :synced_path, :attempts, :priority, :source,
                    :created_at, :updated_at, :completed_at
                )
                ON CONFLICT(id) DO UPDATE SET
                    video_key = excluded.video_key,
                    type = excluded.type,
                    video_id = excluded.video_id,
                    media_filename = CASE WHEN excluded.media_filename != '' THEN excluded.media_filename ELSE jobs.media_filename END,
                    media_size = COALESCE(excluded.media_size, jobs.media_size),
                    media_hash = CASE WHEN excluded.media_hash != '' THEN excluded.media_hash ELSE jobs.media_hash END,
                    subtitle_url = excluded.subtitle_url,
                    subtitle_lang = excluded.subtitle_lang,
                    subtitle_label = excluded.subtitle_label,
                    subtitle_addon = excluded.subtitle_addon,
                    media_url = CASE WHEN excluded.media_url != '' THEN excluded.media_url ELSE jobs.media_url END,
                    media_headers = CASE WHEN excluded.media_headers NOT IN ('', '{}') THEN excluded.media_headers ELSE jobs.media_headers END,
                    updated_at = excluded.updated_at
                """,
                payload,
            )
            conn.commit()
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (payload["id"],)).fetchone()
            return _row_to_dict(row) or {}
        finally:
            conn.close()


def update_job(job_id: str, **fields: Any) -> None:
    clean = {key: value for key, value in fields.items() if key in JOB_FIELDS}
    if not clean:
        return
    if "media_headers" in clean and not isinstance(clean["media_headers"], str):
        clean["media_headers"] = json.dumps(clean["media_headers"] or {}, ensure_ascii=False)
    if "fps_drift" in clean:
        clean["fps_drift"] = 1 if clean["fps_drift"] else 0
    clean["updated_at"] = time.time()
    columns = ", ".join(f"{key} = ?" for key in clean)
    values = list(clean.values()) + [job_id]
    with _LOCK:
        conn = _connect()
        try:
            conn.execute(f"UPDATE jobs SET {columns} WHERE id = ?", values)
            conn.commit()
        finally:
            conn.close()


def list_jobs(limit: int = 60) -> list[dict[str, Any]]:
    with _LOCK:
        conn = _connect()
        try:
            rows = conn.execute(
                "SELECT * FROM jobs ORDER BY updated_at DESC LIMIT ?", (max(1, min(limit, 300)),)
            ).fetchall()
            return [_row_to_dict(row) or {} for row in rows]
        finally:
            conn.close()


def delete_job(job_id: str) -> dict[str, Any] | None:
    job = get_job(job_id)
    with _LOCK:
        conn = _connect()
        try:
            conn.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
            conn.commit()
        finally:
            conn.close()
    return job


def job_stats() -> dict[str, int]:
    with _LOCK:
        conn = _connect()
        try:
            rows = conn.execute("SELECT status, COUNT(*) AS n FROM jobs GROUP BY status").fetchall()
            stats = {str(row["status"]): int(row["n"]) for row in rows}
            stats["total"] = sum(stats.values())
            return stats
        finally:
            conn.close()


def get_stream_cache(cache_key: str, ttl_seconds: float) -> list[dict[str, Any]] | None:
    with _LOCK:
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT fetched_at, streams_json FROM stream_cache WHERE cache_key = ?",
                (cache_key,),
            ).fetchone()
        finally:
            conn.close()
    if not row:
        return None
    if time.time() - float(row["fetched_at"]) > ttl_seconds:
        return None
    try:
        data = json.loads(row["streams_json"])
        return data if isinstance(data, list) else None
    except (TypeError, ValueError):
        return None


def set_stream_cache(cache_key: str, streams: Iterable[dict[str, Any]]) -> None:
    payload = json.dumps(list(streams), ensure_ascii=False)
    with _LOCK:
        conn = _connect()
        try:
            conn.execute(
                """
                INSERT INTO stream_cache (cache_key, fetched_at, streams_json)
                VALUES (?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    fetched_at = excluded.fetched_at,
                    streams_json = excluded.streams_json
                """,
                (cache_key, time.time(), payload),
            )
            conn.commit()
        finally:
            conn.close()


def clear_stream_cache() -> None:
    with _LOCK:
        conn = _connect()
        try:
            conn.execute("DELETE FROM stream_cache")
            conn.commit()
        finally:
            conn.close()


def old_jobs(ttl_hours: float) -> list[dict[str, Any]]:
    cutoff = time.time() - max(1.0, ttl_hours) * 3600
    with _LOCK:
        conn = _connect()
        try:
            rows = conn.execute("SELECT * FROM jobs WHERE updated_at < ?", (cutoff,)).fetchall()
            return [_row_to_dict(row) or {} for row in rows]
        finally:
            conn.close()
