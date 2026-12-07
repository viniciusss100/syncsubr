"""Clients for upstream Stremio/Nuvio add-ons and media-reference matching."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from pathlib import PurePosixPath
from typing import Any, Iterable
from urllib.parse import quote, unquote, urlsplit

import httpx

from . import config, db
from .subtitles import normalize_language

log = logging.getLogger("syncsubr.upstream")

_MANIFEST_NAMES: dict[str, tuple[float, str]] = {}
_MANIFEST_LOCK = asyncio.Lock()
_STREAM_LOCKS: dict[str, asyncio.Lock] = {}
_MAX_JSON_BYTES = 24 * 1024 * 1024
_URL_RE = re.compile(r"https?://\S+")


def _safe_error(value: Any) -> str:
    return _URL_RE.sub("[url]", str(value or ""))[:300]


def is_http_url(value: str) -> bool:
    try:
        parts = urlsplit(value or "")
        return parts.scheme in {"http", "https"} and bool(parts.netloc)
    except Exception:
        return False


def addon_base(manifest_url: str) -> tuple[str, str]:
    """Return (base without /manifest.json, original query string)."""
    parts = urlsplit(manifest_url.strip())
    path = parts.path.rstrip("/")
    if path.endswith("/manifest.json"):
        path = path[: -len("/manifest.json")]
    base = f"{parts.scheme}://{parts.netloc}{path}".rstrip("/")
    return base, parts.query


def extras_to_segment(extras: dict[str, str]) -> str:
    chunks: list[str] = []
    for key in ("videoHash", "videoSize", "filename"):
        value = (extras or {}).get(key, "")
        if value:
            chunks.append(f"{key}={quote(str(value), safe='')}")
    return "&".join(chunks)


def build_addon_resource_url(
    manifest_url: str,
    resource: str,
    content_type: str,
    content_id: str,
    extras: dict[str, str] | None = None,
) -> str:
    base, query = addon_base(manifest_url)
    path = f"{base}/{resource}/{content_type}/{quote(str(content_id), safe='')}"
    segment = extras_to_segment(extras or {})
    if segment:
        path += f"/{segment}"
    path += ".json"
    if query:
        path += f"?{query}"
    return path


def _request_headers(user_agent: str) -> dict[str, str]:
    return {
        "User-Agent": user_agent,
        "Accept": "application/json, text/plain, */*",
    }


async def _get(client: httpx.AsyncClient, url: str, max_bytes: int = _MAX_JSON_BYTES) -> httpx.Response:
    response = await client.get(url)
    if len(response.content) > max_bytes:
        raise ValueError("upstream-response-too-large")
    return response


async def _manifest_name(client: httpx.AsyncClient, manifest_url: str, user_agent: str) -> str:
    now = time.time()
    async with _MANIFEST_LOCK:
        cached = _MANIFEST_NAMES.get(manifest_url)
        if cached and now - cached[0] < 900:
            return cached[1]
    name = ""
    try:
        base, query = addon_base(manifest_url)
        url = f"{base}/manifest.json" + (f"?{query}" if query else "")
        response = await _get(client, url, max_bytes=1024 * 1024)
        if response.status_code == 200:
            payload = response.json()
            name = str(payload.get("name") or "").strip()
    except Exception:
        pass
    if not name:
        try:
            name = urlsplit(manifest_url).netloc
        except Exception:
            name = "add-on"
    async with _MANIFEST_LOCK:
        _MANIFEST_NAMES[manifest_url] = (now, name)
    return name


async def fetch_subtitles(
    manifest_url: str,
    content_type: str,
    content_id: str,
    extras: dict[str, str] | None,
    *,
    timeout_seconds: float = 10,
    user_agent: str = "SyncSubr/1.0",
) -> list[dict[str, Any]]:
    url = build_addon_resource_url(manifest_url, "subtitles", content_type, content_id, extras)
    timeout = httpx.Timeout(timeout_seconds, connect=min(6.0, timeout_seconds))
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
        response = await _get(client, url)
        if response.status_code != 200:
            raise ValueError(f"upstream-http-{response.status_code}")
        payload = response.json()
        addon_name = await _manifest_name(client, manifest_url, user_agent)
    items = payload.get("subtitles") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        return []
    results: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        sub_url = item.get("url")
        if not isinstance(sub_url, str) or not is_http_url(sub_url):
            continue
        lang = str(item.get("lang") or item.get("language") or "").strip() or "unknown"
        label = str(
            item.get("subtitleFileName")
            or item.get("label")
            or item.get("title")
            or item.get("movieReleaseName")
            or ""
        ).strip()
        results.append(
            {
                "url": sub_url,
                "lang": lang,
                "lang_norm": normalize_language(lang),
                "label": label,
                "addon": manifest_url,
                "addon_name": addon_name,
            }
        )
    return results


async def fetch_streams(
    manifest_url: str,
    content_type: str,
    content_id: str,
    *,
    timeout_seconds: float = 20,
    user_agent: str = "SyncSubr/1.0",
) -> list[dict[str, Any]]:
    url = build_addon_resource_url(manifest_url, "stream", content_type, content_id)
    timeout = httpx.Timeout(timeout_seconds, connect=min(8.0, timeout_seconds))
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
        response = await _get(client, url)
        if response.status_code != 200:
            raise ValueError(f"upstream-http-{response.status_code}")
        payload = response.json()
        addon_name = await _manifest_name(client, manifest_url, user_agent)
    items = payload.get("streams") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        return []
    results: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        stream_url = item.get("url")
        if not isinstance(stream_url, str) or not is_http_url(stream_url):
            continue
        hints = item.get("behaviorHints") if isinstance(item.get("behaviorHints"), dict) else {}
        proxy = hints.get("proxyHeaders")
        request_headers = {}
        if isinstance(proxy, dict) and isinstance(proxy.get("request"), dict):
            request_headers = {
                str(key): str(value)
                for key, value in proxy["request"].items()
                if value is not None
            }
        if isinstance(hints.get("headers"), dict):
            for key, value in hints["headers"].items():
                request_headers.setdefault(str(key), str(value))
        results.append(
            {
                "url": stream_url,
                "name": str(item.get("name") or ""),
                "title": str(item.get("title") or ""),
                "addon": manifest_url,
                "addon_name": addon_name,
                "filename": str(hints.get("filename") or ""),
                "video_size": hints.get("videoSize"),
                "video_hash": str(hints.get("videoHash") or ""),
                "headers": request_headers,
                "not_web_ready": bool(hints.get("notWebReady")),
            }
        )
    return results


def _basename(value: str) -> str:
    if not value:
        return ""
    try:
        path = urlsplit(value).path
    except Exception:
        path = value
    return unquote(PurePosixPath(path).name).strip()


def normalize_media_name(value: str) -> str:
    name = _basename(value or "").casefold()
    name = re.sub(r"\s+", " ", name).strip()
    return name


def _as_int(value: Any) -> int | None:
    try:
        number = int(value)
        if number > 0:
            return number
    except (TypeError, ValueError):
        pass
    return None


def score_stream(
    stream: dict[str, Any],
    filename: str,
    video_size: int | None,
    video_hash: str,
) -> tuple[int, str]:
    """Return (score, match_kind). A score below 250 means "not a match"."""
    hint_name = normalize_media_name(stream.get("filename") or "")
    url_name = normalize_media_name(stream.get("url") or "")
    wanted_name = normalize_media_name(filename)
    wanted_hash = (video_hash or "").strip().casefold()
    stream_hash = str(stream.get("video_hash") or "").strip().casefold()
    stream_size = _as_int(stream.get("video_size"))

    score = 0
    kinds: list[str] = []

    if wanted_hash and stream_hash and wanted_hash == stream_hash:
        score += 1000
        kinds.append("hash")

    if video_size and stream_size:
        if video_size == stream_size:
            score += 260
            kinds.append("size")
        elif abs(video_size - stream_size) <= max(1_000_000, int(video_size * 0.003)):
            score += 90

    name_match = False
    if wanted_name:
        if hint_name and hint_name == wanted_name:
            name_match = True
        elif url_name and url_name == wanted_name:
            name_match = True
        elif hint_name and (
            hint_name.endswith(wanted_name) or wanted_name.endswith(hint_name)
        ):
            name_match = True
        if name_match:
            score += 500
            kinds.append("filename")

    if not kinds:
        return 0, ""

    url_lower = str(stream.get("url") or "").lower()
    if ".m3u8" in url_lower:
        score -= 80
    if "/api/v1/debrid/" in url_lower or "/api/v1/stream/" in url_lower:
        # Prefer direct provider URLs when the same file is offered both ways.
        score -= 30
    if "file-unavailable" in url_lower:
        score -= 2000
    if stream_size and stream_size < 50_000_000:
        score -= 200
    name_for_quality = hint_name or url_name
    if re.search(r"(?:^|[.\s\[(])(2160p|4k|uhd)(?:$|[.\s\])])", name_for_quality):
        score -= 20
    elif re.search(r"(?:^|[.\s\[(])(1080p|720p)(?:$|[.\s\])])", name_for_quality):
        score += 10

    return score, ("hash" if "hash" in kinds else "filename" if "filename" in kinds else "size" if "size" in kinds else "")


def choose_media_stream(
    streams: Iterable[dict[str, Any]],
    filename: str,
    video_size: int | None,
    video_hash: str,
) -> dict[str, Any] | None:
    scored: list[tuple[int, str, dict[str, Any]]] = []
    for stream in streams:
        score, kind = score_stream(stream, filename, video_size, video_hash)
        if score >= 250 and kind:
            scored.append((score, kind, stream))
    if not scored:
        return None
    scored.sort(key=lambda item: (item[0], -(_as_int(item[2].get("video_size")) or 10**15)), reverse=True)
    best_score, best_kind, best = scored[0]
    return {
        **best,
        "match_score": best_score,
        "match_kind": best_kind,
    }


async def get_streams_cached(
    content_type: str,
    content_id: str,
    *,
    cfg: dict[str, Any] | None = None,
    force_refresh: bool = False,
) -> tuple[list[dict[str, Any]], str]:
    cfg = cfg or config.load_config()
    addons = [url for url in cfg.get("stream_addons", []) if is_http_url(url)]
    if not addons:
        return [], "no-stream-addon"

    cache_key = f"{content_type}:{content_id}"
    ttl = float(cfg.get("stream_cache_minutes", 20)) * 60
    lock = _STREAM_LOCKS.get(cache_key)
    if lock is None:
        lock = asyncio.Lock()
        _STREAM_LOCKS[cache_key] = lock

    async with lock:
        if not force_refresh:
            cached = db.get_stream_cache(cache_key, ttl)
            if cached is not None:
                return cached, ""

        timeout = float(cfg.get("upstream_timeout_seconds", 20))
        ua = str(cfg.get("user_agent") or "SyncSubr/1.0")
        results = await asyncio.gather(
            *[
                fetch_streams(addon, content_type, content_id, timeout_seconds=timeout, user_agent=ua)
                for addon in addons
            ],
            return_exceptions=True,
        )
        streams: list[dict[str, Any]] = []
        errors: list[str] = []
        for addon, result in zip(addons, results):
            if isinstance(result, Exception):
                errors.append(f"{addon_base(addon)[0]}: {type(result).__name__}")
                log.warning("stream add-on failed (%s): %s", config.mask_url(addon), type(result).__name__)
                continue
            streams.extend(result)

        if streams:
            db.set_stream_cache(cache_key, streams)
        return streams, "; ".join(errors)


async def resolve_media(
    content_type: str,
    content_id: str,
    filename: str,
    video_size: int | None,
    video_hash: str,
    *,
    cfg: dict[str, Any] | None = None,
    force_refresh: bool = False,
) -> tuple[dict[str, Any] | None, str]:
    cfg = cfg or config.load_config()
    if not (filename or video_size or video_hash):
        return None, "media-not-found"
    streams, error = await get_streams_cached(
        content_type, content_id, cfg=cfg, force_refresh=force_refresh
    )
    if error and not streams:
        return None, error
    chosen = choose_media_stream(streams, filename, video_size, video_hash)
    if not chosen:
        return None, "media-not-found"
    return chosen, ""


async def test_addon(manifest_url: str, content_type: str, content_id: str, extras: dict[str, str]) -> dict[str, Any]:
    started = time.monotonic()
    try:
        items = await fetch_subtitles(manifest_url, content_type, content_id, extras)
        return {
            "ok": True,
            "count": len(items),
            "seconds": round(time.monotonic() - started, 2),
            "samples": [
                {"lang": item["lang"], "label": item["label"][:80]}
                for item in items[:5]
            ],
        }
    except Exception as exc:
        return {"ok": False, "error": _safe_error(f"{type(exc).__name__}: {exc}"), "seconds": round(time.monotonic() - started, 2)}
