import http.client
import json
import threading


def _request(server, method, path, body=None, headers=None):
    host, port = server.server_address[:2]
    conn = http.client.HTTPConnection(host, port, timeout=5)
    payload = None if body is None else json.dumps(body).encode("utf-8")
    request_headers = dict(headers or {})
    if payload is not None:
        request_headers.setdefault("Content-Type", "application/json")
    conn.request(method, path, body=payload, headers=request_headers)
    resp = conn.getresponse()
    raw = resp.read()
    conn.close()
    parsed = json.loads(raw.decode("utf-8")) if raw else None
    return resp.status, parsed


def _serve(server):
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return thread


def test_http_mcp_handles_initialize(monkeypatch):
    monkeypatch.delenv("MEMPALACE_HTTP_BEARER_TOKEN", raising=False)
    monkeypatch.setenv("MEMPALACE_HTTP_PATH", "/mcp")
    from mempalace.http_mcp import create_server

    server = create_server("127.0.0.1", 0)
    thread = _serve(server)
    try:
        status, body = _request(
            server,
            "POST",
            "/mcp",
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        )
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()

    assert status == 200
    assert body["jsonrpc"] == "2.0"
    assert body["id"] == 1
    assert body["result"]["serverInfo"]["name"] == "mempalace"


def test_http_mcp_rejects_missing_or_invalid_bearer_before_dispatch(monkeypatch):
    monkeypatch.setenv("MEMPALACE_HTTP_BEARER_TOKEN", "secret")
    monkeypatch.setenv("MEMPALACE_HTTP_PATH", "/mcp")
    from mempalace import http_mcp

    def fail_dispatch(_request):
        raise AssertionError("handle_request should not run before HTTP auth")

    monkeypatch.setattr(http_mcp.mcp_server, "handle_request", fail_dispatch)
    server = http_mcp.create_server("127.0.0.1", 0)
    thread = _serve(server)
    try:
        missing_status, missing_body = _request(
            server,
            "POST",
            "/mcp",
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        )
        invalid_status, invalid_body = _request(
            server,
            "POST",
            "/mcp",
            {"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {}},
            {"Authorization": "Bearer wrong"},
        )
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()

    assert missing_status == 401
    assert missing_body == {"error": "unauthorized"}
    assert invalid_status == 401
    assert invalid_body == {"error": "unauthorized"}


def test_http_mcp_accepts_valid_bearer(monkeypatch):
    monkeypatch.setenv("MEMPALACE_HTTP_BEARER_TOKEN", "secret")
    monkeypatch.setenv("MEMPALACE_HTTP_PATH", "/mcp")
    from mempalace import http_mcp

    monkeypatch.setattr(
        http_mcp.mcp_server,
        "handle_request",
        lambda request: {"jsonrpc": "2.0", "id": request["id"], "result": {"ok": True}},
    )
    server = http_mcp.create_server("127.0.0.1", 0)
    thread = _serve(server)
    try:
        status, body = _request(
            server,
            "POST",
            "/mcp",
            {"jsonrpc": "2.0", "id": 3, "method": "ping"},
            {"Authorization": "Bearer secret"},
        )
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()

    assert status == 200
    assert body == {"jsonrpc": "2.0", "id": 3, "result": {"ok": True}}


def test_http_healthz_does_not_dispatch_or_open_collection(monkeypatch):
    from mempalace import http_mcp

    def fail_dispatch(_request):
        raise AssertionError("healthz should not dispatch MCP")

    def fail_collection(*_args, **_kwargs):
        raise AssertionError("healthz should not open palace collection")

    monkeypatch.setattr(http_mcp.mcp_server, "handle_request", fail_dispatch)
    monkeypatch.setattr(http_mcp.mcp_server, "_get_collection", fail_collection)
    server = http_mcp.create_server("127.0.0.1", 0)
    thread = _serve(server)
    try:
        status, body = _request(server, "GET", "/healthz")
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()

    assert status == 200
    assert body == {"ok": True}


def test_mcp_entrypoint_delegates_to_http_transport(monkeypatch):
    monkeypatch.setenv("MEMPALACE_TRANSPORT", "http")
    from mempalace import http_mcp, mcp_server

    called = []
    monkeypatch.setattr(http_mcp, "main", lambda: called.append("http"))

    mcp_server.main()

    assert called == ["http"]


def _call(http_mcp, monkeypatch, headers):
    monkeypatch.setattr(
        http_mcp.mcp_server,
        "handle_request",
        lambda request: {"jsonrpc": "2.0", "id": request["id"], "result": {"ok": True}},
    )
    server = http_mcp.create_server("127.0.0.1", 0)
    thread = _serve(server)
    try:
        status, _ = _request(
            server, "POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "ping"}, headers
        )
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()
    return status


def test_bearer_from_file_is_reread_so_rotation_needs_no_restart(monkeypatch, tmp_path):
    key_file = tmp_path / "bearer"
    key_file.write_text("first\n")
    monkeypatch.setenv("MEMPALACE_HTTP_BEARER_TOKEN_FILE", str(key_file))
    monkeypatch.delenv("MEMPALACE_HTTP_BEARER_TOKEN", raising=False)
    monkeypatch.setenv("MEMPALACE_HTTP_PATH", "/mcp")
    from mempalace import http_mcp

    assert _call(http_mcp, monkeypatch, {"Authorization": "Bearer first"}) == 200
    key_file.write_text("second\n")
    assert _call(http_mcp, monkeypatch, {"Authorization": "Bearer first"}) == 401
    assert _call(http_mcp, monkeypatch, {"Authorization": "Bearer second"}) == 200


def test_unreadable_or_empty_bearer_file_denies_everything(monkeypatch, tmp_path):
    monkeypatch.delenv("MEMPALACE_HTTP_BEARER_TOKEN", raising=False)
    monkeypatch.setenv("MEMPALACE_HTTP_PATH", "/mcp")
    from mempalace import http_mcp

    monkeypatch.setenv("MEMPALACE_HTTP_BEARER_TOKEN_FILE", str(tmp_path / "missing"))
    assert _call(http_mcp, monkeypatch, {}) == 401
    assert _call(http_mcp, monkeypatch, {"Authorization": "Bearer "}) == 401
    empty = tmp_path / "empty"
    empty.write_text("\n")
    monkeypatch.setenv("MEMPALACE_HTTP_BEARER_TOKEN_FILE", str(empty))
    assert _call(http_mcp, monkeypatch, {}) == 401


def test_query_secret_from_file_rotates_and_fails_closed(monkeypatch, tmp_path):
    import hmac as hmac_module
    import time

    from mempalace import http_mcp

    secret_file = tmp_path / "query"
    secret_file.write_text("one\n")
    monkeypatch.setenv("MEMPALACE_HTTP_QUERY_SECRET_FILE", str(secret_file))
    exp = str(int(time.time()) + 600)
    sig = hmac_module.new(b"one", exp.encode(), "sha256").hexdigest()
    params = {"token": [f"{exp}.{sig}"]}
    assert http_mcp._query_authorized(params) is True
    secret_file.write_text("two\n")
    assert http_mcp._query_authorized(params) is False
    secret_file.unlink()
    assert http_mcp._query_authorized(params) is False


def test_wildcard_context_wing_allows_any_write_and_has_no_default_search_wing(monkeypatch):
    from mempalace import http_mcp

    monkeypatch.setenv("MEMPALACE_CONTEXT_WINGS", "*")
    assert http_mcp._writable_wing("anything") is True
    assert http_mcp._writable_wing("") is False
    assert http_mcp._default_wing() is None
    monkeypatch.setenv("MEMPALACE_CONTEXT_WINGS", "projects")
    assert http_mcp._writable_wing("other") is False
    assert http_mcp._default_wing() == "projects"


def test_guide_file_replaces_operating_guide_and_wildcard_is_described(monkeypatch, tmp_path):
    from mempalace import mcp_server

    monkeypatch.setenv("MEMPALACE_CONTEXT_WINGS", "*")
    monkeypatch.delenv("MEMPALACE_GUIDE_FILE", raising=False)
    assert "Allowed/default wings: any wing" in mcp_server._operating_guide_text()
    guide = tmp_path / "guide.md"
    guide.write_text("Neutral guide.\n")
    monkeypatch.setenv("MEMPALACE_GUIDE_FILE", str(guide))
    assert mcp_server._operating_guide_text() == "Neutral guide."
    guide.write_text("\n")
    assert "MemPalace operating guide." in mcp_server._operating_guide_text()
    guide.unlink()
    assert "MemPalace operating guide." in mcp_server._operating_guide_text()
