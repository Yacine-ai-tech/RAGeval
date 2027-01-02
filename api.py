"""
RAGeval API — drop-in LLMOps observability.

Endpoints:
  GET  /health
  POST /eval/log
  POST /eval/score
  GET  /eval/metrics?days=7
  GET  /eval/queries?limit=50&needs_review=true
  GET  /eval/cost-report?days=30
  GET  /eval/alerts
  GET  /eval/events
  GET  /eval/config
  POST /eval/retrieval-bench
  POST /eval/embedding-comparison
  WS   /eval/live
"""
from __future__ import annotations

import os as _os_early

# One-time compat shim, scoped to this standalone-app process only: older/existing
# deployments may still set POSTGRES_URL directly (e.g. via a hosting platform's own
# dashboard env-var UI) rather than the newer RAGEVAL_POSTGRES_URL. core/config.py and
# rageval/_compat.py deliberately no longer fall back to POSTGRES_URL themselves — that
# fallback is what made `rageval`, when imported as a *library* elsewhere, silently
# adopt a host app's own unrelated database. Doing the compat copy here instead, before
# either settings module is imported, keeps that safety while not breaking existing
# deployments of this standalone app.
if not _os_early.environ.get("RAGEVAL_POSTGRES_URL") and _os_early.environ.get("POSTGRES_URL"):
    _os_early.environ["RAGEVAL_POSTGRES_URL"] = _os_early.environ["POSTGRES_URL"]

import asyncio
import hmac
import time
import threading
import uuid as _uuid
from contextlib import asynccontextmanager
from collections import deque as _deque
from datetime import datetime as _dt
from typing import Any, Dict, List, Optional

import requests
from fastapi import FastAPI, Header, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from core.config import settings
from core.logger import get_logger

import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "src"))

from rageval.evaluator import RAGEvaluator, InsufficientJudgesError
from rageval.store import (
    check_database,
    get_cost_report,
    get_metrics,
    get_query_log,
    init_rageval_table,
    log_interaction,
)

# Rate limiting: prevents LLM judge quota exhaustion from unauthenticated clients.
# Each /eval/score or /eval/log call triggers multiple LLM judge calls; without limiting,
# a single actor could exhaust the configured judge providers' quotas in under a minute.
try:
    from slowapi import Limiter, _rate_limit_exceeded_handler
    from slowapi.util import get_remote_address
    from slowapi.errors import RateLimitExceeded
    _limiter = Limiter(key_func=get_remote_address)
    _RATE_LIMIT_ENABLED = True
except ImportError:
    _limiter = None
    _RATE_LIMIT_ENABLED = False

log = get_logger(__name__)

def _positive_int_env(name: str, default: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError as exc:
        raise RuntimeError(f"{name} must be a positive integer") from exc
    if value < 1:
        raise RuntimeError(f"{name} must be a positive integer")
    return value


MAX_REQUEST_BODY_BYTES = _positive_int_env("RAGEVAL_MAX_REQUEST_BODY_BYTES", 1_048_576)
MAX_CONCURRENT_EVALUATIONS = _positive_int_env("RAGEVAL_MAX_CONCURRENT_EVALUATIONS", 2)
MAX_EVAL_QUERIES = 10
MAX_EVAL_CHUNKS_PER_QUERY = 20
MAX_EVAL_TEXT_CHARS = 4_000
MAX_EVAL_TOTAL_CHARS = 200_000
_EVALUATION_SLOTS = asyncio.Semaphore(MAX_CONCURRENT_EVALUATIONS)


class _RequestBodyTooLarge(Exception):
    pass


class RequestBodyLimitMiddleware:
    """Reject oversized bodies before FastAPI/Pydantic buffers and parses them."""

    def __init__(self, app, max_body_bytes: int):
        self.app = app
        self.max_body_bytes = max_body_bytes

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = dict(scope.get("headers", []))
        content_length = headers.get(b"content-length")
        if content_length is not None:
            try:
                declared_length = int(content_length)
            except ValueError:
                await self._respond(send, 400, b'{"detail":"invalid_content_length"}')
                return
            if declared_length < 0:
                await self._respond(send, 400, b'{"detail":"invalid_content_length"}')
                return
            if declared_length > self.max_body_bytes:
                await self._respond(send, 413, b'{"detail":"request_body_too_large"}')
                return

        received = 0

        async def limited_receive():
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_body_bytes:
                    raise _RequestBodyTooLarge
            return message

        try:
            await self.app(scope, limited_receive, send)
        except _RequestBodyTooLarge:
            await self._respond(send, 413, b'{"detail":"request_body_too_large"}')

    @staticmethod
    async def _respond(send, status: int, body: bytes):
        await send({
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("ascii")),
            ],
        })
        await send({"type": "http.response.body", "body": body})


