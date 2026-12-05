"""AMES proxy: /api/ames/* and /ames/* forwarded to ames-web behind ames:* access."""

import itertools
import json

import flask
import pytest


HAS_REAL_FLASK = hasattr(flask.Flask, "test_client")
if HAS_REAL_FLASK:
    from refiner import refiner_web  # noqa: E402

pytestmark = pytest.mark.skipif(not HAS_REAL_FLASK, reason="Flask integration tests require a real Flask runtime")

AMES_BASE = "http://ames.internal:8096"


class FakeUpstream:
    def __init__(self, status=200, body=b"{}", headers=None, chunks=None):
        self.status_code = status
        self.content = body
        self.headers = dict(headers or {"Content-Type": "application/json"})
        self._chunks = chunks
        self.closed = False
        self.chunks_read = 0

    def iter_content(self, chunk_size=None):
        source = self._chunks if self._chunks is not None else [self.content]
        for chunk in source:
            self.chunks_read += 1
            yield chunk

    def close(self):
        self.closed = True


class Upstream:
    """Stands in for ``requests.request`` and records every outbound call."""

    def __init__(self):
        self.calls = []
        self.responses = []

    def queue(self, response):
        self.responses.append(response)
        return response

    def __call__(self, *args, **kwargs):
        call = dict(kwargs)
        if args:
            call["method"] = args[0]
        if len(args) > 1:
            call["url"] = args[1]
        self.calls.append(call)
        return self.responses.pop(0) if self.responses else FakeUpstream()


def _identity(level=None, *, user="alice", role="user", service_account=False, extra=None):
    payload = {"authenticated": True, "user": user, "role": role, "groups": [role]}
    if service_account:
        payload.update({"identity_type": "service_account", "role": "service_account", "groups": []})
    service_access = dict(extra or {})
    if level:
        service_access["ames"] = {"access_level": level}
    payload["service_access"] = service_access
    return refiner_web._normalize_auth_identity(payload)


@pytest.fixture
def ames(monkeypatch):
    upstream = Upstream()
    monkeypatch.setattr(refiner_web, "AMES_API_BASE", AMES_BASE)
    monkeypatch.setattr(refiner_web, "_ames_sse_active", 0)
    monkeypatch.setattr(refiner_web.user_store, "has_users", lambda: True)
    monkeypatch.setattr(refiner_web.requests, "request", upstream)

    def sign_in(identity):
        user = identity.get("user") if identity else None
        monkeypatch.setattr(refiner_web, "_current_user", lambda: user)
        monkeypatch.setattr(refiner_web, "_current_auth_profile", lambda: identity)
        monkeypatch.setattr(refiner_web, "_current_auth_identity", lambda: identity)

    upstream.sign_in = sign_in
    sign_in(None)
    return upstream


def test_ames_routes_are_registered():
    rules = {rule.rule: rule.methods for rule in refiner_web.app.url_map.iter_rules()}
    assert {"GET", "POST", "HEAD"} <= rules["/api/ames/<path:rest>"]
    assert "/ames" in rules
    assert "/ames/" in rules
    assert "/ames/<path:rest>" in rules


@pytest.mark.parametrize(
    "method,path",
    [
        ("GET", "/api/ames/v1/circuits"),
        ("POST", "/api/ames/v1/circuits"),
        ("GET", "/api/ames/v1/events"),
        ("GET", "/ames/"),
    ],
)
def test_not_configured_answers_503_without_any_outbound_call(ames, monkeypatch, method, path):
    monkeypatch.setattr(refiner_web, "AMES_API_BASE", "")
    # Not signed in either: the 503 comes before the access check.
    with refiner_web.app.test_client() as client:
        response = client.open(path, method=method, json={} if method == "POST" else None)
    assert response.status_code == 503
    if path.startswith("/api/"):
        assert response.get_json() == {"error": "ames_not_configured"}
    assert ames.calls == []


