"""Native chat uploads are independent from the active project."""
import http.client
import json
import threading
from pathlib import Path
from unittest.mock import Mock

import pytest

from agent_slack.auth import AuthStore
from agent_slack.server import AgentSlackHTTPServer, _Handler
from agent_slack.servers import AgentServerManager


@pytest.fixture
def host_http(tmp_path, monkeypatch):
    class Handler(_Handler):
        manager = AgentServerManager(tmp_path, tmp_path / "data")
        auth = AuthStore(manager.data_root)
        desktop_secret = "native-upload-test"

    Handler.auth.setup("test-password", Handler.auth.data["setup_token"])
    resume = Mock(return_value={"status": "queued"})
    monkeypatch.setattr("agent_slack.server.is_subagent_session", lambda _: False)
    monkeypatch.setattr("agent_slack.server.start_host_session_resume", resume)
    server = AgentSlackHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def request(path, body, scope="host", authenticated=True):
        headers = {"X-Agent-Slack-Server": scope}
        if authenticated:
            headers["X-Agent-Slack-Desktop"] = Handler.desktop_secret
        if isinstance(body, bytes):
            headers["X-Agent-Slack-Filename"] = "..%2Fmetadata.json"
        elif body is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(body)
        conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        try:
            conn.request("GET" if body is None else "POST", "/api/v1/" + path, body, headers)
            response = conn.getresponse()
            return response.status, response.read()
        finally:
            conn.close()

    try:
        yield request, Handler.manager, resume
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_host_upload_file_only_and_queued_after_project_change(host_http, tmp_path):
    request, manager, resume = host_http
    assert manager.active_server_id is None
    assert request("uploads", b"secret", authenticated=False)[0] == 401
    status, raw = request("uploads", b"file")
    assert status == 201
    item = json.loads(raw)
    asset = "uploads/" + item["attachment_id"]
    assert request(asset, None) == (200, b"file")
    assert Path(item["path"]).read_bytes() == b"file"
    route = "host-sessions/native/resume"
    payload = {"attachment_ids": [item["attachment_id"]]}
    assert request(route, payload)[0] == 200
    suffix = "Attached files:\n- " + item["path"]
    assert resume.call_args.args[:2] == ("native", suffix)

    project = tmp_path / "project"
    project.mkdir()
    manager.add_server(project)
    assert request(asset, None, manager.active_server_id)[0] == 404
    assert request("uploads", b"second")[0] == 201
    payload.update(body="Review", queue_if_busy=True, request_id="req")
    assert request(route, payload)[0] == 200
    assert resume.call_args.args[1] == "Review\n\n" + suffix
    assert resume.call_args.args[3] == "req"
    assert resume.call_args.kwargs == {"queue_if_busy": True}


def test_resume_rejects_unknown_paths_malformed_ids_and_too_many(host_http):
    request, _, resume = host_http
    invalid = ["id", ["../../etc"], [None], ["0" * 32], [f"{i:032x}" for i in range(11)]]
    for ids in invalid:
        assert request("host-sessions/native/resume", {"body": "read", "attachment_ids": ids})[0] == 400
    resume.assert_not_called()