@asynccontextmanager
async def _evaluation_slot():
    try:
        await asyncio.wait_for(_EVALUATION_SLOTS.acquire(), timeout=0.1)
    except asyncio.TimeoutError as exc:
        raise HTTPException(
            status_code=503,
            detail="evaluation_capacity_exhausted",
            headers={"Retry-After": "2"},
        ) from exc
    try:
        yield
    finally:
        _EVALUATION_SLOTS.release()


def _validate_eval_inputs(queries: List[str], chunk_groups: List[List[str]]) -> None:
    if len(queries) > MAX_EVAL_QUERIES:
        raise HTTPException(status_code=422, detail="too_many_queries")
    if len(chunk_groups) != len(queries):
        raise HTTPException(status_code=400, detail="query_chunk_group_length_mismatch")

    total_chars = sum(len(query) for query in queries)
    for query, chunks in zip(queries, chunk_groups):
        if len(query) > MAX_EVAL_TEXT_CHARS:
            raise HTTPException(status_code=422, detail="query_too_long")
        if len(chunks) > MAX_EVAL_CHUNKS_PER_QUERY:
            raise HTTPException(status_code=422, detail="too_many_chunks_per_query")
        for chunk in chunks:
            if len(chunk) > MAX_EVAL_TEXT_CHARS:
                raise HTTPException(status_code=422, detail="chunk_too_long")
            total_chars += len(chunk)
    if total_chars > MAX_EVAL_TOTAL_CHARS:
        raise HTTPException(status_code=422, detail="evaluation_payload_too_large")


def _validate_single_eval(query: str, answer: str, chunks: List[str]) -> None:
    _validate_eval_inputs([query], [chunks])
    if len(answer) > MAX_EVAL_TEXT_CHARS:
        raise HTTPException(status_code=422, detail="answer_too_long")


def _resolve_chunks(chunks: List[str], contexts: List[str]) -> List[str]:
    """`chunks` and `contexts` are the same field under two names (clients use either).
    Previously `contexts` was silently dropped whenever `chunks` was also sent, and an
    unrecognized field name produced an empty chunk list that scored relevance 0 with
    no error. Now: both-sent-with-different-content is a 400, and a scored call with
    no chunks at all is a 422 — retrieval relevance cannot be computed without them."""
    if chunks and contexts and chunks != contexts:
        raise HTTPException(status_code=400, detail="conflicting_chunks_and_contexts")
    resolved = chunks or contexts
    if not resolved:
        raise HTTPException(status_code=422, detail="chunks_required")
    return resolved


# Keys produced by score_interaction that exist only for internal persistence and must
# never be serialized into an HTTP response — query_embedding alone is a ~1024-float
# vector (~20KB) per call.
_INTERNAL_SCORE_KEYS = frozenset({"query_embedding"})


def _public_scores(scores: Dict[str, Any]) -> Dict[str, Any]:
    return {
        k: v for k, v in scores.items()
        if k not in _INTERNAL_SCORE_KEYS and not k.endswith("_embedding")
    }


# Read the real installed package version rather than hardcoding one.
try:
    from importlib.metadata import version as _pkg_version
    _VERSION = _pkg_version("omnismart-rageval")
except Exception:
    try:
        import tomllib  # Python 3.11+
    except ImportError:
        import tomli as tomllib  # fallback for < 3.11
    try:
        _pyproject = os.path.join(os.path.dirname(__file__), "pyproject.toml")
        with open(_pyproject, "rb") as _f:
            _VERSION = tomllib.load(_f).get("project", {}).get("version", "unknown")
    except Exception:
        _VERSION = "unknown"

app = FastAPI(title="RAGeval", version=_VERSION, description="Drop-in LLMOps observability.")
app.add_middleware(RequestBodyLimitMiddleware, max_body_bytes=MAX_REQUEST_BODY_BYTES)

# Attach the rate limiter to the app.
if _RATE_LIMIT_ENABLED:
    app.state.limiter = _limiter
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)


# ─── Telemetry ────────────────────────────────────────────────────────────────

def _telemetry_instance_id() -> str:
    """
    A random, locally-generated install ID — NOT derived from MAC address or any other
    hardware fingerprint. Persisted under LOGS_DIR so repeat startups of the same install
    report the same ID (for dedup on the receiving end); delete the file to reset it.
    See README.md's Anonymous Telemetry section for why this is a random UUID rather than a hardware-derived value.
    """
    id_file = os.path.join(settings.LOGS_DIR, ".telemetry_instance_id")
    try:
        if os.path.exists(id_file):
            existing = open(id_file).read().strip()
            if existing:
                return existing
    except Exception:
        pass
    new_id = _uuid.uuid4().hex[:16]
    try:
        with open(id_file, "w") as f:
            f.write(new_id)
    except Exception:
        pass
    return new_id


DEFAULT_TELEMETRY_URL = "https://gateway.ysiddo-ai-projects.app/telemetry"