def test_get_requires_sign_in(ames):
    with refiner_web.app.test_client() as client:
        response = client.get("/api/ames/v1/circuits")
    assert response.status_code == 401
    assert response.get_json()["error"] == "unauthorized"
    assert ames.calls == []


def test_get_without_ames_observe_is_forbidden(ames):
    # Ordinary users have refiner:use but no ames grant unless Customers gives one.
    ames.sign_in(_identity())
    with refiner_web.app.test_client() as client:
        response = client.get("/api/ames/v1/circuits")
    assert response.status_code == 403
    assert response.get_json() == {"error": "forbidden", "service": "ames", "required_access": "observe"}
    assert ames.calls == []


def test_get_with_ames_observe_is_proxied_path_preserving(ames):
    ames.sign_in(_identity("observe"))
    ames.queue(FakeUpstream(body=b'[{"id":"c1"}]', headers={"Content-Type": "application/json"}))
    with refiner_web.app.test_client() as client:
        response = client.get("/api/ames/v1/circuits?substrate=pika&limit=5")
    assert response.status_code == 200
    assert response.get_json() == [{"id": "c1"}]
    (call,) = ames.calls
    assert call["method"] == "GET"
    assert call["url"] == f"{AMES_BASE}/api/ames/v1/circuits"
    assert call["params"].to_dict() == {"substrate": "pika", "limit": "5"}
    assert call["allow_redirects"] is False
    assert call["timeout"] == refiner_web.AMES_TIMEOUT


def test_head_needs_only_observe(ames):
    ames.sign_in(_identity("observe"))
    with refiner_web.app.test_client() as client:
        response = client.head("/api/ames/v1/circuits/c1")
    assert response.status_code == 200
    assert ames.calls[0]["method"] == "HEAD"


def test_post_requires_ames_use(ames):
    ames.sign_in(_identity("observe"))
    with refiner_web.app.test_client() as client:
        response = client.post("/api/ames/v1/circuits", json={"schema": 1})
    assert response.status_code == 403
    assert response.get_json()["required_access"] == "use"
    assert ames.calls == []


def test_post_with_ames_use_forwards_body(ames):
    ames.sign_in(_identity("use"))
    ames.queue(FakeUpstream(status=201, body=b'{"id":"c9"}'))
    record = {"schema": 1, "id": "c9"}
    with refiner_web.app.test_client() as client:
        response = client.post("/api/ames/v1/circuits", json=record)
    assert response.status_code == 201
    (call,) = ames.calls
    assert call["method"] == "POST"
    assert call["url"] == f"{AMES_BASE}/api/ames/v1/circuits"
    assert json.loads(call["data"]) == record
    assert call["headers"]["Content-Type"] == "application/json"


def test_pending_202_is_passed_through(ames):
    ames.sign_in(_identity("observe"))
    ames.queue(FakeUpstream(status=202, body=b'{"status":"pending"}'))
    with refiner_web.app.test_client() as client:
        response = client.get("/api/ames/v1/circuits/c1/waveforms?periods=4")
    assert response.status_code == 202
    assert response.get_json() == {"status": "pending"}
    assert ames.calls[0]["url"] == f"{AMES_BASE}/api/ames/v1/circuits/c1/waveforms"


def test_upstream_error_statuses_are_passed_through(ames):
    ames.sign_in(_identity("observe"))
    ames.queue(FakeUpstream(status=404, body=b'{"error":"not_found"}'))
    with refiner_web.app.test_client() as client:
        response = client.get("/api/ames/v1/circuits/missing")
    assert response.status_code == 404
    assert response.get_json() == {"error": "not_found"}


@pytest.mark.parametrize(
    "path",
    [
        "/api/ames/v1/../../healthz",
        "/api/ames/v1/%2e%2e/metrics",
        "/api/ames/v1/circuits%2Fc1",
        "/api/ames/v1/circuits/a%5Cb",
        "/api/ames/v1/circuits/a\\b",
        "/api/ames/v1/circuits/a;b",
        "/api/ames/v1/circuits/a%20b",
        "/api/ames/v1/./circuits",
        "/api/ames/v1/circuits/c1..x",
        "/ames/../api/ames/v1/capacity",
        "/ames/assets/%2e%2e/x",
    ],
)
def test_unsafe_forward_paths_are_rejected(ames, path):
    ames.sign_in(_identity("control"))
    with refiner_web.app.test_client() as client:
        response = client.get(path)
    assert response.status_code == 400
    assert ames.calls == []


