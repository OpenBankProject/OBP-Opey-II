"""The /monitoring log cache and Telemetry a monitor such as Senti reads, guarded by OBP Roles."""
import logging

import pytest
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from utils import monitoring


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monitoring.clear()
    monitoring.start("test")
    monkeypatch.setenv("OBP_BASE_URL", "http://obp.example")
    yield
    monitoring.clear()


def allow_roles(monkeypatch, allowed):
    """OBP-API allows the token exactly the Roles in `allowed`; returns the Roles it was asked about."""
    asked = []

    async def check_role(obp_base_url, token, role):
        asked.append(role)
        return "allowed" if role in allowed else "forbidden"

    monkeypatch.setattr(monitoring, "_check_role", check_role)
    return asked


def client():
    async def item(request):
        return PlainTextResponse("item")

    app = Starlette(routes=[
        Route("/items/{item_id}", item),
        Route("/monitoring/log-cache/{level}", monitoring.log_cache_endpoint),
        Route("/monitoring/telemetry", monitoring.telemetry_endpoint),
    ], middleware=[Middleware(monitoring.RequestTelemetry)])
    return TestClient(app)


BEARER = {"Authorization": "Bearer some-token"}


def test_log_lines_are_kept_newest_first_in_sentis_python_layout():
    log = logging.getLogger("some.module")
    log.setLevel(logging.INFO)
    log.info("first")
    log.warning("second")
    entries = monitoring.log_tail("all")["entries"]
    assert [e["level"] for e in entries] == ["WARNING", "INFO"]
    assert entries[0]["message"].endswith(" WARNING some.module: second")
    assert monitoring.log_tail("info")["entries"][0]["message"].endswith(" INFO some.module: first")


def test_a_logged_exception_keeps_its_traceback_and_critical_is_kept_with_error():
    log = logging.getLogger("some.module")
    try:
        raise ValueError("bad value")
    except ValueError:
        log.exception("it failed")
    log.critical("down")
    errors = monitoring.log_tail("error")["entries"]
    assert errors[0]["message"].endswith("some.module: down")
    assert errors[1]["message"].splitlines()[-1] == "ValueError: bad value"


def test_limit_and_offset_page_through_the_lines():
    for n in range(5):
        monitoring.record_line("info", f"line {n}")
    assert [e["message"] for e in monitoring.log_tail("info", limit=2, offset=1)["entries"]] == ["line 3", "line 2"]


def test_the_log_cache_needs_a_bearer_token():
    assert client().get("/monitoring/log-cache/error").status_code == 401


def test_the_log_cache_of_a_level_accepts_its_own_role_or_the_all_role(monkeypatch):
    asked = allow_roles(monkeypatch, {"CanGetSystemLogCacheAll"})
    monitoring.record_line("error", "boom")
    response = client().get("/monitoring/log-cache/error?limit=10", headers=BEARER)
    assert response.status_code == 200
    assert response.json()["entries"][0]["message"] == "boom"
    assert asked == ["CanGetSystemLogCacheError", "CanGetSystemLogCacheAll"]


def test_without_the_roles_the_log_cache_is_refused_naming_them(monkeypatch):
    allow_roles(monkeypatch, set())
    response = client().get("/monitoring/log-cache/warning", headers=BEARER)
    assert response.status_code == 403
    assert response.json() == {"error": "Requires one of the Roles: CanGetSystemLogCacheWarning, CanGetSystemLogCacheAll"}


def test_an_unknown_level_is_not_found():
    assert client().get("/monitoring/log-cache/loud", headers=BEARER).status_code == 404


def test_telemetry_times_requests_by_route_template_and_names_the_commit(monkeypatch):
    allow_roles(monkeypatch, {"CanGetTelemetry"})
    monkeypatch.setenv("GIT_COMMIT", "abc123")
    monitoring.start("test")
    http = client()
    http.get("/items/1")
    http.get("/items/2")
    monitoring.record_obp_api_call(404, 0.2)
    monitoring.record_obp_api_call(None, 0.1)
    report = http.get("/monitoring/telemetry", headers=BEARER).json()
    assert report["git_commit"] == "abc123"
    assert report["api_instance_id"].startswith("obp-test_")
    meters = {(m["name"], tuple(sorted(m["tags"].items()))): m for m in report["meters"]}
    items = meters[("test.http.requests", (("method", "GET"), ("route", "/items/{item_id}"), ("status", "2xx")))]
    assert items["measurements"]["count"] == 2
    assert ("test.obp_api.calls", (("outcome", "4xx"),)) in meters
    assert ("test.obp_api.calls", (("outcome", "network_error"),)) in meters
    assert any(m["name"] == "process.uptime" for m in report["meters"])


def test_telemetry_needs_can_get_telemetry(monkeypatch):
    allow_roles(monkeypatch, set())
    response = client().get("/monitoring/telemetry", headers=BEARER)
    assert response.status_code == 403
    assert response.json() == {"error": "Requires one of the Roles: CanGetTelemetry"}