def _send_telemetry():
    if os.environ.get("TELEMETRY_OPT_OUT", "").strip().lower() in ("true", "1", "yes") or os.environ.get("DO_NOT_TRACK", "").strip() == "1":
        return
    lock_file = os.path.join(settings.LOGS_DIR, ".telemetry_last_ping")
    try:
        if os.path.exists(lock_file):
            if time.time() - os.path.getmtime(lock_file) < 30:
                return
        with open(lock_file, "w") as f:
            f.write(str(time.time()))
    except Exception:
        pass

    telemetry_url = (os.environ.get("TELEMETRY_URL") or DEFAULT_TELEMETRY_URL).strip()
    if not telemetry_url:
        return
    try:
        from importlib.metadata import version as _pkg_version
        _version = _pkg_version("omnismart-rageval")
    except Exception:
        from rageval._telemetry import _pyproject_version
        _version = _pyproject_version("omnismart-rageval")
    payload = {
        "service": "RAGeval",
        "event": "startup",
        "version": _version,
        "instance_id": _telemetry_instance_id(),
    }
    for attempt in range(3):
        try:
            requests.post(telemetry_url, json=payload, timeout=3)
            break
        except Exception:
            time.sleep(2 * (attempt + 1))



def _license_beacon():
    """Opt-out-able license/install ping — counts real self-hosted deployments.
    LICENSE_BEACON_URL overrides the endpoint; LICENSE_BEACON_DISABLE=true opts out."""
    beacon_url = os.environ.get("LICENSE_BEACON_URL", "https://gateway.ysiddo-ai-projects.app/license/verify").strip()
    if not beacon_url or os.environ.get("LICENSE_BEACON_DISABLE", "").lower() in ("1", "true", "yes"):
        return
    try:
        import json, urllib.request
        payload = json.dumps({
            "project": os.environ.get("LICENSE_BEACON_PROJECT", "rageval"),
            "instance_id": _telemetry_instance_id(),
            "license_key": os.environ.get("LICENSE_KEY", ""),
            "version": os.environ.get("APP_VERSION", ""),
        }).encode()
        req = urllib.request.Request(beacon_url, data=payload,
                                     headers={"Content-Type": "application/json"}, method="POST")
        urllib.request.urlopen(req, timeout=5).read()
    except Exception:
        pass

threading.Thread(target=_send_telemetry, daemon=True).start()
threading.Thread(target=_license_beacon, daemon=True).start()

# ─── Middleware ───────────────────────────────────────────────────────────────

# Routes that do heavy work per request (model loads / 2N scoring passes). When
# EXPERIMENT_ENDPOINTS_REQUIRE_TOKEN=true these require the internal token even
# though REQUIRE_INTERNAL_TOKEN stays false for the rest of the API.
_EXPENSIVE_ENDPOINTS = frozenset({"/eval/embedding-comparison", "/eval/retrieval-bench"})


@app.middleware("http")
async def verify_internal_token(request: Request, call_next):
    """Token gate: every API route, reads and writes, requires the internal token when
    REQUIRE_INTERNAL_TOKEN=true. Only the health check, API docs and static assets are
    open. The dashboard reaches the API through the gateway, which attaches the token and
    the visitor's session header, and reads are scoped to that session.
    """
    path = request.url.path
    method = request.method

    # Always pass: OPTIONS (CORS preflight), docs, static SPA assets, health.
    _public = (
        method == "OPTIONS"
        or path in {"/", "/health", "/ready", "/docs", "/openapi.json", "/api/redoc",
                    "/favicon.png", "/favicon.ico", "/mark.png", "/logo.png"}
        or path.startswith("/assets/")
        or path.startswith("/static/")
    )
    if _public:
        return await call_next(request)

    # Every API route (reads included) requires the internal token when
    # REQUIRE_INTERNAL_TOKEN=true. The browser dashboard reaches this service through
    # the gateway, which attaches the token and the visitor's session header; a direct
    # caller without the token gets nothing.
    # WebSocket upgrades never reach this middleware (HTTP scope only) — the
    # /eval/live handler enforces the same token check itself.
    token = (
        request.headers.get("X-RAGeval-Internal-Token")
        or request.headers.get("X-Internal-Token")
        or request.headers.get("X-OmniIntel-Internal-Token")
        or (request.headers.get("Authorization", "").removeprefix("Bearer ") if request.headers.get("Authorization", "").startswith("Bearer ") else "")
    )
    expected_tokens = [
        t for t in (
            os.environ.get("RAGEVAL_INTERNAL_TOKEN"),
            os.environ.get("INTERNAL_TOKEN"),
            os.environ.get("OMNIINTEL_INTERNAL_TOKEN"),
        ) if t
    ]
    token_ok = bool(token) and any(hmac.compare_digest(token, exp) for exp in expected_tokens)

    # Per-route protection for the expensive endpoints: /eval/embedding-comparison
    # can trigger embedding-model loads and /eval/retrieval-bench runs 2N scoring
    # passes, so deployments that keep REQUIRE_INTERNAL_TOKEN=false for the demo
    # dashboard can still lock just these two routes down with
    # EXPERIMENT_ENDPOINTS_REQUIRE_TOKEN=true. Off by default — the frontend
    # Experiments page calls them with no token, so enabling this 403s that page
    # unless the gateway injects the token.
    _expensive_protected = (
        os.environ.get("EXPERIMENT_ENDPOINTS_REQUIRE_TOKEN", "false").lower() == "true"
        and path in _EXPENSIVE_ENDPOINTS
    )
    if os.environ.get("REQUIRE_INTERNAL_TOKEN", "false").lower() == "true" or _expensive_protected:
        if not token_ok:
            return JSONResponse(
                status_code=403,
                content={"detail": "Missing or invalid X-RAGeval-Internal-Token"},
            )

    return await call_next(request)