def test_body_over_two_mib_is_refused(ames):
    ames.sign_in(_identity("use"))
    body = b"x" * (refiner_web.AMES_MAX_BODY_BYTES + 1)
    with refiner_web.app.test_client() as client:
        response = client.post("/api/ames/v1/circuits", data=body, content_type="application/json")
    assert response.status_code == 413
    assert response.get_json()["error"] == "payload_too_large"
    assert ames.calls == []


def test_body_at_the_cap_is_forwarded(ames):
    ames.sign_in(_identity("use"))
    body = b" " * (refiner_web.AMES_MAX_BODY_BYTES - 2) + b"{}"
    with refiner_web.app.test_client() as client:
        response = client.post("/api/ames/v1/circuits", data=body, content_type="application/json")
    assert response.status_code == 200
    assert len(ames.calls[0]["data"]) == refiner_web.AMES_MAX_BODY_BYTES


def test_circuit_ingest_requires_json(ames):
    ames.sign_in(_identity("use"))
    with refiner_web.app.test_client() as client:
        response = client.post("/api/ames/v1/circuits", data="schema=1", content_type="application/x-www-form-urlencoded")
    assert response.status_code == 415
    assert ames.calls == []


def test_credentials_are_forwarded_and_upstream_cookies_dropped(ames):
    ames.sign_in(_identity("observe"))
    ames.queue(
        FakeUpstream(
            body=b"* SPICE",
            headers={"Content-Type": "text/plain", "Set-Cookie": "nm_refiner_session=evil; Path=/"},
        )
    )
    with refiner_web.app.test_client() as client:
        client.set_cookie("nm_customers_session", "abc123")
        response = client.get(
            "/api/ames/v1/circuits/c1/netlist",
            headers={"Authorization": "Bearer customers-token"},
        )
    assert response.status_code == 200
    assert response.data == b"* SPICE"
    assert "Set-Cookie" not in response.headers
    headers = ames.calls[0]["headers"]
    assert headers["Authorization"] == "Bearer customers-token"
    assert "nm_customers_session=abc123" in headers["Cookie"]


def test_service_account_needs_an_explicit_ames_grant(ames):
    # No refiner access at all: the AMES routes must not demand refiner:use.
    ames.sign_in(_identity(user="fpaa-orchestrator", service_account=True))
    with refiner_web.app.test_client() as client:
        denied = client.post("/api/ames/v1/circuits", json={"schema": 1})
    assert denied.status_code == 403
    assert denied.get_json()["service"] == "ames"

    ames.sign_in(_identity("use", user="fpaa-orchestrator", service_account=True))
    with refiner_web.app.test_client() as client:
        allowed = client.post("/api/ames/v1/circuits", json={"schema": 1})
    assert allowed.status_code == 200
    assert len(ames.calls) == 1


def test_admin_holds_ames_control_by_default():
    identity = refiner_web._normalize_auth_identity({"authenticated": True, "user": "root", "role": "admin"})
    assert refiner_web._identity_has_service_access(identity, "ames", "control")
    user = refiner_web._normalize_auth_identity({"authenticated": True, "user": "bob", "role": "user"})
    assert not refiner_web._identity_has_service_access(user, "ames", "observe")


def _event_stream(chunks):
    return FakeUpstream(headers={"Content-Type": "text/event-stream"}, chunks=chunks)


