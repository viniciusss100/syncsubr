"""FastAPI app: Stremio/Nuvio subtitle add-on plus a small control panel."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import secrets
import shutil
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator
from urllib.parse import unquote, urlsplit

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

from . import __version__, config, db, tokens, upstream
from .jobs import (
    JobManager,
    fetch_subtitle_text,
    make_job_id,
    make_video_key,
    media_headers,
)
from .subtitles import language_priority

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
# httpx logs full URLs (including add-on credentials) at INFO; keep those quiet.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
log = logging.getLogger("syncsubr")

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"
ADDON_ID = "org.syncsubr.addon"
ADDON_NAME = "SyncSubr"


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    config.ensure_dirs()
    db.init_db()
    cfg = config.load_config()
    manager = JobManager(workers=int(cfg.get("max_concurrent_jobs", 2)))
    await manager.start()
    app.state.manager = manager
    app.state.background = set()
    cleanup_task = asyncio.create_task(_cleanup_loop())
    app.state.cleanup_task = cleanup_task
    base = cfg.get("public_base_url") or "http://localhost:7005"
    log.info("SyncSubr %s ready", __version__)
    log.info("Add-on URL: %s/%s/manifest.json", base.rstrip("/"), cfg["token"])
    log.info("Control panel: %s/?token=%s", base.rstrip("/"), cfg["token"])
    yield
    cleanup_task.cancel()
    await asyncio.gather(cleanup_task, return_exceptions=True)
    for task in list(app.state.background):
        task.cancel()
    if app.state.background:
        await asyncio.gather(*app.state.background, return_exceptions=True)
    await manager.stop()


app = FastAPI(title="SyncSubr", version=__version__, lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET", "HEAD", "OPTIONS", "POST", "DELETE"],
    allow_headers=["*"],
)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


def _manager(request: Request) -> JobManager:
    return request.app.state.manager


def _token() -> str:
    return str(config.load_config().get("token") or "")


def require_token(
    x_token: str | None = Header(default=None, alias="X-Token"),
    token: str | None = Query(default=None),
) -> str:
    supplied = (x_token or token or "").strip()
    expected = _token()
    if not supplied or not expected or not secrets.compare_digest(supplied, expected):
        raise HTTPException(status_code=401, detail="Token inválido.")
    return supplied


def check_path_token(token: str) -> None:
    if not secrets.compare_digest(token or "", _token()):
        raise HTTPException(status_code=404, detail="Not found")


def base_url(request: Request) -> str:
    configured = str(config.load_config().get("public_base_url") or "").rstrip("/")
    if configured:
        return configured
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc
    return f"{proto}://{host}".rstrip("/")


def addon_manifest(request: Request) -> dict[str, Any]:
    base = base_url(request)
    return {
        "id": ADDON_ID,
        "version": __version__,
        "name": ADDON_NAME,
        "description": "Sincroniza legendas externas com o áudio do vídeo escolhido no Nuvio/Stremio. "
        "As legendas são entregues já ajustadas, processadas no seu servidor.",
        "logo": f"{base}/static/logo.svg",
        "types": ["movie", "series"],
        "idPrefixes": ["tt"],
        "resources": [{"name": "subtitles", "types": ["movie", "series"], "idPrefixes": ["tt"]}],
        "catalogs": [],
        "behaviorHints": {"configurable": False, "configurationRequired": False},
    }


def _canonical_type(value: str) -> str:
    normalized = (value or "").strip().lower()
    return "series" if normalized in {"tv", "series"} else "movie"


_SUB_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}
_SUB_CACHE_TTL = 120.0
_SUB_CACHE_STALE = 1800.0


def _cache_subtitles(key: str, items: list[dict[str, Any]] | None, *, read_stale: bool = False) -> list[dict[str, Any]] | None:
    now = time.time()
    cached = _SUB_CACHE.get(key)
    if cached and now - cached[0] <= (_SUB_CACHE_STALE if read_stale else _SUB_CACHE_TTL):
        return cached[1]
    if items is not None:
        _SUB_CACHE[key] = (now, items)
        if len(_SUB_CACHE) > 300:
            for stale_key, _ in sorted(_SUB_CACHE.items(), key=lambda item: item[1][0])[:100]:
                _SUB_CACHE.pop(stale_key, None)
    return None


async def _fetch_all_subtitles(
    cfg: dict[str, Any],
    content_type: str,
    content_id: str,
    extras: dict[str, str],
) -> list[dict[str, Any]]:
    addons = [url for url in cfg.get("subtitle_addons", []) if upstream.is_http_url(url)]
    if not addons:
        return []
    ua = str(cfg.get("user_agent") or "SyncSubr/1.0")
    extras_key = upstream.extras_to_segment(extras)

    async def one(manifest_url: str) -> list[dict[str, Any]]:
        key = f"{manifest_url}|{content_type}|{content_id}|{extras_key}"
        cached = _cache_subtitles(key, None)
        if cached is not None:
            return cached
        last_error: Exception | None = None
        for timeout in (5.0, 3.5):
            try:
                items = await asyncio.wait_for(
                    upstream.fetch_subtitles(
                        manifest_url,
                        content_type,
                        content_id,
                        extras,
                        timeout_seconds=timeout,
                        user_agent=ua,
                    ),
                    timeout=timeout + 0.5,
                )
                _cache_subtitles(key, items)
                return items
            except Exception as exc:
                last_error = exc
        log.warning(
            "subtitle add-on failed (%s): %s",
            config.mask_url(manifest_url),
            type(last_error).__name__ if last_error else "unknown",
        )
        stale = _cache_subtitles(key, None, read_stale=True)
        return stale or []

    groups = await asyncio.gather(*[one(addon) for addon in addons])
    flattened: list[dict[str, Any]] = []
    seen: set[str] = set()
    for group in groups:
        for item in group:
            key = item["url"]
            if key in seen:
                continue
            seen.add(key)
            flattened.append(item)
    preferred = [str(item) for item in cfg.get("preferred_languages", [])]
    addon_order = {addon: index for index, addon in enumerate(addons)}
    flattened.sort(
        key=lambda item: (
            language_priority(item.get("lang", ""), preferred),
            addon_order.get(item.get("addon", ""), 999),
            item.get("label", ""),
        )
    )
    return flattened[: int(cfg.get("max_candidates", 80))]


def _parse_extras_from_request(request: Request, token: str, decoded: str) -> dict[str, str]:
    extras: dict[str, str] = {}
    raw_path = request.scope.get("raw_path", b"").decode("latin-1")
    pattern = re.compile(rf"^/{re.escape(token)}/subtitles/[^/]+/[^/]+(?:/(.*))?\.json$")
    match = pattern.match(raw_path)
    segment = match.group(1) if match else (decoded or "")
    if segment:
        for chunk in segment.split("&"):
            key, _, value = chunk.partition("=")
            if key in {"videoHash", "videoSize", "filename"}:
                extras[key] = unquote(value)
    for key in ("videoHash", "videoSize", "filename"):
        value = request.query_params.get(key)
        if value:
            extras[key] = value
    return extras


def _video_size(value: Any) -> int | None:
    try:
        number = int(value)
        return number if number > 0 else None
    except (TypeError, ValueError):
        return None


def _sync_url(request: Request, sync_id: str) -> str:
    return f"{base_url(request)}/{_token()}/sync/{sync_id}.srt"


def _job_from_payload(payload: dict[str, Any]) -> dict[str, Any] | None:
    subtitle_url = str(payload.get("u") or "").strip()
    video_key = str(payload.get("k") or "").strip()
    if not upstream.is_http_url(subtitle_url) or not video_key:
        return None
    return {
        "id": make_job_id(subtitle_url, video_key),
        "video_key": video_key,
        "type": str(payload.get("t") or ""),
        "video_id": str(payload.get("i") or ""),
        "media_filename": str(payload.get("f") or ""),
        "media_size": _video_size(payload.get("s")),
        "media_hash": str(payload.get("h") or ""),
        "subtitle_url": subtitle_url,
        "subtitle_lang": str(payload.get("l") or ""),
        "subtitle_label": str(payload.get("b") or ""),
        "subtitle_addon": str(payload.get("n") or ""),
        "source": "addon",
    }


def _ensure_payload_job(payload: dict[str, Any]) -> dict[str, Any] | None:
    data = _job_from_payload(payload)
    if not data:
        return None
    return db.upsert_job(data)


def _serialize_job(job: dict[str, Any], request: Request) -> dict[str, Any]:
    return {
        "id": job.get("id"),
        "type": job.get("type"),
        "video_id": job.get("video_id"),
        "status": job.get("status"),
        "reason": job.get("reason"),
        "detail": job.get("detail"),
        "offset_ms": job.get("offset_ms"),
        "score": job.get("score"),
        "z_score": job.get("z_score"),
        "peak_ratio": job.get("peak_ratio"),
        "fps_drift": bool(job.get("fps_drift")),
        "detected_scale": job.get("detected_scale"),
        "lang": job.get("subtitle_lang"),
        "label": job.get("subtitle_label"),
        "addon_name": job.get("subtitle_addon"),
        "filename": job.get("media_filename"),
        "media_size": job.get("media_size"),
        "media_resolved": bool(job.get("media_url")),
        "created_at": job.get("created_at"),
        "updated_at": job.get("updated_at"),
        "completed_at": job.get("completed_at"),
        "attempts": job.get("attempts"),
        "download_url": f"{base_url(request)}/api/jobs/{job.get('id')}/download?token={_token()}",
    }


@app.get("/health")
async def health() -> dict[str, Any]:
    return {"ok": True, "name": "syncsubr", "version": __version__}


@app.get("/", include_in_schema=False)
async def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/favicon.ico", include_in_schema=False)
async def favicon() -> FileResponse:
    return FileResponse(STATIC_DIR / "logo.svg", media_type="image/svg+xml")


@app.api_route("/{token}/manifest.json", methods=["GET", "HEAD"], include_in_schema=False)
async def manifest_token(token: str, request: Request) -> JSONResponse:
    check_path_token(token)
    return JSONResponse(addon_manifest(request))


async def _prewarm_payloads(manager: JobManager, payloads: list[dict[str, Any]]) -> None:
    await asyncio.sleep(0.4)
    for payload in payloads:
        cfg = config.load_config()
        if not cfg.get("stream_addons"):
            return
        job = _ensure_payload_job(payload)
        if not job:
            return
        await manager.wait(str(job["id"]), timeout=45, priority=20)
        current = db.get_job(str(job["id"])) or {}
        if current.get("reason") in {"no-stream-addon", "media-not-found", "media-placeholder", "no-audio"}:
            return
        if current.get("status") == "done":
            # Speech cache is warm; the next candidate is cheap.
            continue


@app.get("/{token}/subtitles/{content_type}/{content_id}.json", include_in_schema=False)
@app.get("/{token}/subtitles/{content_type}/{content_id}/{extra_path:path}", include_in_schema=False)
async def subtitles(
    token: str,
    content_type: str,
    content_id: str,
    request: Request,
    extra_path: str = "",
) -> JSONResponse:
    check_path_token(token)
    started = time.monotonic()
    canonical_type = _canonical_type(content_type)
    extras = _parse_extras_from_request(request, token, extra_path)
    cfg = config.load_config()
    filename = extras.get("filename", "")
    video_size = _video_size(extras.get("videoSize"))
    video_hash = extras.get("videoHash", "")
    video_key = make_video_key(canonical_type, content_id, filename, video_size, video_hash)

    items = await _fetch_all_subtitles(cfg, canonical_type, content_id, extras)
    subtitles_payload: list[dict[str, Any]] = []
    prewarm_payloads: list[dict[str, Any]] = []
    secret = _token()
    for item in items:
        payload = {
            "u": item["url"],
            "k": video_key,
            "t": canonical_type,
            "i": content_id,
            "f": filename,
            "s": video_size,
            "h": video_hash,
            "l": item.get("lang", ""),
            "n": item.get("addon_name", ""),
            "b": item.get("label", ""),
        }
        source_label = str(item.get("label") or "").strip()
        source_name = item.get("addon_name") or "provedor"
        display_label = (
            f"SyncSubr · {source_name} · {source_label}"
            if source_label
            else f"SyncSubr · {source_name}"
        )
        sync_url = _sync_url(request, tokens.encode_payload(payload, secret))
        subtitles_payload.append(
            {
                "id": sync_url,
                "url": sync_url,
                "lang": item.get("lang") or "unknown",
                "label": display_label[:110],
            }
        )
        if len(prewarm_payloads) < int(cfg.get("prewarm_candidates", 0)):
            prewarm_payloads.append(payload)

    if prewarm_payloads and cfg.get("stream_addons") and (filename or video_size or video_hash):
        task = asyncio.create_task(_prewarm_payloads(_manager(request), prewarm_payloads))
        request.app.state.background.add(task)
        task.add_done_callback(request.app.state.background.discard)

    log.info(
        "subtitles %s/%s lang=%s filename=%s -> %d candidate(s) in %.2fs",
        canonical_type,
        content_id,
        extras.get("lang", ""),
        (filename or "?")[:60],
        len(subtitles_payload),
        time.monotonic() - started,
    )
    return JSONResponse({"subtitles": subtitles_payload})


def _subtitle_response(text: str, job: dict[str, Any], *, cached: bool) -> Response:
    status = str(job.get("status") or "pending")
    headers = {
        "Access-Control-Allow-Origin": "*",
        "X-SyncSubr-Status": status,
        "X-SyncSubr-Offset-Ms": str(job.get("offset_ms") if job.get("offset_ms") is not None else ""),
        "X-SyncSubr-Z-Score": str(job.get("z_score") if job.get("z_score") is not None else ""),
        "X-SyncSubr-Peak-Ratio": str(job.get("peak_ratio") if job.get("peak_ratio") is not None else ""),
        "Cache-Control": "public, max-age=86400" if cached else "no-store",
    }
    if job.get("reason"):
        headers["X-SyncSubr-Reason"] = str(job["reason"])
    return Response(
        content=text,
        media_type="application/x-subrip; charset=utf-8",
        headers=headers,
    )


@app.api_route("/{token}/sync/{sync_id}.srt", methods=["GET", "HEAD"], include_in_schema=False)
async def sync_subtitle(token: str, sync_id: str, request: Request) -> Response:
    check_path_token(token)
    if not sync_id or len(sync_id) > 12000:
        raise HTTPException(status_code=404, detail="Not found")
    if request.method == "HEAD":
        return Response(
            status_code=200,
            media_type="application/x-subrip; charset=utf-8",
            headers={"Access-Control-Allow-Origin": "*", "Cache-Control": "no-store"},
        )
    job = db.get_job(sync_id)
    if not job:
        payload = tokens.decode_payload(sync_id, _token())
        if payload:
            job = _ensure_payload_job(payload)
    if not job:
        raise HTTPException(status_code=404, detail="Legenda desconhecida. Abra a lista de novo no Nuvio.")
    job_id = str(job["id"])

    cfg = config.load_config()
    original = Path(job.get("original_path") or "")
    pending_original: asyncio.Task[str] | None = None
    if not original.is_file():
        pending_original = asyncio.create_task(
            fetch_subtitle_text(str(job.get("subtitle_url") or ""), cfg)
        )
        pending_original.add_done_callback(
            lambda task: None if task.cancelled() else task.exception()
        )
    job = await _manager(request).wait(
        job_id,
        timeout=float(cfg.get("sync_wait_seconds", 12)),
        priority=0,
    ) or job

    if job.get("status") == "done" and Path(job.get("synced_path") or "").is_file():
        if pending_original and not pending_original.done():
            pending_original.cancel()
        log.info(
            "sync served %s job=%s lang=%s status=done offset=%sms cached=true",
            job.get("video_id"),
            job_id,
            job.get("subtitle_lang"),
            job.get("offset_ms"),
        )
        text = Path(job["synced_path"]).read_text(encoding="utf-8", errors="replace")
        return _subtitle_response(text, job, cached=True)

    original = Path(job.get("original_path") or "")
    if not original.is_file():
        # The background worker may still be queued behind other jobs. Fetching
        # the raw subtitle here keeps the player working; the synced version is
        # served on the next selection once alignment finishes.
        try:
            srt_text = (
                await asyncio.wait_for(pending_original, timeout=5)
                if pending_original is not None
                else await asyncio.wait_for(
                    fetch_subtitle_text(str(job.get("subtitle_url") or ""), cfg), timeout=5
                )
            )
            original = config.ORIGINALS_DIR / f"{job_id}.srt"
            original.write_text(srt_text, encoding="utf-8")
            db.update_job(job_id, original_path=str(original))
        except Exception:
            raise HTTPException(status_code=404, detail="Legenda ainda não disponível.")

    log.info(
        "sync served %s job=%s lang=%s status=%s reason=%s offset=%sms cached=false",
        job.get("video_id"),
        job_id,
        job.get("subtitle_lang"),
        job.get("status"),
        job.get("reason"),
        job.get("offset_ms"),
    )
    text = original.read_text(encoding="utf-8", errors="replace")
    return _subtitle_response(text, job, cached=False)


@app.get("/api/config")
async def api_get_config(request: Request, _: str = Depends(require_token)) -> dict[str, Any]:
    cfg = config.public_config()
    base = base_url(request)
    return {
        "config": cfg,
        "base_url": base,
        "addon_url": f"{base}/{cfg['token']}/manifest.json",
        "panel_url": f"{base}/?token={cfg['token']}",
        "version": __version__,
        "stats": db.job_stats(),
    }


_NUMERIC_FIELDS: dict[str, type] = {
    "max_candidates": int,
    "prewarm_candidates": int,
    "sync_wait_seconds": int,
    "max_offset_seconds": float,
    "sample_duration_seconds": float,
    "min_zscore": float,
    "min_peak_ratio": float,
    "min_score": float,
    "min_speech_seconds": float,
    "wall_budget_seconds": float,
    "stall_timeout_seconds": float,
    "speech_cache_max_entries": int,
    "job_ttl_hours": int,
    "stream_cache_minutes": int,
    "max_concurrent_jobs": int,
    "upstream_timeout_seconds": int,
    "max_subtitle_bytes": int,
}


@app.post("/api/config")
async def api_save_config(
    payload: dict[str, Any],
    request: Request,
    _: str = Depends(require_token),
) -> dict[str, Any]:
    patch: dict[str, Any] = {}
    for key, value in (payload or {}).items():
        if key not in config.DEFAULT_CONFIG:
            continue
        if key in _NUMERIC_FIELDS:
            try:
                value = _NUMERIC_FIELDS[key](value)
            except (TypeError, ValueError):
                raise HTTPException(status_code=400, detail=f"Valor inválido para {key}.")
        if key == "stream_addons":
            raise HTTPException(
                status_code=400,
                detail="O add-on de streams é configurado apenas por SYNCSUBR_STREAM_ADDONS no .env.",
            )
        if key == "subtitle_addons":
            if not isinstance(value, list):
                raise HTTPException(status_code=400, detail=f"{key} deve ser uma lista.")
            cleaned: list[str] = []
            for url in value:
                url = str(url).strip()
                if not url:
                    continue
                if not upstream.is_http_url(url):
                    raise HTTPException(status_code=400, detail=f"URL inválida em {key}: {url[:80]}")
                cleaned.append(url)
            value = cleaned
        if key == "preferred_languages":
            if isinstance(value, str):
                value = [part.strip() for part in value.split(",") if part.strip()]
            if not isinstance(value, list):
                raise HTTPException(status_code=400, detail="preferred_languages deve ser uma lista.")
            value = [str(item).strip() for item in value if str(item).strip()]
        if key == "audio_stream" and not str(value).strip():
            value = "a:0"
        if key == "prefer_embedded_subtitles":
            value = value if isinstance(value, bool) else str(value).strip().lower() in {"1", "true", "yes", "sim"}
        if key == "token":
            value = str(value).strip()
            if len(value) < 8:
                raise HTTPException(status_code=400, detail="O token deve ter ao menos 8 caracteres.")
            if os.environ.get("SYNCSUBR_TOKEN") and value != os.environ.get("SYNCSUBR_TOKEN"):
                raise HTTPException(
                    status_code=400,
                    detail="O token é definido pela variável de ambiente SYNCSUBR_TOKEN.",
                )
        if key == "public_base_url":
            value = str(value).strip().rstrip("/")
            if value and not upstream.is_http_url(value):
                raise HTTPException(status_code=400, detail="public_base_url inválida.")
        patch[key] = value
    previous = config.load_config()
    config.save_config(patch)
    cfg = config.load_config()
    if "subtitle_addons" in patch and patch.get("subtitle_addons") != previous.get("subtitle_addons"):
        _SUB_CACHE.clear()
    base = base_url(request)
    return {
        "ok": True,
        "config": config.public_config(),
        "addon_url": f"{base}/{cfg['token']}/manifest.json",
    }


@app.get("/api/jobs")
async def api_jobs(request: Request, limit: int = 60, _: str = Depends(require_token)) -> dict[str, Any]:
    jobs = [_serialize_job(job, request) for job in db.list_jobs(limit)]
    return {"jobs": jobs, "stats": db.job_stats()}


@app.get("/api/jobs/{job_id}/download")
async def api_download(job_id: str, _: str = Depends(require_token)) -> FileResponse:
    job = db.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job não encontrado.")
    path = Path(job.get("synced_path") or "")
    if not path.is_file():
        path = Path(job.get("original_path") or "")
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Arquivo não encontrado.")
    return FileResponse(
        path,
        media_type="application/x-subrip",
        filename=f"{job_id}.srt",
    )


@app.post("/api/jobs/{job_id}/retry")
async def api_retry(job_id: str, request: Request, _: str = Depends(require_token)) -> dict[str, Any]:
    if not db.get_job(job_id):
        raise HTTPException(status_code=404, detail="Job não encontrado.")
    job = await _manager(request).retry(job_id)
    return {"ok": True, "job": _serialize_job(job or {}, request)}


@app.delete("/api/jobs/{job_id}")
async def api_delete_job(job_id: str, _: str = Depends(require_token)) -> dict[str, Any]:
    job = db.delete_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job não encontrado.")
    for key in ("synced_path", "original_path"):
        path = Path(job.get(key) or "")
        if path.is_file() and path.parent in {config.SYNCED_DIR, config.ORIGINALS_DIR}:
            path.unlink(missing_ok=True)
    return {"ok": True}


@app.get("/api/stats")
async def api_stats(_: str = Depends(require_token)) -> dict[str, Any]:
    speech_files = list(config.SPEECH_DIR.glob("*.npz"))
    synced_files = list(config.SYNCED_DIR.glob("*.srt"))
    return {
        "jobs": db.job_stats(),
        "speech_cache_entries": len(speech_files),
        "speech_cache_bytes": sum(path.stat().st_size for path in speech_files if path.is_file()),
        "synced_subtitles": len(synced_files),
        "preferred_languages": config.load_config().get("preferred_languages", []),
    }


@app.post("/api/test/subtitles")
async def api_test_subtitles(
    payload: dict[str, Any],
    _: str = Depends(require_token),
) -> dict[str, Any]:
    cfg = config.load_config()
    manifest_url = str(payload.get("manifest_url") or "").strip()
    content_type = _canonical_type(str(payload.get("type") or "movie"))
    content_id = str(payload.get("id") or "tt0133093").strip()
    extras = {
        "videoHash": str(payload.get("video_hash") or "").strip(),
        "videoSize": str(payload.get("video_size") or "").strip(),
        "filename": str(payload.get("filename") or "").strip(),
    }
    addons = [manifest_url] if manifest_url else list(cfg.get("subtitle_addons", []))
    results = []
    for addon in addons:
        if not upstream.is_http_url(addon):
            results.append({"addon": addon, "ok": False, "error": "URL inválida"})
            continue
        result = await upstream.test_addon(addon, content_type, content_id, extras)
        result["addon"] = config.mask_url(addon)
        results.append(result)
    return {"results": results}


@app.post("/api/test/streams")
async def api_test_streams(
    payload: dict[str, Any],
    _: str = Depends(require_token),
) -> dict[str, Any]:
    cfg = config.load_config()
    content_type = _canonical_type(str(payload.get("type") or "movie"))
    content_id = str(payload.get("id") or "tt0133093").strip()
    filename = str(payload.get("filename") or "").strip()
    video_size = _video_size(payload.get("video_size"))
    video_hash = str(payload.get("video_hash") or "").strip()
    streams, error = await upstream.get_streams_cached(
        content_type, content_id, cfg=cfg, force_refresh=True
    )
    if error and not streams:
        return {"ok": False, "error": error, "count": 0}
    chosen = upstream.choose_media_stream(streams, filename, video_size, video_hash)
    return {
        "ok": True,
        "providers": len([url for url in cfg.get("stream_addons", []) if url]),
        "count": len(streams),
        "matched": bool(chosen),
        "match_kind": (chosen or {}).get("match_kind"),
        "match_score": (chosen or {}).get("match_score"),
        "match": {
            "filename": (chosen or {}).get("filename"),
            "video_size": (chosen or {}).get("video_size"),
        }
        if chosen
        else None,
        "samples": [
            {
                "filename": (stream.get("filename") or "")[:90],
                "video_size": stream.get("video_size"),
            }
            for stream in streams[:5]
        ],
    }


@app.post("/api/sync")
async def api_manual_sync(
    payload: dict[str, Any],
    request: Request,
    _: str = Depends(require_token),
) -> dict[str, Any]:
    subtitle_url = str(payload.get("subtitle_url") or "").strip()
    media_url = str(payload.get("media_url") or "").strip()
    if not upstream.is_http_url(subtitle_url):
        raise HTTPException(status_code=400, detail="subtitle_url inválida.")
    if not upstream.is_http_url(media_url):
        raise HTTPException(status_code=400, detail="media_url inválida.")
    filename = str(payload.get("filename") or "").strip() or unquote(urlsplit(media_url).path.rsplit("/", 1)[-1])
    video_size = _video_size(payload.get("video_size"))
    video_hash = str(payload.get("video_hash") or "").strip()
    headers = payload.get("headers") if isinstance(payload.get("headers"), dict) else {}
    manual_key = make_video_key("manual", media_url, filename, video_size, video_hash)
    job_id = make_job_id(subtitle_url, manual_key)
    force = bool(payload.get("force"))
    db.upsert_job(
        {
            "id": job_id,
            "video_key": manual_key,
            "type": "manual",
            "video_id": "manual",
            "media_filename": filename,
            "media_size": video_size,
            "media_hash": video_hash,
            "subtitle_url": subtitle_url,
            "subtitle_lang": str(payload.get("lang") or ""),
            "subtitle_label": "Teste manual",
            "subtitle_addon": "Manual",
            "media_url": media_url,
            "media_headers": headers,
            "source": "manual",
        }
    )
    if force:
        db.update_job(job_id, status="pending", reason="", detail="", attempts=0, synced_path="")
    job = await _manager(request).wait(job_id, timeout=120, priority=0, force=True) or db.get_job(job_id)
    return {
        "ok": bool(job and job.get("status") == "done"),
        "job": _serialize_job(job or {}, request),
    }


@app.post("/api/cache/clear")
async def api_clear_cache(_: str = Depends(require_token)) -> dict[str, Any]:
    db.clear_stream_cache()
    for path in config.SPEECH_DIR.glob("*.npz"):
        path.unlink(missing_ok=True)
    return {"ok": True}


@app.get("/{token}", include_in_schema=False)
async def short_panel(token: str) -> RedirectResponse:
    check_path_token(token)
    return RedirectResponse(url=f"/?token={token}")


async def _cleanup_loop() -> None:
    while True:
        try:
            await asyncio.sleep(1800)
            cfg = config.load_config()
            for job in db.old_jobs(float(cfg.get("job_ttl_hours", 72))):
                db.delete_job(str(job["id"]))
                for key in ("synced_path", "original_path"):
                    path = Path(job.get(key) or "")
                    if path.is_file():
                        path.unlink(missing_ok=True)
                shutil.rmtree(config.TMP_DIR / str(job["id"]), ignore_errors=True)
            from .jobs import prune_speech_cache

            prune_speech_cache(int(cfg.get("speech_cache_max_entries", 50)))
        except asyncio.CancelledError:
            return
        except Exception as exc:
            log.warning("cleanup failed: %s", type(exc).__name__)