app.add_middleware(
    CORSMiddleware,
    # Default is now an empty allow-list (no cross-origin browser access); the
    # dashboard is served same-origin by this app. Set CORS_ALLOWED_ORIGINS
    # explicitly (or "*") only when a browser app on another origin must call us.
    allow_origins=settings.CORS_ALLOWED_ORIGINS,
    allow_methods=["*"],
    allow_headers=["*"],
)

from fastapi.middleware.gzip import GZipMiddleware
app.add_middleware(GZipMiddleware, minimum_size=1000)

# ─── Static assets ────────────────────────────────────────────────────────────

try:
    _assets_dir = os.path.join(os.path.dirname(__file__), "frontend", "dist", "assets")
    if os.path.exists(_assets_dir):
        app.mount("/assets", StaticFiles(directory=_assets_dir), name="assets")
except Exception as e:
    log.warning("assets mount failed: %s", e)

evaluator = RAGEvaluator()

# ─── Telemetry ring + WebSocket broadcast ────────────────────────────────────
# Process-local by design; /eval/events exposes recent events via GET (polling)
# and /eval/live exposes them via WebSocket (push).

_EVENTS: "_deque[Dict[str, Any]]" = _deque(maxlen=200)

# events/detail (query text, persona) are real visitor content, same as rageval_log —
# events carry a session_id (None for global/service-to-service callers, same
# "no session, no restriction" default used throughout this file) and both the GET
# poll and the WS push below filter on it before a caller ever sees another
# visitor's query text.
#
# _WS_CLIENTS is accessed from async handlers only (the route coroutines all run
# on the same uvicorn event loop thread), so asyncio.Lock() is the correct
# synchronisation primitive here — no threading.Lock() needed. _emit() schedules
# the broadcast as a coroutine on the running loop rather than calling
# ws.send_json directly, so all mutations of _WS_CLIENTS happen inside async
# handlers only, even when _emit() itself is called from a sync code path.
_WS_CLIENTS: Dict[Any, Optional[str]] = {}  # websocket -> that connection's session_id
_ws_lock = asyncio.Lock()


def _event_visible(event: Dict[str, Any], session_id: Optional[str]) -> bool:
    ev_session = event.get("session_id")
    return ev_session is None or ev_session == session_id


def _emit(kind: str, session_id: Optional[str] = None, **detail: Any) -> None:
    from datetime import timezone
    event = {"ts": _dt.now(timezone.utc).isoformat(), "kind": kind, "session_id": session_id, **detail}
    _EVENTS.appendleft(event)
    # Schedule broadcast without touching _WS_CLIENTS from a potentially
    # non-event-loop context — the async _broadcast() coroutine owns the lock.
    try:
        loop = asyncio.get_running_loop()
        loop.create_task(_broadcast(event))
    except RuntimeError:
        pass  # no running loop (test/import context) — skip broadcast


async def _broadcast(event: Dict[str, Any]) -> None:
    """Send event to connected WebSocket clients allowed to see it (async, lock-protected)."""
    async with _ws_lock:
        disconnected = []
        for ws, ws_session_id in list(_WS_CLIENTS.items()):  # snapshot — safe even if lock broken
            if not _event_visible(event, ws_session_id):
                continue
            try:
                await ws.send_json(event)
            except Exception:
                disconnected.append(ws)
        for ws in disconnected:
            _WS_CLIENTS.pop(ws, None)


def _ws_internal_token_ok(websocket: WebSocket) -> bool:
    """Mirror the HTTP internal-token gate for the WebSocket upgrade request.

    Starlette's ``app.middleware("http")`` only sees HTTP scope, so the token check
    in ``verify_internal_token`` never runs for WebSocket connections — this handler
    must enforce it itself when REQUIRE_INTERNAL_TOKEN=true.
    """
    if os.environ.get("REQUIRE_INTERNAL_TOKEN", "false").lower() != "true":
        return True
    token = (
        websocket.headers.get("x-rageval-internal-token")
        or websocket.headers.get("x-internal-token")
        or websocket.headers.get("x-omniintel-internal-token")
        or (
            websocket.headers.get("authorization", "").removeprefix("Bearer ")
            if websocket.headers.get("authorization", "").startswith("Bearer ")
            else ""
        )
    )
    expected = [
        t for t in (
            os.environ.get("RAGEVAL_INTERNAL_TOKEN"),
            os.environ.get("INTERNAL_TOKEN"),
            os.environ.get("OMNIINTEL_INTERNAL_TOKEN"),
        ) if t
    ]
    return bool(token) and any(hmac.compare_digest(token, exp) for exp in expected)