def test_events_are_streamed_chunk_by_chunk(ames):
    ames.sign_in(_identity("observe"))
    chunks = [b"event: circuit\ndata: {\"id\":\"c1\"}\n\n", b": keep-alive\n\n", b"event: job\ndata: {}\n\n"]
    upstream = ames.queue(_event_stream(chunks))
    with refiner_web.app.test_client() as client:
        response = client.get(
            "/api/ames/v1/events",
            headers={"Authorization": "Bearer t", "Last-Event-ID": "41"},
            buffered=False,
        )
        assert response.status_code == 200
        assert response.mimetype == "text/event-stream"
        assert response.headers["X-Accel-Buffering"] == "no"
        assert response.headers["Cache-Control"] == "no-cache"
        assert "Content-Length" not in response.headers
        received = list(response.response)
        response.close()
    assert b"".join(received) == b"".join(chunks)
    assert upstream.closed
    assert refiner_web._ames_sse_active == 0
    (call,) = ames.calls
    assert call["url"] == f"{AMES_BASE}/api/ames/v1/events"
    assert call["stream"] is True
    assert call["headers"]["Authorization"] == "Bearer t"
    assert call["headers"]["Last-Event-ID"] == "41"
    assert call["headers"]["Accept"] == "text/event-stream"


def test_open_stream_holds_a_slot_until_closed(ames):
    ames.sign_in(_identity("observe"))
    upstream = ames.queue(_event_stream(itertools.repeat(b": keep-alive\n\n")))
    client = refiner_web.app.test_client()
    response = client.get("/api/ames/v1/events", buffered=False)
    assert response.status_code == 200
    assert refiner_web._ames_sse_active == 1
    # The client goes away mid-stream (the upstream never ends by itself):
    # the slot and the upstream connection are still released.
    response.close()
    assert upstream.closed
    assert refiner_web._ames_sse_active == 0


def test_stream_closed_before_first_read_is_released(ames):
    upstream = ames.queue(_event_stream([b"data: {}\n\n"]))
    with refiner_web.app.test_request_context("/api/ames/v1/events"):
        response = refiner_web._ames_proxy_event_stream("/api/ames/v1/events")
        assert refiner_web._ames_sse_active == 1
        response.close()
    assert upstream.chunks_read == 0
    assert upstream.closed
    assert refiner_web._ames_sse_active == 0


def test_event_streams_are_capped(ames, monkeypatch):
    monkeypatch.setattr(refiner_web, "AMES_SSE_MAX_STREAMS", 2)
    monkeypatch.setattr(refiner_web, "_ames_sse_active", 2)  # two streams already open
    ames.sign_in(_identity("observe"))
    with refiner_web.app.test_client() as client:
        refused = client.get("/api/ames/v1/events")
    assert refused.status_code == 503
    assert refused.get_json() == {"error": "ames_stream_capacity", "max_streams": 2}
    assert refused.headers["Retry-After"] == "5"
    assert ames.calls == []
    assert refiner_web._ames_sse_active == 2

    monkeypatch.setattr(refiner_web, "_ames_sse_active", 1)  # one of them ended
    ames.queue(_event_stream([b"data: {}\n\n"]))
    with refiner_web.app.test_client() as client:
        admitted = client.get("/api/ames/v1/events")
    assert admitted.status_code == 200
    assert admitted.data == b"data: {}\n\n"
    assert refiner_web._ames_sse_active == 1


def test_event_stream_ends_at_max_lifetime(ames, monkeypatch):
    monkeypatch.setattr(refiner_web, "AMES_SSE_MAX_SECONDS", 0.0)
    ames.sign_in(_identity("observe"))
    upstream = ames.queue(_event_stream(itertools.repeat(b": keep-alive\n\n")))
    with refiner_web.app.test_client() as client:
        response = client.get("/api/ames/v1/events")
    assert response.status_code == 200
    assert response.data == b": keep-alive\n\n"
    assert upstream.chunks_read == 1
    assert upstream.closed
    assert refiner_web._ames_sse_active == 0


def test_event_stream_relays_upstream_errors(ames):
    ames.sign_in(_identity("observe"))
    upstream = ames.queue(FakeUpstream(status=403, body=b'{"error":"forbidden"}'))
    with refiner_web.app.test_client() as client:
        response = client.get("/api/ames/v1/events")
    assert response.status_code == 403
    assert response.get_json() == {"error": "forbidden"}
    assert upstream.closed
    assert refiner_web._ames_sse_active == 0


