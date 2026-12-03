"""This app's log cache and Telemetry, for a monitor such as Senti, in the shape OBP-API and the other OBP apps serve them.

GET /monitoring/log-cache/LEVEL (LEVEL one of trace, debug, info, warning, error, all) returns the app's recent log lines, newest first, as {"entries": [{"level", "message", "timestamp"}]}. GET /monitoring/telemetry returns how the app is running, in the shape of OBP-API's GET /obp/v7.0.0/management/telemetry. Both are guarded by the Roles OBP-API's own log cache and Telemetry endpoints need: the caller sends an OBP-API token as a Bearer header, and OBP-API says, through GET /obp/v7.0.0/banks/SYS/my/roles/ROLE_NAME, whether that token may use the Role.

Each kept line reads `time LEVEL logger: message`, with a logged exception's traceback on the lines after it, whatever layout the app's own console output uses. Like OBP-API's Telemetry, nothing here records who made a call.
"""

import hashlib
import logging
import os
import subprocess
import threading
import time
import uuid
from collections import deque
from pathlib import Path

import httpx
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Match

logger = logging.getLogger(__name__)

LOG_LEVELS = ("trace", "debug", "info", "warning", "error")
MAX_PER_LEVEL = 1000
MAX_MESSAGE_LENGTH = 4000
ROLE_CHECK_TTL_SECONDS = 60
MAX_CACHED_ROLE_CHECKS = 1000

_lock = threading.Lock()
_by_level = {level: deque(maxlen=MAX_PER_LEVEL) for level in LOG_LEVELS}
_every_level = deque(maxlen=MAX_PER_LEVEL * len(LOG_LEVELS))
_timers: dict[tuple, dict] = {}
_role_checks: dict[str, tuple[str, float]] = {}
_app_name = "app"
_instance_id = f"obp-app_{uuid.uuid4()}"
_started = time.monotonic()
_git_commit = ""


def _cache_level(levelno: int) -> str:
    """The log cache level of a Python logging level: CRITICAL is kept with ERROR, and nothing is TRACE."""
    if levelno >= logging.ERROR:
        return "error"
    if levelno >= logging.WARNING:
        return "warning"
    if levelno >= logging.INFO:
        return "info"
    return "debug"


class LogCacheHandler(logging.Handler):
    """Keeps every log record the root logger passes on, as well as the app writing it as before."""

    def __init__(self):
        super().__init__()
        self.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            record_line(_cache_level(record.levelno), self.format(record), record.created)
        except Exception:
            # Never let keeping a line break the logging itself
            pass


def record_line(level: str, message: str, created: float | None = None) -> None:
    """Keep one line at one level, newest first."""
    entry = {"level": level.upper(), "message": message[:MAX_MESSAGE_LENGTH],
             "timestamp": int((created if created is not None else time.time()) * 1000)}
    with _lock:
        _by_level[level].appendleft(entry)
        _every_level.appendleft(entry)


def log_tail(level: str, limit: int | None = None, offset: int | None = None) -> dict:
    """The kept lines of one level, or of every level, newest first."""
    with _lock:
        entries = list(_every_level if level == "all" else _by_level[level])
    start = offset or 0
    return {"entries": entries[start:None if limit is None else start + limit]}


def clear() -> None:
    """Forget the kept lines, timings and Role checks (for tests)."""
    with _lock:
        for entries in _by_level.values():
            entries.clear()
        _every_level.clear()
        _timers.clear()
    _role_checks.clear()


def _commit_of_checkout() -> str:
    """The commit of the checkout this code runs from, when it runs from one."""
    try:
        return subprocess.run(["git", "rev-parse", "HEAD"], cwd=Path(__file__).parent, capture_output=True,
                              text=True, timeout=5).stdout.strip()
    except Exception:
        return ""