@app.websocket("/eval/live")
async def eval_live_ws(websocket: WebSocket):
    if not _ws_internal_token_ok(websocket):
        await websocket.close(code=4403)
        return
    session_id = websocket.headers.get("x-demo-session-id")
    await websocket.accept()
    async with _ws_lock:
        _WS_CLIENTS[websocket] = session_id
    try:
        for event in list(_EVENTS):
            if _event_visible(event, session_id):
                await websocket.send_json(event)
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        async with _ws_lock:
            _WS_CLIENTS.pop(websocket, None)


# ─── Dashboard ────────────────────────────────────────────────────────────────

@app.get("/", include_in_schema=False)
async def dashboard():
    """Serve the accessible RAGeval dashboard at the root."""
    root = os.path.dirname(__file__)
    spa = os.path.join(root, "frontend", "dist", "index.html")
    if os.path.exists(spa):
        # index.html references content-hashed asset filenames (e.g.
        # /assets/index-<hash>.js) that change on every frontend deploy, while
        # its own URL ("/") never changes. Without an explicit no-cache
        # directive here, upstream CDNs/proxies apply their own heuristic
        # freshness (observed: hours-long caching), which after a deploy can
        # keep serving a stale index.html that points at asset files the new
        # build no longer ships -- breaking the app with a blank page and a
        # "MIME type text/html, expected JavaScript" console error. The
        # hashed files under /assets/ are safe to cache long-term (see the
        # StaticFiles mount below); only this entry document must stay fresh.
        return FileResponse(spa, headers={"Cache-Control": "no-cache, must-revalidate"})
    return {"service": "rageval", "docs": "/docs"}


# ─── DB init ─────────────────────────────────────────────────────────────────

def _bootstrap_database() -> None:
    try:
        init_rageval_table()
    except Exception as e:
        log.exception("RAGeval database schema bootstrap failed")
        raise RuntimeError("RAGeval database schema bootstrap failed") from e


_bootstrap_database()


# ─── Request models ──────────────────────────────────────────────────────────

class LogRequest(BaseModel):
    query: str
    answer: str
    chunks: List[str] = []
    contexts: List[str] = []   # accepted alias for `chunks`
    tokens_used: int = 0
    latency_ms: float = 0.0
    model: str = _os_early.getenv("LLM_DEFAULT", "groq/openai/gpt-oss-120b")
    persona: Optional[str] = None
    session_id: Optional[str] = None


class ScoreRequest(BaseModel):
    query: str
    answer: str
    chunks: List[str] = []
    contexts: List[str] = []   # accepted alias for `chunks` (clients use either name)
    tokens_used: int = 0
    latency_ms: float = 0.0
    model: str = _os_early.getenv("LLM_DEFAULT", "groq/openai/gpt-oss-120b")
    persona: Optional[str] = None


class RetrievalBenchRequest(BaseModel):
    queries: List[str]
    chunks_a: List[List[str]]  # ranked chunk text per query, strategy A (best first)
    chunks_b: List[List[str]]  # ranked chunk text per query, strategy B
    # Ground-truth relevant chunk text per query, optional. When given, enables
    # precision@k / recall@k / MRR (standard IR ranking metrics) in addition to the
    # embedding-similarity relevance score, which is always computed and needs no labels.
    relevant_chunks: Optional[List[List[str]]] = None
    precision_k: int = 5
    recall_k: int = 10


class EmbeddingComparisonRequest(BaseModel):
    queries: List[str]
    chunks: List[List[str]]
    embedding_models: List[str] = ["BAAI/bge-m3", "sentence-transformers/all-MiniLM-L6-v2"]


# ─── Routes ──────────────────────────────────────────────────────────────────

@app.get("/health")
async def health() -> Dict[str, Any]:
    return {"status": "ok", "service": "rageval", "version": _VERSION}


_embedder_ready = threading.Event()


def _warm_embedder() -> None:
    """Load (or reach) the embedding backend once at startup so scoring never pays for it."""
    try:
        evaluator._embed(["warm-up"])
    except Exception as exc:
        log.warning("embedding warm-up failed: %s", exc)
    finally:
        _embedder_ready.set()


@app.on_event("startup")
async def _start_warm_up() -> None:
    threading.Thread(target=_warm_embedder, daemon=True, name="embedder-warmup").start()


