"""Native HTTP transport for the MemPalace MCP JSON-RPC server."""

from __future__ import annotations

import hmac
import json
import logging
import os
import re
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from . import mcp_server

logger = logging.getLogger("mempalace_mcp.http")


def _http_host() -> str:
    return os.environ.get("MEMPALACE_HTTP_HOST", "").strip() or "127.0.0.1"


def _http_port() -> int:
    raw = os.environ.get("MEMPALACE_HTTP_PORT", "").strip() or "8000"
    try:
        port = int(raw)
    except ValueError:
        raise SystemExit(f"MEMPALACE_HTTP_PORT must be an integer, got {raw!r}") from None
    if port <= 0 or port > 65535:
        raise SystemExit(f"MEMPALACE_HTTP_PORT must be between 1 and 65535, got {port}")
    return port


def _http_path() -> str:
    path = os.environ.get("MEMPALACE_HTTP_PATH", "").strip() or "/mcp"
    if not path.startswith("/"):
        path = f"/{path}"
    return path


_SECRET_FILE_UNREADABLE = object()


def _secret(name: str):
    """Secret from NAME_FILE (re-read on every request, so rotation needs no restart) or NAME.

    Returns _SECRET_FILE_UNREADABLE when a file is configured but missing or empty:
    callers must then deny everything instead of falling back to "no secret".
    """
    path = os.environ.get(f"{name}_FILE", "").strip()
    if path:
        try:
            with open(path, encoding="utf-8") as handle:
                value = handle.read().strip()
        except OSError:
            return _SECRET_FILE_UNREADABLE
        return value or _SECRET_FILE_UNREADABLE
    return os.environ.get(name, "").strip()


def _bearer_token():
    return _secret("MEMPALACE_HTTP_BEARER_TOKEN")


def _authorized(headers) -> bool:
    token = _bearer_token()
    if token is _SECRET_FILE_UNREADABLE:
        return False
    if not token:
        return True
    given = headers.get("Authorization", "")
    return hmac.compare_digest(given.encode("utf-8"), f"Bearer {token}".encode("utf-8"))


def _json_response(handler: BaseHTTPRequestHandler, status: HTTPStatus, payload: Any) -> None:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def _empty_response(handler: BaseHTTPRequestHandler, status: HTTPStatus) -> None:
    handler.send_response(status)
    handler.send_header("Content-Length", "0")
    handler.end_headers()


_TOKEN_RE = re.compile(r"([?&]token=)[^&\s]*")


def _query_secret():
    return _secret("MEMPALACE_HTTP_QUERY_SECRET")


def _query_authorized(params: dict[str, list[str]], scope: str = "read") -> bool:
    """Self-expiring tokens for GET /api/*, signed with MEMPALACE_HTTP_QUERY_SECRET.

    read  token: ``<expiry-unix>.<hmac>``        (hmac over "<expiry>")
    write token: ``w.<expiry-unix>.<hmac>``      (hmac over "w.<expiry>")
    A read token never works on write routes and vice versa.
    Issued by ops/scripts/gen-query-token.sh. Disabled when no secret is set.
    """
    secret = _query_secret()
    given = (params.get("token") or [""])[0]
    if secret is _SECRET_FILE_UNREADABLE or not secret or not given:
        return False
    parts = given.split(".")
    if scope == "write" and len(parts) == 3 and parts[0] == "w":
        exp_text, signature, payload = parts[1], parts[2], f"w.{parts[1]}"
    elif scope == "read" and len(parts) == 2:
        exp_text, signature, payload = parts[0], parts[1], parts[0]
    else:
        return False
    if not exp_text.isdigit():
        return False
    expected = hmac.new(secret.encode("utf-8"), payload.encode("utf-8"), "sha256").hexdigest()
    if not hmac.compare_digest(expected.encode("utf-8"), signature.encode("utf-8")):
        return False
    return int(exp_text) > time.time()


def _param(params: dict[str, list[str]], name: str) -> str | None:
    value = (params.get(name) or [""])[0].strip()
    return value or None


