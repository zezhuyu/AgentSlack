from __future__ import annotations

import json
import threading
from contextlib import contextmanager
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import HTTPError

import pytest

from agent_slack.server import API_VERSION, AgentSlackHTTPServer, _Handler
from agent_slack.servers import AgentServerManager


def _write_agent(project_root: Path, agent_id: str, title: str) -> None:
    path = project_root / ".claude" / "agents" / f"{agent_id}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"---\nname: {agent_id}\nsummary: {title}\n---\n# {title}\n\n{title}\n",
        encoding="utf-8",
    )


@contextmanager
def _running_server(tmp_path: Path):
    project_root = tmp_path / "agent-system"
    project_root.mkdir()
    _write_agent(project_root, "coordinator", "System Coordinator")
    _write_agent(project_root, "reviewer", "Review Agent")
    _write_agent(project_root, "implementer", "Implementation Agent")
    (project_root / ".agent-slack.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "orchestrators": [
                    {
                        "agent_id": "coordinator",
                        "default_participants": ["reviewer"],
                        "routes": [
                            {
                                "keywords": ["release"],
                                "participants": ["implementer"],
                            }
                        ],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    app_root = Path(__file__).resolve().parents[1]
    manager = AgentServerManager(app_root, tmp_path / "state", project_root)
    _Handler.manager = manager
    server = AgentSlackHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", manager.active_server_id
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@contextmanager
def _running_empty_server(tmp_path: Path):
    app_root = Path(__file__).resolve().parents[1]
    manager = AgentServerManager(app_root, tmp_path / "empty-state")
    _Handler.manager = manager
    server = AgentSlackHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def _request(
    base_url: str,
    server_id: str,
    path: str,
    payload: dict | None = None,
    method: str | None = None,
):
    data = json.dumps(payload).encode() if payload is not None else None
    request = Request(
        f"{base_url}{path}",
        data=data,
        headers={
            "Content-Type": "application/json",
            "X-Agent-Slack-Server": server_id,
        },
        method=method or ("POST" if payload is not None else "GET"),
    )
    with urlopen(request, timeout=5) as response:
        body = response.read().decode()
        if response.headers.get_content_type() == "application/x-ndjson":
            return [json.loads(line) for line in body.splitlines() if line]
        return json.loads(body)


def test_chat_can_be_deleted_through_versioned_api(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_SLACK_CLI", "offline")
    with _running_server(tmp_path) as (base_url, server_id):
        chat = _request(
            base_url,
            server_id,
            "/api/chats",
            {"title": "Delete Me", "member_ids": ["coordinator"], "kind": "direct"},
        )
        result = _request(
            base_url,
            server_id,
            f"/api/v1/chats/{chat['chat_id']}",
            method="DELETE",
        )

        assert result == {"deleted": True, "chat_id": chat["chat_id"]}
        listed = _request(base_url, server_id, "/api/v1/chats")["chats"]
        assert chat["chat_id"] not in {item["chat_id"] for item in listed}


def test_ui_action_route_requires_same_origin_and_explicit_marker(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_SLACK_CLI", "offline")
    with _running_server(tmp_path) as (base_url, server_id):
        chat = _request(
            base_url, server_id, "/api/chats",
            {"title": "UI actions", "member_ids": ["coordinator"], "kind": "direct"},
        )
        app = _Handler.manager.active_app()
        spec = {"schemaVersion": "1", "root": {"type": "Button", "props": {
            "label": "Refresh",
            "action": {"type": "run_analysis", "agentIds": ["coordinator"], "objective": "Refresh"},
        }}}
        from agent_slack.generative_ui import bind_ui_capabilities
        approvals = bind_ui_capabilities(spec)
        message_id = "ui-route-test"
        app.storage.append_message(chat["chat_id"], {
            "message_id": message_id, "author_type": "agent", "author_id": "coordinator",
            "body": "Dashboard", "metadata": {"agent_ui": {
                "schemaVersion": "1", "messageId": message_id,
                "workspaceId": app.workspace_key, "agentId": "coordinator",
                "content": {"text": "Dashboard", "ui": spec, "approvals": approvals},
                "status": "ready",
            }},
        })
        node_id = spec["root"]["props"]["id"]
        path = f"/api/chats/{chat['chat_id']}/ui-actions"
        body = json.dumps({"message_id": message_id, "actionId": "run_analysis", "node_id": node_id,
                           "args": {}, "idempotency_key": "http-action-key-01"}).encode()

        def post(headers):
            request = Request(f"{base_url}{path}", data=body, headers={
                "Content-Type": "application/json", "X-Agent-Slack-Server": server_id, **headers,
            }, method="POST")
            try:
                return urlopen(request, timeout=5).status
            except HTTPError as error:
                return error.code

        assert post({"Origin": base_url}) == 403
        assert post({"X-Agent-Slack-UI-Action": "1", "Origin": "http://evil.example"}) == 403


def test_active_runs_endpoint_is_available_for_reconnecting_clients(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_SLACK_CLI", "offline")
    with _running_server(tmp_path) as (base_url, server_id):
        chat = _request(
            base_url,
            server_id,
            "/api/chats",
            {"title": "Reconnect", "member_ids": ["coordinator"], "kind": "direct"},
        )

        payload = _request(
            base_url,
            server_id,
            f"/api/runs/active?chat_id={chat['chat_id']}",
        )

        assert payload == {"runs": []}


def test_manual_group_meeting_is_listed_and_accepts_follow_up(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_SLACK_CLI", "offline")
    with _running_server(tmp_path) as (base_url, server_id):
        chat = _request(
            base_url,
            server_id,
            "/api/chats",
            {
                "title": "Release Team",
                "member_ids": ["coordinator", "reviewer", "implementer"],
                "kind": "group",
            },
        )
        _request(base_url, server_id, f"/api/chats/{chat['chat_id']}/messages", {"body": "Review the release"})
        events = _request(
            base_url,
            server_id,
            f"/api/chats/{chat['chat_id']}/run-stream",
            {
                "mode": "meeting",
                "lead_agent_id": "coordinator",
                "participant_ids": ["coordinator", "reviewer", "implementer"],
                "objective": "Review the release",
            },
        )

        assert [event["agent_id"] for event in events if event["type"] == "agent_started"] == [
            "coordinator",
        ]
        listed = _request(base_url, server_id, "/api/chats")["chats"]
        assert next(item for item in listed if item["chat_id"] == chat["chat_id"])["kind"] == "group"
        followed_up = _request(
            base_url,
            server_id,
            f"/api/chats/{chat['chat_id']}/messages",
            {"body": "What should the team do next?"},
        )
        assert followed_up["messages"][-1]["body"] == "What should the team do next?"


def test_auto_meeting_creates_sidebar_group_and_accepts_follow_up(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_SLACK_CLI", "offline")
    with _running_server(tmp_path) as (base_url, server_id):
        direct = _request(
            base_url,
            server_id,
            "/api/chats",
            {"title": "System Coordinator", "member_ids": ["coordinator"], "kind": "direct"},
        )
        _request(
            base_url,
            server_id,
            f"/api/chats/{direct['chat_id']}/messages",
            {"body": "Coordinate a release review"},
        )
        events = _request(
            base_url,
            server_id,
            f"/api/chats/{direct['chat_id']}/run-stream",
            {
                "mode": "auto_meeting",
                "lead_agent_id": "coordinator",
                "objective": "Coordinate a release review",
            },
        )

        created = events[0]
        assert created["type"] == "meeting_created"
        assert created["chat_id"] != direct["chat_id"]
        assert created["agent_ids"] == ["coordinator"]
        listed = _request(base_url, server_id, "/api/chats")["chats"]
        meeting_summary = next(item for item in listed if item["chat_id"] == created["chat_id"])
        assert meeting_summary["kind"] == "group"
        assert meeting_summary["member_ids"] == created["agent_ids"]

        meeting = _request(base_url, server_id, f"/api/chats/{created['chat_id']}")
        assert meeting["meetings"][-1]["status"] == "completed"
        assert meeting["messages"][1]["body"] == "Coordinate a release review"
        followed_up = _request(
            base_url,
            server_id,
            f"/api/chats/{created['chat_id']}/messages",
            {"body": "Please clarify the implementation risk"},
        )
        assert followed_up["messages"][-1]["author_type"] == "user"


def test_invalid_server_header_returns_json_404(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_SLACK_CLI", "offline")
    with _running_server(tmp_path) as (base_url, _server_id):
        request = Request(
            f"{base_url}/api/agents",
            headers={"X-Agent-Slack-Server": "missing"},
        )
        with pytest.raises(HTTPError) as caught:
            urlopen(request, timeout=5)
        assert caught.value.code == 404
        assert json.loads(caught.value.read().decode()) == {"error": "Server not found: missing"}


def test_missing_active_folder_keeps_health_available(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_SLACK_CLI", "offline")
    with _running_server(tmp_path) as (base_url, server_id):
        project_root = tmp_path / "agent-system"
        project_root.rename(tmp_path / "agent-system-offline")

        health = _request(base_url, server_id, "/api/health")

        assert health["ok"] is True
        assert health["architecture"] is None
        assert health["servers"][0]["available"] is False


def test_versioned_api_exposes_mobile_contract_and_preserves_legacy_routes(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_SLACK_CLI", "offline")
    with _running_server(tmp_path) as (base_url, server_id):
        document = _request(base_url, server_id, "/api/v1")
        openapi = _request(base_url, server_id, "/api/v1/openapi.json")
        versioned_agents = _request(base_url, server_id, "/api/v1/agents")
        legacy_agents = _request(base_url, server_id, "/api/agents")

        assert document["service"] == "agent-slack"
        assert document["api_version"] == API_VERSION
        assert document["base_path"] == "/api/v1"
        assert openapi["openapi"] == "3.1.0"
        assert "/chats/{chat_id}/run-stream" in openapi["paths"]
        assert "/runs/{run_id}/cancel" in openapi["paths"]
        assert "/runs/{run_id}/tasks/{task_id}/cancel" in openapi["paths"]
        assert "/chats/{chat_id}/questions/{question_id}/answer" in openapi["paths"]
        assert versioned_agents == legacy_agents


def test_dynamic_question_answer_endpoint_returns_updated_chat(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_SLACK_CLI", "offline")
    with _running_server(tmp_path) as (base_url, server_id):
        app = _Handler.manager.active_app()
        chat = app.create_chat("Approval", ["coordinator"], kind="direct")
        app.storage.append_message(
            chat["chat_id"],
            {
                "author_type": "agent",
                "author_id": "coordinator",
                "author_label": "System Coordinator",
                "body": "Review the proposed task.",
                "metadata": {
                    "interaction": {
                        "kind": "choice",
                        "question_id": "approve-task",
                        "prompt": "Approve this task?",
                        "multiple": False,
                        "status": "pending",
                        "selected_option_ids": [],
                        "options": [
                            {"id": "approve", "label": "Approve"},
                            {"id": "reject", "label": "Reject"},
                        ],
                    }
                },
            },
        )

        answered = _request(
            base_url,
            server_id,
            f"/api/v1/chats/{chat['chat_id']}/questions/approve-task/answer",
            {"option_ids": ["approve"]},
        )

        assert answered["messages"][-2]["metadata"]["interaction"]["status"] == "answered"
        assert answered["messages"][-1]["body"] == 'Response to "Approve this task?": Approve'


def test_run_and_task_cancellation_endpoints_delegate_to_active_app(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("AGENT_SLACK_CLI", "offline")
    with _running_server(tmp_path) as (base_url, server_id):
        app = _Handler.manager.active_app()
        calls = []
        app.cancel_run = lambda run_id: calls.append(("run", run_id)) or {
            "accepted": True,
            "run_id": run_id,
            "status": "stopping",
        }
        app.cancel_task = lambda run_id, task_id: calls.append(("task", run_id, task_id)) or {
            "accepted": True,
            "run_id": run_id,
            "task_id": task_id,
            "status": "stopping",
        }

        run_result = _request(
            base_url,
            server_id,
            "/api/v1/runs/run-1/cancel",
            {},
        )
        task_result = _request(
            base_url,
            server_id,
            "/api/v1/runs/run-1/tasks/task-2/cancel",
            {},
        )

        assert run_result["accepted"] is True
        assert task_result["task_id"] == "task-2"
        assert calls == [("run", "run-1"), ("task", "run-1", "task-2")]


def test_versioned_mobile_chat_and_stream_workflow(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_SLACK_CLI", "offline")
    with _running_server(tmp_path) as (base_url, server_id):
        chat = _request(
            base_url,
            server_id,
            "/api/v1/chats",
            {"title": "Mobile DM", "member_ids": ["reviewer"], "kind": "direct"},
        )
        _request(
            base_url,
            server_id,
            f"/api/v1/chats/{chat['chat_id']}/messages",
            {"body": "Reply from the background server"},
        )
        events = _request(
            base_url,
            server_id,
            f"/api/v1/chats/{chat['chat_id']}/run-stream",
            {"mode": "respond", "agent_ids": ["reviewer"]},
        )
        persisted = _request(base_url, server_id, f"/api/v1/chats/{chat['chat_id']}")

        assert events[0]["type"] == "run_started"
        assert events[-1]["type"] == "run_completed"
        assert persisted["messages"][-1]["author_type"] == "agent"


def test_api_responses_advertise_version_and_preflight_methods(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_SLACK_CLI", "offline")
    with _running_server(tmp_path) as (base_url, server_id):
        request = Request(
            f"{base_url}/api/v1/health",
            headers={"X-Agent-Slack-Server": server_id},
        )
        with urlopen(request, timeout=5) as response:
            assert response.headers["X-Agent-Slack-Api-Version"] == API_VERSION

        preflight = Request(f"{base_url}/api/v1/chats", method="OPTIONS")
        with urlopen(preflight, timeout=5) as response:
            assert response.status == 204
            assert "POST" in response.headers["Access-Control-Allow-Methods"]
            assert response.headers["X-Agent-Slack-Api-Version"] == API_VERSION


def test_upload_then_message_attaches_server_absolute_path(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_SLACK_CLI", "offline")
    with _running_server(tmp_path) as (base_url, server_id):
        chat = _request(
            base_url,
            server_id,
            "/api/v1/chats",
            {"title": "Attachment", "member_ids": ["coordinator"], "kind": "direct"},
        )
        upload_request = Request(
            f"{base_url}/api/v1/uploads",
            data=b"\x89PNG\r\nattachment",
            headers={
                "Content-Type": "image/png",
                "X-Agent-Slack-Server": server_id,
                "X-Agent-Slack-Filename": "screen%20shot.png",
            },
            method="POST",
        )
        with urlopen(upload_request, timeout=5) as response:
            upload = json.loads(response.read())

        updated = _request(
            base_url,
            server_id,
            f"/api/v1/chats/{chat['chat_id']}/messages",
            {
                "body": "Explain what is shown",
                "attachment_ids": [upload["attachment_id"]],
            },
        )

        assert Path(upload["path"]).is_absolute()
        assert Path(upload["path"]).read_bytes() == b"\x89PNG\r\nattachment"
        assert updated["messages"][-1]["metadata"]["attachments"][0]["path"] == upload["path"]


def test_empty_registry_supports_client_bootstrap_and_returns_setup_action(tmp_path: Path) -> None:
    with _running_empty_server(tmp_path) as base_url:
        with urlopen(f"{base_url}/", timeout=5) as response:
            root_page = response.read().decode()
            assert response.headers.get_content_type() == "text/html"
            assert "Agent Slack" in root_page
        with urlopen(f"{base_url}/api/v1/agents", timeout=5) as response:
            assert json.loads(response.read()) == {"agents": []}
        with urlopen(f"{base_url}/api/v1/chats", timeout=5) as response:
            assert json.loads(response.read()) == {"chats": []}

        request = Request(
            f"{base_url}/api/v1/chats",
            data=json.dumps({"title": "Blocked"}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(HTTPError) as caught:
            urlopen(request, timeout=5)
        payload = json.loads(caught.value.read())
        assert caught.value.code == 409
        assert payload["code"] == "server_not_configured"
        assert payload["setup"]["endpoint"] == "/api/v1/servers"


def test_disconnected_stream_still_consumes_backend_job() -> None:
    consumed = []

    def events():
        for index in range(3):
            consumed.append(index)
            yield {"type": "progress", "index": index}

    class DisconnectedWriter:
        def write(self, _payload):
            raise BrokenPipeError

        def flush(self):
            pass

    handler = _Handler.__new__(_Handler)
    handler.wfile = DisconnectedWriter()
    handler.send_response = lambda _status: None
    handler.send_header = lambda _key, _value: None
    handler.end_headers = lambda: None

    handler._ndjson(events())

    assert consumed == [0, 1, 2]


def test_disconnected_client_can_query_running_task_and_later_receive_saved_result(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("AGENT_SLACK_CLI", "offline")
    release = threading.Event()
    finished = threading.Event()

    with _running_server(tmp_path) as (base_url, server_id):
        app = _Handler.manager.active_app()

        def stream(**_kwargs):
            try:
                yield {
                    "type": "agent_started",
                    "agent_id": "coordinator",
                    "agent_label": "System Coordinator",
                    "task_id": "task-coordinator",
                }
                yield {
                    "type": "delta",
                    "agent_id": "coordinator",
                    "task_id": "task-coordinator",
                    "text": "Partial result.",
                }
                assert release.wait(timeout=5)
                yield {
                    "type": "delta",
                    "agent_id": "coordinator",
                    "task_id": "task-coordinator",
                    "text": " Final result.",
                }
                yield {
                    "type": "agent_completed",
                    "agent_id": "coordinator",
                    "task_id": "task-coordinator",
                }
            finally:
                finished.set()

        app.orchestrator.stream_agent_reply = stream
        chat = _request(
            base_url,
            server_id,
            "/api/chats",
            {"title": "Reconnect", "member_ids": ["coordinator"], "kind": "direct"},
        )
        request = Request(
            f"{base_url}/api/chats/{chat['chat_id']}/run-stream",
            data=json.dumps({"mode": "respond", "objective": "Long task"}).encode(),
            headers={
                "Content-Type": "application/json",
                "X-Agent-Slack-Server": server_id,
            },
            method="POST",
        )
        response = urlopen(request, timeout=5)
        assert json.loads(response.readline())["type"] == "run_started"
        assert json.loads(response.readline())["type"] == "agent_started"
        assert json.loads(response.readline())["type"] == "delta"
        response.close()

        active = _request(
            base_url,
            server_id,
            f"/api/runs/active?chat_id={chat['chat_id']}",
        )["runs"]
        assert active[0]["tasks"][0]["status"] == "running"
        assert active[0]["tasks"][0]["text"] == "Partial result."

        release.set()
        assert finished.wait(timeout=5)
        for _index in range(50):
            saved = _request(base_url, server_id, f"/api/chats/{chat['chat_id']}")
            agent_messages = [
                message for message in saved["messages"] if message["author_type"] == "agent"
            ]
            if agent_messages:
                break
            threading.Event().wait(0.02)

        assert agent_messages[-1]["body"] == "Partial result. Final result."
        assert _request(
            base_url,
            server_id,
            f"/api/runs/active?chat_id={chat['chat_id']}",
        ) == {"runs": []}


def test_project_steer_is_scoped_idempotent_and_never_starts_a_second_run(tmp_path, monkeypatch):
    import io

    monkeypatch.setenv("AGENT_SLACK_CLI", "offline")
    with _running_server(tmp_path) as (base, server_id):
        app = _Handler.manager.active_app()
        chat = app.create_chat("Live", ["coordinator"], kind="direct")
        cid = chat["chat_id"]
        path = f"/api/chats/{cid}/messages"
        payload = {"steer_if_busy": True, "body": "change scope", "idempotency_key": "followup-1"}
        runner = app.orchestrator
        runner.prepare_run("r")
        app._run_orchestrators["r"] = runner
        app._begin_run_state("r", cid, "respond", "coordinator")
        pipe = io.StringIO()
        runner._active_runs["r"]["stdin"] = pipe
        with pytest.raises(HTTPError) as unsupported:
            _request(base, server_id, path, payload)
        assert unsupported.value.code == 409
        assert app.storage.get_chat(cid)["messages"] == chat["messages"]
        runner.backend = "claude"
        with pytest.raises(HTTPError) as stale:
            _request(base, server_id, path, {**payload, "steer_run_id": "wrong"})
        assert stale.value.code == 409
        assert not pipe.getvalue()
        for _ in range(2):
            response = _request(base, server_id, path, payload)
            assert len(response["messages"]) == len(chat["messages"]) + 1
            assert response["messages"][-1]["metadata"]["steered_run_id"] == "r"
        frame = json.loads(pipe.getvalue())
        assert frame["message"]["content"][0]["text"] == "[You] change scope"
        assert list(runner._active_runs) == ["r"]
        runner._active_runs["r"]["cancel_requested"] = True
        with pytest.raises(HTTPError) as stopping:
            _request(base, server_id, path, {**payload, "idempotency_key": "followup-2"})
        assert stopping.value.code == 409
        assert len(app.storage.get_chat(cid)["messages"]) == len(chat["messages"]) + 1