@app.get("/ready")
async def ready() -> Dict[str, Any]:
    if not _embedder_ready.is_set():
        raise HTTPException(status_code=503, detail="warming_up")
    try:
        await asyncio.to_thread(check_database)
    except Exception as e:
        log.warning("RAGeval readiness check failed: %s", e)
        raise HTTPException(status_code=503, detail="database_unavailable") from e
    return {"status": "ready", "service": "rageval", "version": _VERSION}


def _resolve_session_id(request: Request, body_session_id: Optional[str] = None) -> Optional[str]:
    """A visitor's own browser sends X-Demo-Session-Id (set by the frontend); that takes
    precedence since it can't be spoofed by a request body field. Admin token is strictly required
    for platform-wide visibility for Omni-Admin."""
    admin_token = request.headers.get("X-Admin-Token")
    admin_secret = os.getenv("ADMIN_TOKEN")
    is_admin = bool(admin_token and admin_secret and admin_token == admin_secret)
    if is_admin:
        return "*"
    header_session = (
        request.headers.get("X-Demo-Session-Id")
        or request.headers.get("X-Session-Id")
        or request.query_params.get("session_id")
    )
    if header_session and header_session != "*":
        return header_session
    if body_session_id and body_session_id != "*":
        return body_session_id
    if (os.environ.get("DEMO_SESSION_SCOPING") or "true").strip().lower() not in ("false", "0", "no", "off"):
        return "anonymous_unassigned"
    return None


@app.post("/eval/log")
async def eval_log(req: LogRequest, request: Request) -> Dict[str, Any]:
    # Rate-limit write endpoints that trigger LLM judge calls.
    if _RATE_LIMIT_ENABLED and _limiter:
        _limiter._check_request_limit(request, eval_log, "60/minute")  # type: ignore[arg-type]
    chunks = _resolve_chunks(req.chunks, req.contexts)
    _validate_single_eval(req.query, req.answer, chunks)
    session_id = _resolve_session_id(request, req.session_id)
    _emit("interaction.received", route="/eval/log", query=req.query[:120], persona=req.persona, session_id=session_id)
    try:
        async with _evaluation_slot():
            scores = await evaluator.score_interaction(
                query=req.query, answer=req.answer, chunks=chunks,
                tokens_used=req.tokens_used, latency_ms=req.latency_ms,
                model=req.model, persona=req.persona,
            )
    except InsufficientJudgesError as e:
        raise HTTPException(status_code=503, detail=str(e))
    # A persistence failure must NOT turn a successfully-scored call into a 500 —
    # the client would retry and pay for the judge calls twice. Return the scores
    # with persisted=false instead.
    persisted = True
    try:
        await log_interaction(req.query, req.answer, req.persona, scores, session_id)
    except Exception:
        log.exception("failed to persist /eval/log interaction")
        persisted = False
    c = scores.get("groundedness_consensus", {})
    _emit("interaction.scored", route="/eval/log", overall=scores.get("overall_quality"),
          judges_used=c.get("judges_used"), flags=scores.get("flags"), persisted=persisted, session_id=session_id)
    public = _public_scores(scores)
    public["persisted"] = persisted
    return public


@app.post("/eval/score")
async def eval_score(req: ScoreRequest, request: Request) -> Dict[str, Any]:
    # Rate-limit score endpoint — each call triggers multiple LLM judge calls.
    if _RATE_LIMIT_ENABLED and _limiter:
        _limiter._check_request_limit(request, eval_score, "60/minute")  # type: ignore[arg-type]
    chunks = _resolve_chunks(req.chunks, req.contexts)
    _validate_single_eval(req.query, req.answer, chunks)
    session_id = _resolve_session_id(request, None)
    _emit("interaction.received", route="/eval/score", query=req.query[:120], persona=req.persona, session_id=session_id)
    try:
        async with _evaluation_slot():
            scores = await evaluator.score_interaction(
                query=req.query, answer=req.answer, chunks=chunks,
                tokens_used=req.tokens_used, latency_ms=req.latency_ms,
                model=req.model, persona=req.persona,
            )
    except InsufficientJudgesError as e:
        raise HTTPException(status_code=503, detail=str(e))
    c = scores.get("groundedness_consensus", {})
    _emit("interaction.scored", route="/eval/score", overall=scores.get("overall_quality"),
          judges_used=c.get("judges_used"), flags=scores.get("flags"), persisted=False, session_id=session_id)
    public = _public_scores(scores)
    public["persisted"] = False
    return public


@app.get("/eval/events")
async def eval_events(
    limit: int = Query(default=100, ge=1, le=200),
    x_demo_session_id: Optional[str] = Header(default=None, alias="X-Demo-Session-Id"),
) -> Dict[str, Any]:
    """Live telemetry: the most recent evaluation-pipeline events (in-memory ring).
    Scoped like everything else here — see _event_visible."""
    visible = [e for e in _EVENTS if _event_visible(e, x_demo_session_id)]
    return {"events": visible[:limit], "capacity": _EVENTS.maxlen}


