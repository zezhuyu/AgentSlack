"""HTTP conformance of the /mcp JSON-RPC endpoint: malformed and oversized requests get explicit errors, valid ones still work."""
from __future__ import annotations

import json
import threading
from contextlib import contextmanager
from http.client import HTTPConnection
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from agent_slack.server import AgentSlackHTTPServer, MAX_MCP_BODY_BYTES, _Handler
from agent_slack.auth import AuthStore
from agent_slack.servers import AgentServerManager


@contextmanager
def _running(tmp_path: Path):
    app_root = Path(__file__).resolve().parents[1]
    _Handler.manager = AgentServerManager(app_root, tmp_path / "state")
    _Handler.auth = AuthStore(tmp_path / "state")
    server = AgentSlackHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def _post(base: str, body: bytes):
    request = Request(f"{base}/mcp", data=body, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urlopen(request, timeout=10) as response:
            return response.status, response.read()
    except HTTPError as error:
        return error.code, error.read()


def _request(base: str, path: str, method: str, payload=None, authorized=False):
    headers = {"Content-Type": "application/json"}
    if authorized:
        headers["X-Agent-Slack-Desktop"] = "test-secret"
    request = Request(f"{base}{path}", data=json.dumps(payload).encode() if payload is not None else None,
                      headers=headers, method=method)
    try:
        with urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read())
    except HTTPError as error:
        return error.code, json.loads(error.read())


def test_malformed_json_is_a_parse_error_not_a_silent_accept(tmp_path: Path) -> None:
    with _running(tmp_path) as base:
        status, body = _post(base, b"{not json")
        assert status == 400
        assert json.loads(body)["error"]["code"] == -32700


def test_oversized_request_is_refused_without_reading_it(tmp_path: Path) -> None:
    with _running(tmp_path) as base:
        # Declare an oversized body but do not send it: the refusal is decided from the header, and the body is never read.
        connection = HTTPConnection(base.removeprefix("http://"), timeout=10)
        connection.putrequest("POST", "/mcp")
        connection.putheader("Content-Type", "application/json")
        connection.putheader("Content-Length", str(MAX_MCP_BODY_BYTES + 1))
        connection.endheaders()
        response = connection.getresponse()
        assert response.status == 413
        assert json.loads(response.read())["error"]["code"] == -32600
        connection.close()
        status, body = _post(base, json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode())
        assert status == 200 and "tools" in json.loads(body)["result"], "the server is still serving after the refusal"


def test_notification_still_gets_an_empty_accepted_reply(tmp_path: Path) -> None:
    with _running(tmp_path) as base:
        status, body = _post(base, json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}).encode())
        assert status == 202 and body == b""


def test_host_remote_setting_requires_auth_and_is_persisted(tmp_path: Path, monkeypatch) -> None:
    with _running(tmp_path) as base:
        _Handler.desktop_secret = "test-secret"
        status, _ = _request(base, "/api/host-remote", "GET")
        assert status == 401
        status, _ = _request(base, "/api/host-remote", "POST", {"enabled": True})
        assert status == 401
        status, setting = _request(base, "/api/host-remote", "GET", authorized=True)
        assert status == 200 and setting["enabled"] is False
        status, setting = _request(base, "/api/host-remote", "POST", {"enabled": True}, authorized=True)
        assert status == 200 and setting["enabled"] is True
        assert (_Handler.manager.data_root / "host-remote.json").stat().st_mode & 0o777 == 0o600
        monkeypatch.setenv("AGENT_SLACK_REMOTE_HOST_SESSIONS", "0")
        status, setting = _request(base, "/api/host-remote", "POST", {"enabled": True}, authorized=True)
        assert status == 409 and setting["forced_off"] is True


def test_missing_oauth_metadata_does_not_serve_the_web_app(tmp_path: Path) -> None:
    with _running(tmp_path) as base:
        for path in ("/.well-known/oauth-protected-resource/mcp",
                     "/.well-known/oauth-protected-resource",
                     "/.well-known/oauth-authorization-server",
                     "/.well-known/openid-configuration"):
            status, body = _request(base, path, "GET")
            assert status == 404
            assert body["error"] == "not found"


def test_native_session_endpoints_without_registered_project(tmp_path, monkeypatch):
    from agent_slack import host_sessions, runners
    monkeypatch.setattr(_Handler, "desktop_secret", "test-secret")
    monkeypatch.setattr(host_sessions, "list_host_sessions", lambda: [])
    monkeypatch.setattr(runners, "list_runners", lambda: {"runners": [
        {"id": "codex", "available": True, "models": [{"id": "demo"}]}]})
    monkeypatch.setattr(host_sessions, "start_native_session", lambda directory, provider, body, **kw:
                        {"directory": directory, "provider": provider, "model": kw["model"], "status": "running"})
    target = tmp_path / "Sample Folder"
    target.mkdir()
    with _running(tmp_path) as base:
        payload = {"directory": str(target), "provider": "codex", "model": "demo", "body": "hello"}
        assert _request(base, "/api/host-sessions", "POST", payload)[0] == 401
        assert _request(base, "/api/host-sessions/options", "GET")[0] == 401
        status, data = _request(base, "/api/runners", "GET", authorized=True)
        assert status == 200 and data["native_session_models"]
        from urllib.parse import urlencode
        query = urlencode({"q": str(tmp_path / "Sample")})
        status, data = _request(base, "/api/host-sessions/options?" + query, "GET", authorized=True)
        assert status == 200 and data["directories"] == [{"directory": str(target), "name": target.name}]
        status, data = _request(base, "/api/host-sessions", "POST", payload, authorized=True)
        assert status == 200 and data["model"] == "demo" and data["directory"] == str(target.resolve())