def _call_tool(name: str, arguments: dict[str, Any]) -> tuple[HTTPStatus, Any]:
    """Run an MCP tool through handle_request so wing/context rules still apply."""
    response = mcp_server.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
    )
    if not response:
        return HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "no response"}
    if "error" in response:
        code = response["error"].get("code")
        status = HTTPStatus.FORBIDDEN if code == mcp_server._ACCESS_FORBIDDEN_CODE else HTTPStatus.BAD_GATEWAY
        return status, {"error": response["error"].get("message", "error")}
    try:
        text = response["result"]["content"][0]["text"]
        return HTTPStatus.OK, json.loads(text)
    except (KeyError, IndexError, TypeError, json.JSONDecodeError):
        return HTTPStatus.OK, response.get("result")


_MAX_WRITE_CHARS = 20000


def _raw_param(params: dict[str, list[str]], name: str) -> str | None:
    values = params.get(name)
    return values[0] if values and values[0] != "" else None


def _writable_wing(wing: str | None) -> bool:
    """Writes are limited to the wings in MEMPALACE_CONTEXT_WINGS ("*" allows any wing)."""
    wings = mcp_server._context_wings()
    return bool(wing) and ("*" in wings or wing in wings)


def _handle_api_write(handler: BaseHTTPRequestHandler, route: str, params: dict[str, list[str]]) -> None:
    if route == "/api/write/add":
        wing, room, content = _param(params, "wing"), _param(params, "room"), _raw_param(params, "content")
        if not (wing and room and content):
            _json_response(handler, HTTPStatus.BAD_REQUEST, {"error": "wing, room and content are required"})
            return
        if len(content) > _MAX_WRITE_CHARS:
            _json_response(handler, HTTPStatus.BAD_REQUEST, {"error": f"content exceeds {_MAX_WRITE_CHARS} chars"})
            return
        if not _writable_wing(wing):
            _json_response(handler, HTTPStatus.FORBIDDEN, {"error": f"writes are not allowed in wing '{wing}'"})
            return
        args: dict[str, Any] = {"wing": wing, "room": room, "content": content, "added_by": "http-api"}
        hall = _param(params, "hall")
        if hall:
            args["hall"] = hall
        status, payload = _call_tool("mempalace_add_drawer", args)
    elif route.startswith("/api/write/update/"):
        drawer_id = unquote(route[len("/api/write/update/"):])
        content = _raw_param(params, "content")
        if not _DRAWER_ID_RE.match(drawer_id) or not content:
            _json_response(handler, HTTPStatus.BAD_REQUEST, {"error": "valid drawer id and content are required"})
            return
        if len(content) > _MAX_WRITE_CHARS:
            _json_response(handler, HTTPStatus.BAD_REQUEST, {"error": f"content exceeds {_MAX_WRITE_CHARS} chars"})
            return
        st, existing = _call_tool("mempalace_get_drawer", {"drawer_id": drawer_id})
        if st != HTTPStatus.OK or "error" in (existing or {}):
            _json_response(handler, HTTPStatus.NOT_FOUND, {"error": f"Drawer not found: {drawer_id}"})
            return
        if not _writable_wing(existing.get("wing")):
            _json_response(handler, HTTPStatus.FORBIDDEN, {"error": "writes are not allowed in this wing"})
            return
        status, payload = _call_tool("mempalace_update_drawer", {"drawer_id": drawer_id, "content": content})
    else:
        _empty_response(handler, HTTPStatus.NOT_FOUND)
        return
    _json_response(handler, status, payload)


_DRAWER_ID_RE = re.compile(r"^[A-Za-z0-9_.:\-]{1,200}$")


def _int_param(params: dict[str, list[str]], name: str, default: int) -> int:
    raw = _param(params, name)
    return default if raw is None else int(raw)


def _default_wing() -> str | None:
    wings = mcp_server._context_wings()
    return wings[0] if wings and wings[0] != "*" else None