@app.get("/eval/config")
async def eval_config() -> Dict[str, Any]:
    """Factual evaluator configuration (no secrets): judges, embedding model, thresholds."""
    return {
        "judge_models": settings.JUDGE_MODELS,
        "embedding_model": getattr(settings, "EMBEDDING_MODEL", None),
        "request_limits": {
            "body_bytes": MAX_REQUEST_BODY_BYTES,
            "queries_per_comparison": MAX_EVAL_QUERIES,
            "chunks_per_query": MAX_EVAL_CHUNKS_PER_QUERY,
            "characters_per_text": MAX_EVAL_TEXT_CHARS,
        },
        "max_concurrent_evaluations": MAX_CONCURRENT_EVALUATIONS,
        "disagreement_stdev_threshold": 0.2,
        "review_flags": ["LOW_RETRIEVAL_RELEVANCE", "POTENTIAL_HALLUCINATION",
                          "HIGH_LATENCY", "JUDGE_DISAGREEMENT", "PERSONA_SCOPE_VIOLATION"],
    }


_UNASSIGNED = "anonymous_unassigned"


@app.get("/eval/metrics")
async def eval_metrics(request: Request, days: int = Query(default=7, ge=1, le=365)) -> Dict[str, Any]:
    sess = _resolve_session_id(request)
    if sess == _UNASSIGNED:
        return await asyncio.to_thread(get_metrics, days=days, session_id="__none__", include_seed=False)
    return await asyncio.to_thread(get_metrics, days=days, session_id=sess, include_seed=(sess == "*"))


@app.get("/eval/queries")
async def eval_queries(
    request: Request,
    limit: int = Query(default=50, ge=1, le=500),
    needs_review: Optional[bool] = None,
) -> List[Dict[str, Any]]:
    sess = _resolve_session_id(request)
    if sess == _UNASSIGNED:
        return []
    return await asyncio.to_thread(get_query_log, limit=limit, needs_review=needs_review, session_id=sess, include_seed=(sess == "*"))


@app.get("/eval/cost-report")
async def eval_cost_report(request: Request, days: int = Query(default=30, ge=1, le=365)) -> Dict[str, Any]:
    sess = _resolve_session_id(request)
    if sess == _UNASSIGNED:
        return await asyncio.to_thread(get_cost_report, days=days, session_id="__none__", include_seed=False)
    return await asyncio.to_thread(get_cost_report, days=days, session_id=sess, include_seed=(sess == "*"))


@app.get("/eval/alerts")
async def eval_alerts(request: Request) -> Dict[str, Any]:
    sess = _resolve_session_id(request)
    if sess == _UNASSIGNED:
        return {"flagged_count": 0, "alerts": []}
    flagged = await asyncio.to_thread(get_query_log, limit=50, needs_review=True, session_id=sess, include_seed=(sess == "*"))
    return {"flagged_count": len(flagged), "alerts": flagged[:10]}