def start(app_name: str) -> None:
    """Name the app (opey, mcp) in its meters and Telemetry, and start keeping its log lines. The commit is GIT_COMMIT, which a container image sets when it is built, or else the checkout's."""
    global _app_name, _instance_id, _git_commit
    _app_name = app_name
    _instance_id = f"obp-{app_name}_{uuid.uuid4()}"
    _git_commit = os.getenv("GIT_COMMIT", "").strip() or _commit_of_checkout()
    root = logging.getLogger()
    if not any(isinstance(handler, LogCacheHandler) for handler in root.handlers):
        root.addHandler(LogCacheHandler())


def record_timing(name: str, tags: dict[str, str], seconds: float) -> None:
    """Count one timed event under its name and tags."""
    key = (name, tuple(sorted(tags.items())))
    with _lock:
        timer = _timers.setdefault(key, {"name": name, "tags": dict(tags), "count": 0, "total": 0.0, "max": 0.0})
        timer["count"] += 1
        timer["total"] += seconds
        timer["max"] = max(timer["max"], seconds)


def record_obp_api_call(status: int | None, seconds: float) -> None:
    """Time one call this app made to OBP-API, by its outcome: the status class, or network_error without a response."""
    outcome = f"{status // 100}xx" if status is not None else "network_error"
    record_timing(f"{_app_name}.obp_api.calls", {"outcome": outcome}, seconds)


def _route_of(scope: dict) -> str:
    """The route a request matched (its template, so ids in paths do not each become a meter), or unmatched."""
    app = scope.get("app")
    for route in getattr(getattr(app, "router", None), "routes", None) or getattr(app, "routes", None) or []:
        match, _ = route.matches(scope)
        if match == Match.FULL:
            return getattr(route, "path", "unmatched")
    return "unmatched"


class RequestTelemetry:
    """ASGI middleware timing every HTTP request by method, route and status class, until its response is sent."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        started = time.perf_counter()
        status = {"class": "error"}

        async def send_and_note_status(message):
            if message["type"] == "http.response.start":
                status["class"] = f"{message['status'] // 100}xx"
            await send(message)

        try:
            await self.app(scope, receive, send_and_note_status)
        finally:
            record_timing(f"{_app_name}.http.requests",
                          {"method": scope["method"], "route": _route_of(scope), "status": status["class"]},
                          time.perf_counter() - started)


def _rss_bytes() -> int | None:
    """The process's resident memory, where /proc says it."""
    try:
        return int(Path("/proc/self/statm").read_text().split()[1]) * os.sysconf("SC_PAGE_SIZE")
    except Exception:
        return None


# Functions that add the app's own meters to the Telemetry (Opey adds the model it uses)
_meter_sources: list = []


def add_meter_source(source) -> None:
    """Add meters to every Telemetry report: `source()` returns a list of meters in the report's shape."""
    _meter_sources.append(source)


def telemetry_report(name_prefix: str | None = None) -> dict:
    """How the app is running, in the shape of OBP-API's Telemetry."""
    with _lock:
        meters = [{"name": t["name"], "type": "timer", "base_unit": "seconds", "tags": t["tags"],
                   "measurements": {"count": t["count"], "total_time": t["total"], "max": t["max"]}}
                  for t in _timers.values()]
    for source in _meter_sources:
        try:
            meters.extend(source())
        except Exception as error:
            logger.warning(f"A Telemetry meter source failed: {type(error).__name__}: {error}")
    meters.append({"name": "process.uptime", "type": "gauge", "base_unit": "seconds", "tags": {},
                   "measurements": {"value": time.monotonic() - _started}})
    if (rss := _rss_bytes()) is not None:
        meters.append({"name": "process.memory.rss", "type": "gauge", "base_unit": "bytes", "tags": {},
                       "measurements": {"value": rss}})
    meters = [m for m in meters if not name_prefix or m["name"].startswith(name_prefix)]
    meters.sort(key=lambda m: m["name"] + repr(sorted(m["tags"].items())))
    return {"api_instance_id": _instance_id, "git_commit": _git_commit, "meters": meters}