def _handle_api_get(handler: BaseHTTPRequestHandler, route: str, params: dict[str, list[str]]) -> None:
    # Wrong or missing token: plain 200 with an empty body, reveals nothing.
    is_write = route.startswith("/api/write/")
    if not _query_authorized(params, "write" if is_write else "read"):
        _empty_response(handler, HTTPStatus.OK)
        return
    if is_write:
        _handle_api_write(handler, route, params)
        return
    if route == "/api/status":
        status, payload = _call_tool("mempalace_status", {})
    elif route == "/api/wings":
        status, payload = _call_tool("mempalace_list_wings", {})
    elif route == "/api/search":
        query = _param(params, "q")
        if not query:
            _json_response(handler, HTTPStatus.BAD_REQUEST, {"error": "q is required"})
            return
        try:
            limit = int(_param(params, "limit") or "5")
        except ValueError:
            _json_response(handler, HTTPStatus.BAD_REQUEST, {"error": "limit must be an integer"})
            return
        args: dict[str, Any] = {"query": query, "limit": limit}
        wing = _param(params, "wing") or _default_wing()
        if wing:
            args["wing"] = wing
        room = _param(params, "room")
        if room:
            args["room"] = room
        status, payload = _call_tool("mempalace_search", args)
    elif route == "/api/drawers":
        try:
            args = {
                "limit": _int_param(params, "limit", 20),
                "offset": _int_param(params, "offset", 0),
            }
        except ValueError:
            _json_response(handler, HTTPStatus.BAD_REQUEST, {"error": "limit/offset must be integers"})
            return
        wing = _param(params, "wing") or _default_wing()
        if wing:
            args["wing"] = wing
        room = _param(params, "room")
        if room:
            args["room"] = room
        status, payload = _call_tool("mempalace_list_drawers", args)
    elif route.startswith("/api/drawers/"):
        drawer_id = unquote(route[len("/api/drawers/"):])
        if not _DRAWER_ID_RE.match(drawer_id):
            _json_response(handler, HTTPStatus.BAD_REQUEST, {"error": "invalid drawer id"})
            return
        status, payload = _call_tool("mempalace_get_drawer", {"drawer_id": drawer_id})
        if status == HTTPStatus.OK and isinstance(payload, dict) and str(payload.get("error", "")).startswith("Drawer not found"):
            status = HTTPStatus.NOT_FOUND
    else:
        _empty_response(handler, HTTPStatus.NOT_FOUND)
        return
    _json_response(handler, status, payload)


class MempalaceHttpMcpHandler(BaseHTTPRequestHandler):
    server_version = "MemPalaceHTTPMCP/1.0"

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        message = _TOKEN_RE.sub(r"\1<hidden>", format % args)
        logger.info("%s - %s", self.address_string(), message)

    def do_GET(self) -> None:
        parts = urlsplit(self.path)
        if parts.path == "/healthz":
            _json_response(self, HTTPStatus.OK, {"ok": True})
            return
        if parts.path.startswith("/api/"):
            _handle_api_get(self, parts.path.rstrip("/"), parse_qs(parts.query))
            return
        _empty_response(self, HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        if self.path != _http_path():
            _empty_response(self, HTTPStatus.NOT_FOUND)
            return
        if not _authorized(self.headers):
            _json_response(self, HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            _json_response(self, HTTPStatus.BAD_REQUEST, {"error": "invalid content length"})
            return
        try:
            raw_body = self.rfile.read(length)
            request = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            _json_response(
                self,
                HTTPStatus.BAD_REQUEST,
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": "Parse error"},
                },
            )
            return
        response = mcp_server.handle_request(request)
        if response is None:
            _empty_response(self, HTTPStatus.ACCEPTED)
            return
        _json_response(self, HTTPStatus.OK, response)


def create_server(host: str | None = None, port: int | None = None) -> ThreadingHTTPServer:
    address = (host or _http_host(), port if port is not None else _http_port())
    return ThreadingHTTPServer(address, MempalaceHttpMcpHandler)


def main() -> None:
    os.environ.pop("PYTHONPATH", None)
    mcp_server._restore_stdout()
    mcp_server._refresh_vector_disabled_flag()
    mcp_server._maybe_eager_warmup_embedder()
    server = create_server()
    host, port = server.server_address[:2]
    logger.info("MemPalace native HTTP MCP starting on http://%s:%s%s", host, port, _http_path())
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