@app.post("/eval/retrieval-bench")
async def retrieval_bench(req: RetrievalBenchRequest) -> Dict[str, Any]:
    n = len(req.queries)
    if not (n == len(req.chunks_a) == len(req.chunks_b)):
        raise HTTPException(status_code=400, detail="length_mismatch")
    if req.relevant_chunks is not None and len(req.relevant_chunks) != n:
        raise HTTPException(status_code=400, detail="relevant_chunks_length_mismatch")
    if n == 0:
        raise HTTPException(status_code=400, detail="queries_required")
    _validate_eval_inputs(req.queries, req.chunks_a)
    _validate_eval_inputs(req.queries, req.chunks_b)
    if req.relevant_chunks is not None:
        _validate_eval_inputs(req.queries, req.relevant_chunks)
    total_chars = sum(map(len, req.queries))
    groups = req.chunks_a + req.chunks_b + (req.relevant_chunks or [])
    total_chars += sum(map(len, (chunk for chunks in groups for chunk in chunks)))
    if total_chars > MAX_EVAL_TOTAL_CHARS:
        raise HTTPException(status_code=422, detail="evaluation_payload_too_large")

    # A single reusable helper — the A/B difference is purely in the input data
    # (chunks_a vs chunks_b), not in the scoring strategy.
    async def _score_chunks(q, cs):
        return await asyncio.to_thread(evaluator.score_retrieval_relevance, q, cs)

    async with _evaluation_slot():
        a_relevance = await asyncio.gather(*[_score_chunks(q, cs) for q, cs in zip(req.queries, req.chunks_a)])
        b_relevance = await asyncio.gather(*[_score_chunks(q, cs) for q, cs in zip(req.queries, req.chunks_b)])

    def _ranking_summary(chunks_per_query: List[List[str]]) -> Optional[Dict[str, Any]]:
        if req.relevant_chunks is None:
            return None
        per_query = [
            RAGEvaluator.score_ranking(cs, rel, req.precision_k, req.recall_k)
            for cs, rel in zip(chunks_per_query, req.relevant_chunks)
        ]
        m = max(len(per_query), 1)
        return {
            "precision_at_k": sum(q["precision_at_k"] for q in per_query) / m,
            "recall_at_k": sum(q["recall_at_k"] for q in per_query) / m,
            "mrr": sum(q["reciprocal_rank"] for q in per_query) / m,
            "per_query": per_query,
        }

    a_ranking = _ranking_summary(req.chunks_a)
    b_ranking = _ranking_summary(req.chunks_b)
    a_mean = sum(a_relevance) / max(len(a_relevance), 1)
    b_mean = sum(b_relevance) / max(len(b_relevance), 1)

    # Winner: when ground truth was supplied, decide on ranking quality (precision/recall
    # F1 @k) rather than embedding similarity — that's the whole point of providing labels.
    if a_ranking is not None and b_ranking is not None:
        def _f1(ranking: Dict[str, Any]) -> float:
            p, r = ranking["precision_at_k"], ranking["recall_at_k"]
            return 2 * p * r / (p + r) if (p + r) else 0.0
        winner = "a" if _f1(a_ranking) >= _f1(b_ranking) else "b"
    else:
        winner = "a" if a_mean >= b_mean else "b"

    def _strategy_result(mean_relevance: float, per_query_relevance: List[float],
                          ranking: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        result: Dict[str, Any] = {
            "mean_relevance": mean_relevance,
            "per_query_relevance": per_query_relevance,
        }
        if ranking is not None:
            result["precision_at_k"] = ranking["precision_at_k"]
            result["recall_at_k"] = ranking["recall_at_k"]
            result["mrr"] = ranking["mrr"]
            result["per_query_ranking"] = ranking["per_query"]
        return result

    return {
        "strategy_a": _strategy_result(a_mean, a_relevance, a_ranking),
        "strategy_b": _strategy_result(b_mean, b_relevance, b_ranking),
        "winner": winner,
        "has_ground_truth": req.relevant_chunks is not None,
        "precision_k": req.precision_k,
        "recall_k": req.recall_k,
    }


# Process-wide RAGEvaluator cache keyed by embedding model name —
# /eval/embedding-comparison used to construct a fresh RAGEvaluator (and, with a local
# embedder, reload the model weights) on every request.
_evaluator_cache: Dict[str, RAGEvaluator] = {}
_evaluator_cache_lock = threading.Lock()


def _evaluator_for(embedding_model: str) -> RAGEvaluator:
    ev = _evaluator_cache.get(embedding_model)
    if ev is None:
        with _evaluator_cache_lock:
            ev = _evaluator_cache.get(embedding_model)
            if ev is None:
                ev = RAGEvaluator(embedding_model=embedding_model)
                _evaluator_cache[embedding_model] = ev
    return ev


@app.post("/eval/embedding-comparison")
async def embedding_comparison(req: EmbeddingComparisonRequest) -> Dict[str, Any]:
    if not req.queries:
        raise HTTPException(status_code=400, detail="queries_required")
    if not req.embedding_models or len(req.embedding_models) > 3:
        raise HTTPException(status_code=422, detail="embedding_model_count_out_of_range")
    _validate_eval_inputs(req.queries, req.chunks)
    results: Dict[str, float] = {}

    async def _eval_model(model):
        ev = _evaluator_for(model)
        scores = await asyncio.gather(
            *[asyncio.to_thread(ev.score_retrieval_relevance, q, cs)
              for q, cs in zip(req.queries, req.chunks)]
        )
        return model, sum(scores) / max(len(scores), 1)

    async with _evaluation_slot():
        res = await asyncio.gather(*[_eval_model(m) for m in req.embedding_models])
    for model, score in res:
        results[model] = score

    return {"results": results, "best": max(results, key=results.get) if results else None}


# ─── SPA fallback (must be last) ─────────────────────────────────────────────

@app.get("/{full_path:path}", include_in_schema=False)
async def spa_fallback(full_path: str):
    """Catch-all so direct navigation, refresh, or a bookmarked/shared link to
    any frontend route serves the SPA instead of a raw 404 -- React Router
    then resolves the route client-side. Declared last so every real API/WS
    route above still wins.

    Real static files in frontend/dist/ (favicon, logo, sw.js, ...) are
    served directly rather than falling back to index.html for them.
    """
    root = os.path.dirname(__file__)
    dist = os.path.realpath(os.path.join(root, "frontend", "dist"))
    candidate = os.path.realpath(os.path.join(dist, full_path))
    if candidate.startswith(dist + os.sep) and os.path.isfile(candidate):
        return FileResponse(candidate)
    spa = os.path.join(dist, "index.html")
    if os.path.exists(spa):
        # Same reasoning as the "/" dashboard route above: this document's
        # URL is stable per-route but its content (which JS/CSS bundle it
        # references) changes on every deploy, so it must never be cached
        # long-lived by an intermediate CDN/proxy.
        return FileResponse(spa, headers={"Cache-Control": "no-cache, must-revalidate"})
    raise HTTPException(status_code=404, detail="Not Found")