async def _check_role(obp_base_url: str, token: str, role: str) -> str:
    """allowed, unauthorized or forbidden: what OBP-API says about the token and one Role."""
    async with httpx.AsyncClient(timeout=10) as client:
        response = await client.get(f"{obp_base_url}/obp/v7.0.0/banks/SYS/my/roles/{role}",
                                    headers={"Authorization": f"Bearer {token}"})
    if response.status_code == 401:
        return "unauthorized"
    if response.status_code == 404:
        logger.warning("Role check: OBP-API does not know %s, or has no /my/roles endpoint", role)
    if not response.is_success:
        return "forbidden"
    return "allowed" if response.json().get("allowed") is True else "forbidden"


async def token_may_use_any_role(obp_base_url: str, token: str, roles: list[str]) -> str:
    """allowed if the token may use any one of the Roles, as an OBP-API endpoint needing any of them would decide. Answers are kept for a minute."""
    key = hashlib.sha256(token.encode()).hexdigest() + ":" + ",".join(roles)
    now = time.monotonic()
    if (cached := _role_checks.get(key)) and now - cached[1] < ROLE_CHECK_TTL_SECONDS:
        return cached[0]
    result = "forbidden"
    for role in roles:
        result = await _check_role(obp_base_url, token, role)
        if result != "forbidden":
            break
    if len(_role_checks) >= MAX_CACHED_ROLE_CHECKS:
        _role_checks.clear()
    _role_checks[key] = (result, now)
    return result


async def _refuse_unless_any_role(request: Request, roles: list[str]) -> JSONResponse | None:
    """None if the request's Bearer token may use any of the Roles, otherwise the response refusing it."""
    header = request.headers.get("authorization", "")
    token = header[len("Bearer "):].strip() if header.startswith("Bearer ") else ""
    if not token:
        return JSONResponse({"error": "Send a Bearer token from OBP-API"}, status_code=401)
    obp_base_url = os.getenv("OBP_BASE_URL", "").rstrip("/")
    if not obp_base_url:
        return JSONResponse({"error": "OBP_BASE_URL is not set"}, status_code=503)
    try:
        result = await token_may_use_any_role(obp_base_url, token, roles)
    except Exception as e:
        logger.error("Role check: could not ask OBP-API: %s", e)
        return JSONResponse({"error": "Could not check the token with OBP-API"}, status_code=503)
    if result == "allowed":
        return None
    if result == "unauthorized":
        return JSONResponse({"error": "OBP-API did not accept the token"}, status_code=401)
    return JSONResponse({"error": f"Requires one of the Roles: {', '.join(roles)}"}, status_code=403)


def _non_negative_int(value: str | None) -> int | None:
    return int(value) if value is not None and value.isdigit() else None


async def log_cache_endpoint(request: Request) -> JSONResponse:
    """GET /monitoring/log-cache/{level}"""
    level = request.path_params["level"]
    if level != "all" and level not in LOG_LEVELS:
        return JSONResponse({"error": f"Unknown log level: {level}"}, status_code=404)
    roles = (["CanGetSystemLogCacheAll"] if level == "all"
             else [f"CanGetSystemLogCache{level.capitalize()}", "CanGetSystemLogCacheAll"])
    if refused := await _refuse_unless_any_role(request, roles):
        return refused
    return JSONResponse(log_tail(level, _non_negative_int(request.query_params.get("limit")),
                                 _non_negative_int(request.query_params.get("offset"))))


async def telemetry_endpoint(request: Request) -> JSONResponse:
    """GET /monitoring/telemetry, optionally ?name_prefix=..."""
    if refused := await _refuse_unless_any_role(request, ["CanGetTelemetry"]):
        return refused
    return JSONResponse(telemetry_report(request.query_params.get("name_prefix")))