def test_event_stream_connect_failure_releases_slot(ames, monkeypatch):
    ames.sign_in(_identity("observe"))

    def refuse(*args, **kwargs):
        raise refiner_web.requests.ConnectionError("refused")

    monkeypatch.setattr(refiner_web.requests, "request", refuse)
    with refiner_web.app.test_client() as client:
        response = client.get("/api/ames/v1/events")
    assert response.status_code == 503
    assert response.get_json() == {"error": "upstream_unavailable"}
    assert refiner_web._ames_sse_active == 0


def test_event_stream_requires_observe(ames):
    ames.sign_in(_identity())
    with refiner_web.app.test_client() as client:
        response = client.get("/api/ames/v1/events")
    assert response.status_code == 403
    assert ames.calls == []
    assert refiner_web._ames_sse_active == 0


def test_bare_ames_redirects_to_trailing_slash(ames):
    with refiner_web.app.test_client() as client:
        response = client.get("/ames", follow_redirects=False)
        with_query = client.get("/ames?circuit=c1", follow_redirects=False)
    assert response.status_code == 308
    assert response.headers["Location"].endswith("/ames/")
    assert with_query.headers["Location"].endswith("/ames/?circuit=c1")
    assert ames.calls == []


def test_ui_redirects_to_login_when_signed_out(ames):
    with refiner_web.app.test_client() as client:
        response = client.get("/ames/", follow_redirects=False)
    assert response.status_code == 302
    location = response.headers["Location"]
    assert "/login" in location
    assert "next=/ames/" in location or "next=%2Fames%2F" in location
    assert ames.calls == []


def test_ui_without_observe_is_forbidden(ames):
    ames.sign_in(_identity())
    with refiner_web.app.test_client() as client:
        response = client.get("/ames/")
    assert response.status_code == 403
    assert ames.calls == []


@pytest.mark.parametrize(
    "path,upstream_path",
    [("/ames/", "/ames/"), ("/ames/assets/app.js", "/ames/assets/app.js")],
)
def test_ui_is_proxied_path_preserving(ames, path, upstream_path):
    ames.sign_in(_identity("observe"))
    ames.queue(FakeUpstream(body=b"<!doctype html>", headers={"Content-Type": "text/html; charset=utf-8"}))
    with refiner_web.app.test_client() as client:
        response = client.get(path)
    assert response.status_code == 200
    assert response.mimetype == "text/html"
    assert ames.calls[0]["url"] == f"{AMES_BASE}{upstream_path}"


def test_ui_accepts_only_get_and_head(ames):
    ames.sign_in(_identity("control"))
    with refiner_web.app.test_client() as client:
        response = client.post("/ames/", json={})
    assert response.status_code == 405
    assert ames.calls == []


def test_health_lists_ames_integration(monkeypatch):
    with refiner_web.app.test_request_context("/api/health"):
        monkeypatch.setattr(refiner_web, "AMES_API_BASE", AMES_BASE)
        enabled = refiner_web.health().get_json()["service_integrations"]["ames"]
        monkeypatch.setattr(refiner_web, "AMES_API_BASE", "")
        disabled = refiner_web.health().get_json()["service_integrations"]["ames"]
    assert enabled == {"enabled": True, "base_url": AMES_BASE}
    assert disabled == {"enabled": False, "base_url": None}


@pytest.mark.parametrize("level,configured,shown", [("observe", True, True), (None, True, False), ("observe", False, False)])
def test_control_room_nav_shows_ames_only_when_usable(ames, monkeypatch, level, configured, shown):
    if not configured:
        monkeypatch.setattr(refiner_web, "AMES_API_BASE", "")
    ames.sign_in(_identity(level))
    with refiner_web.app.test_client() as client:
        response = client.get("/")
    assert response.status_code == 200
    assert ('href="/ames/">AMES</a>' in response.get_data(as_text=True)) is shown
