"""Runtime configuration for the SyncSubr add-on."""

from __future__ import annotations

import json
import os
import secrets
import threading
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("SYNCSUBR_DATA_DIR", str(BASE_DIR / "data")))
ORIGINALS_DIR = DATA_DIR / "originals"
SYNCED_DIR = DATA_DIR / "synced"
SPEECH_DIR = DATA_DIR / "speech"
TMP_DIR = DATA_DIR / "tmp"
CONFIG_PATH = DATA_DIR / "config.json"
DB_PATH = DATA_DIR / "syncsubr.db"

DEFAULT_CONFIG: dict[str, Any] = {
    # Public URL of this add-on (empty = infer from the request / proxy headers).
    "public_base_url": "",
    "token": "",
    # Subtitle providers queried to build the list shown in Nuvio.
    "subtitle_addons": ["https://opensubtitles-v3.strem.io/manifest.json"],
    # Stream add-ons used only to locate the media URL (and its audio) that the
    # player selected. Matching uses videoHash / filename / videoSize.
    "stream_addons": [],
    # Preferred subtitle languages: candidates in these languages are pre-warmed
    # first. Empty list = keep the upstream order.
    "preferred_languages": ["pt-BR", "pt", "pob", "en", "eng"],
    "max_candidates": 80,
    "prewarm_candidates": 2,
    # How long the subtitle download may block waiting for an alignment result.
    "sync_wait_seconds": 12,
    # Alignment parameters (same defaults as stremio-syncsubs).
    "max_offset_seconds": 120,
    "sample_duration_seconds": 600,
    "min_zscore": 4.2,
    "min_peak_ratio": 1.55,
    "min_score": 400,
    "min_speech_seconds": 10,
    "wall_budget_seconds": 22,
    "stall_timeout_seconds": 3.5,
    # Try the media's embedded text subtitles before decoding audio. This is
    # faster and often more accurate when the selected file has a subtitle track.
    "prefer_embedded_subtitles": True,
    # Which audio track of the media file is used for the speech reference.
    "audio_stream": "a:0",
    # Maintenance / limits.
    "speech_cache_max_entries": 50,
    "job_ttl_hours": 72,
    "stream_cache_minutes": 20,
    "max_concurrent_jobs": 2,
    "upstream_timeout_seconds": 20,
    "max_subtitle_bytes": 8 * 1024 * 1024,
    "user_agent": "SyncSubr/1.0 (+https://github.com/klvnblst/stremio-syncsubs)",
}

_lock = threading.RLock()


def ensure_dirs() -> None:
    for path in (DATA_DIR, ORIGINALS_DIR, SYNCED_DIR, SPEECH_DIR, TMP_DIR):
        path.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(path, 0o700)
        except OSError:
            pass
    for path in (CONFIG_PATH, DB_PATH):
        if path.exists():
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass


def _new_token() -> str:
    return secrets.token_urlsafe(24)


def _env_list(name: str) -> list[str] | None:
    raw = os.environ.get(name)
    if raw is None:
        return None
    return [item.strip() for item in raw.split(",") if item.strip()]


def _env_number(name: str, cast: type) -> Any:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return None
    try:
        return cast(raw)
    except (TypeError, ValueError):
        return None


def load_config() -> dict[str, Any]:
    ensure_dirs()
    with _lock:
        cfg = dict(DEFAULT_CONFIG)
        if CONFIG_PATH.exists():
            try:
                stored = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
                if isinstance(stored, dict):
                    cfg.update({
                        key: value
                        for key, value in stored.items()
                        if key in DEFAULT_CONFIG and key != "stream_addons"
                    })
            except (OSError, ValueError):
                pass

        # Environment overrides are applied on every load and are not persisted.
        env_map: dict[str, Any] = {
            "public_base_url": os.environ.get("SYNCSUBR_PUBLIC_URL"),
            "token": os.environ.get("SYNCSUBR_TOKEN"),
            "subtitle_addons": _env_list("SYNCSUBR_SUBTITLE_ADDONS"),
            "stream_addons": _env_list("SYNCSUBR_STREAM_ADDONS"),
            "preferred_languages": _env_list("SYNCSUBR_LANGUAGES"),
            "max_concurrent_jobs": _env_number("SYNCSUBR_CONCURRENCY", int),
            "sync_wait_seconds": _env_number("SYNCSUBR_SYNC_WAIT", int),
        }
        for key, value in env_map.items():
            if value is None or value == "":
                continue
            if isinstance(value, list) and not value:
                continue
            cfg[key] = value

        if not cfg.get("token"):
            cfg["token"] = _new_token()
            _write(cfg)
        return cfg


def _write(cfg: dict[str, Any]) -> None:
    ensure_dirs()
    # Stream add-on manifest URLs contain signed credentials and live only in
    # the environment (.env); never persist them in config.json.
    persisted = {key: value for key, value in cfg.items() if key != "stream_addons"}
    tmp = CONFIG_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(persisted, indent=2, ensure_ascii=False), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(CONFIG_PATH)


def save_config(patch: dict[str, Any]) -> dict[str, Any]:
    with _lock:
        cfg = load_config()
        for key, value in patch.items():
            if key not in DEFAULT_CONFIG:
                continue
            if key == "stream_addons":
                continue
            if key == "token" and not value:
                continue
            if key in {"subtitle_addons", "stream_addons", "preferred_languages"}:
                if not isinstance(value, list):
                    continue
                value = [str(item).strip() for item in value if str(item).strip()]
            cfg[key] = value
        _write(cfg)
        return cfg


def public_config() -> dict[str, Any]:
    """Config returned to the authenticated web panel.

    Stream add-ons are intentionally omitted: their manifest URLs usually carry
    signed tokens that grant access to debrid accounts and provider metadata.
    """
    cfg = load_config()
    data = {
        key: cfg.get(key, value)
        for key, value in DEFAULT_CONFIG.items()
        if key != "stream_addons"
    }
    streams = [url for url in cfg.get("stream_addons", []) if url]
    data["stream_addons_configured"] = bool(streams)
    data["stream_addons_count"] = len(streams)
    return data


def mask_url(url: str) -> str:
    """Return only scheme + host so manifest paths/tokens never leak."""
    if not url:
        return ""
    try:
        parts = urlsplit(url)
        if parts.netloc:
            return f"{parts.scheme}://{parts.netloc}"
    except Exception:
        pass
    return "configurado"
