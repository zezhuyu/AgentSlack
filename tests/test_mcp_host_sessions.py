from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent_slack import host_sessions
from agent_slack.mcp_server import (AgentSlackMCP, _HOST_SENDS, _audit_host_call, _scrub_host_text, _tool_definitions,
                                    handle_jsonrpc, set_host_remote_setting)
from agent_slack.servers import AgentServerManager


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENT_SLACK_REMOTE_HOST_SESSIONS", raising=False)
    _HOST_SENDS.clear()
    manager = AgentServerManager(tmp_path / "app", tmp_path / "data")
    adapter = AgentSlackMCP(manager, enable_remote_host_sessions=True)
    return manager, adapter


def _rpc(adapter, name, arguments=None, ident=1, meta=None):
    params = {"name": name, "arguments": arguments or {}}
    if meta is not None:
        params["_meta"] = meta
    return handle_jsonrpc(adapter, {"jsonrpc": "2.0", "id": ident, "method": "tools/call",
                                    "params": params})


def _result(response):
    assert "error" not in response, response
    return json.loads(response["result"]["content"][0]["text"])


def test_remote_tools_are_off_by_default_and_can_be_forced_off(setup, monkeypatch):
    manager, adapter = setup
    local_adapter = AgentSlackMCP(manager)
    local_tools = handle_jsonrpc(local_adapter, {"jsonrpc": "2.0", "id": 9, "method": "tools/list"})
    assert "list_host_sessions" not in {tool["name"] for tool in local_tools["result"]["tools"]}
    listed = handle_jsonrpc(adapter, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert "list_host_sessions" not in {tool["name"] for tool in listed["result"]["tools"]}
    denied = _rpc(adapter, "list_host_sessions")
    assert "disabled" in denied["error"]["message"]
    set_host_remote_setting(manager, True)
    monkeypatch.setenv("AGENT_SLACK_REMOTE_HOST_SESSIONS", "0")
    listed = handle_jsonrpc(adapter, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert "list_host_sessions" not in {tool["name"] for tool in listed["result"]["tools"]}
    assert _rpc(adapter, "list_host_sessions")["error"]["code"] == -32000


def test_list_and_read_return_bounded_path_free_summaries(setup, monkeypatch):
    manager, adapter = setup
    set_host_remote_setting(manager, True)
    monkeypatch.setattr(host_sessions, "list_host_sessions", lambda: [
        {"session_id": "active", "agent_type": "codex", "title": "A", "project_name": "P",
         "status": "Running", "updated_at": "now", "preview": "x" * 400, "resuming": False,
         "subagents_total": 1, "subagents_running": 1, "path": "/secret"},
        {"session_id": "old", "status": "History"},
    ])
    monkeypatch.setattr(host_sessions, "get_host_session", lambda _sid: {
        "session_id": "active", "agent_type": "codex", "title": "A", "project_name": "P",
        "status": "History", "updated_at": "now", "preview": "preview", "path": "/secret",
        "messages": [{"author_type": "assistant", "body": "m" * 5000}],
        "subagents": [{"id": "child", "status": "running", "path": "/secret-child"}],
        "progress": {"step": "working"},
        "awaiting": {"id": "question", "kind": "question", "text": "password=hidden", "options": ["first", "second"]},
        "queued": [{"content": "token=hidden", "at": "now", "path": "/secret"}],
    })
    active = _result(_rpc(adapter, "list_host_sessions", {"limit": 50}))
    assert [row["session_id"] for row in active] == ["active"]
    assert len(active[0]["preview"]) == 160 and "path" not in active[0]
    history = _result(_rpc(adapter, "list_host_sessions", {"scope": "all", "limit": 50}))
    assert len(history) == 2
    detail = _result(_rpc(adapter, "get_host_session", {"session_id": "active", "message_limit": 1}))
    assert len(detail["messages"][0]["body"]) == 4000
    assert detail["awaiting"] == {"id": "question", "kind": "question", "text": "password=[redacted]", "options": ["first", "second"]}
    assert detail["queued"] == [{"text": "token=[redacted]", "created_at": "now"}]
    assert "path" not in json.dumps(detail) and "secret" not in json.dumps(detail)
    assert detail["subagents"] == [{"id": "child", "status": "running"}]


def test_send_status_cancel_and_audit_are_bounded(setup, monkeypatch):
    manager, adapter = setup
    set_host_remote_setting(manager, True)
    transcript = manager.data_root / "rollout-session.jsonl"
    transcript.write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(host_sessions, "get_host_session", lambda _sid: {"session_id": "session"})
    monkeypatch.setattr(host_sessions, "is_subagent_session", lambda _sid: False)
    monkeypatch.setattr(host_sessions, "_child_files", lambda: [])
    monkeypatch.setattr(host_sessions, "_session_files", lambda: [(transcript, "codex")])
    monkeypatch.setattr(host_sessions, "_summary", lambda *_args: {"session_id": "session", "available": True})
    status = {"status": "unknown"}
    monkeypatch.setattr(host_sessions, "host_session_resume_status", lambda *_args: status.copy())
    sources = []
    monkeypatch.setattr(host_sessions, "start_host_session_resume", lambda sid, body, request_id=None, source=None: (
        sources.append(source) or {"status": "running", "session_id": sid, "request_id": request_id or "generated"}))
    monkeypatch.setattr(host_sessions, "cancel_host_session_resume", lambda sid: {"status": "cancelled", "session_id": sid})

    private_message = "private-" + ("secret-" * 40)
    sent = _result(_rpc(adapter, "send_host_session_message", {"session_id": "session", "message": private_message, "request_id": "req-1"}, meta={"openai/session": "opaque"}))
    assert sent == {"status": "running", "session_id": "session", "request_id": "req-1"}
    assert sources == ["chatgpt"]
    monkeypatch.setattr(host_sessions, "host_session_resume_status", lambda *_args: {
        "status": "running", "request_id": "req-1", "source": "chatgpt", "partial_text": "z" * 9000,
        "events": [{"i": 1, "type": "assistant", "text": "x" * 3000}], "_path": "/private/path"})
    state = _result(_rpc(adapter, "get_host_session_resume_status", {"session_id": "session", "after": 0}))
    assert len(state["partial_text"]) == 8000 and len(state["events"][0]["text"]) == 1000
    assert state["source"] == "chatgpt"
    assert "private/path" not in json.dumps(state)
    _result(_rpc(adapter, "cancel_host_session_resume", {"session_id": "session"}))

    audit = manager.data_root / "host-remote-audit.jsonl"
    records = [json.loads(line) for line in audit.read_text().splitlines()]
    send_record = next(record for record in records if record["tool"] == "send_host_session_message")
    assert send_record["body_sha256"] and send_record["body_length"] == len(private_message)
    assert "body_preview" not in send_record
    assert private_message not in audit.read_text()
    assert "private-secret-secret-" not in audit.read_text()
    assert audit.stat().st_mode & 0o777 == 0o600


def test_list_can_filter_by_project_and_query(setup, monkeypatch):
    manager, adapter = setup
    set_host_remote_setting(manager, True)
    monkeypatch.setattr(host_sessions, "list_host_sessions", lambda: [
        {"session_id": "a", "title": "Billing cleanup", "project_name": "Northwind", "status": "Running"},
        {"session_id": "b", "title": "Bug report", "project_name": "Contoso", "status": "Running"},
    ])
    result = _result(_rpc(adapter, "list_host_sessions", {"scope": "all", "project": "north", "query": "billing"}))
    assert [row["session_id"] for row in result] == ["a"]
    too_long = _rpc(adapter, "list_host_sessions", {"project": "x" * 257})
    assert "at most 256" in too_long["error"]["message"]


def test_send_can_wait_briefly_and_returns_forked_session_identity(setup, monkeypatch):
    manager, adapter = setup
    set_host_remote_setting(manager, True)
    transcript = manager.data_root / "rollout-session.jsonl"
    transcript.write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(host_sessions, "get_host_session", lambda _sid: {"session_id": "old"})
    monkeypatch.setattr(host_sessions, "is_subagent_session", lambda _sid: False)
    monkeypatch.setattr(host_sessions, "_child_files", lambda: [])
    monkeypatch.setattr(host_sessions, "_session_files", lambda: [(transcript, "codex")])
    monkeypatch.setattr(host_sessions, "_summary", lambda *_args: {"session_id": "old", "available": True})
    monkeypatch.setattr(host_sessions, "host_session_resume_status", lambda *_args: {
        "status": "complete", "session_id": "forked", "request_id": "req", "reply": "done"})
    monkeypatch.setattr(host_sessions, "start_host_session_resume", lambda *_args, **_kwargs: {
        "status": "running", "session_id": "old", "request_id": "req"})
    result = _result(_rpc(adapter, "send_host_session_message", {
        "session_id": "old", "message": "continue", "wait_seconds": 1,
    }))
    assert result == {"status": "complete", "session_id": "forked", "request_id": "req", "reply": "done"}


def test_rejects_large_messages_subagents_ambiguous_and_concurrent(setup, monkeypatch):
    manager, adapter = setup
    set_host_remote_setting(manager, True)
    assert "at most 8000" in _rpc(adapter, "send_host_session_message", {"session_id": "s", "message": "x" * 8001})["error"]["message"]
    monkeypatch.setattr(host_sessions, "get_host_session", lambda _sid: {"session_id": "s"})
    monkeypatch.setattr(host_sessions, "is_subagent_session", lambda _sid: True)
    assert "subagent" in _rpc(adapter, "send_host_session_message", {"session_id": "s", "message": "x"})["error"]["message"]
    monkeypatch.setattr(host_sessions, "is_subagent_session", lambda _sid: False)
    transcript = manager.data_root / "rollout-s.jsonl"
    transcript.write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(host_sessions, "_child_files", lambda: [])
    monkeypatch.setattr(host_sessions, "_session_files", lambda: [(transcript, "codex")])
    monkeypatch.setattr(host_sessions, "_summary", lambda *_args: {"session_id": "s", "available": True})
    monkeypatch.setattr(host_sessions, "host_session_resume_status", lambda *_args: {
        "status": "running", "request_id": "req-current"})
    assert "already running" in _rpc(adapter, "send_host_session_message", {"session_id": "s", "message": "x"})["error"]["message"]
    assert "req-current" in _rpc(adapter, "send_host_session_message", {"session_id": "s", "message": "x"})["error"]["message"]


def test_rejects_ambiguous_and_missing_remote_sessions(setup, monkeypatch):
    manager, adapter = setup
    set_host_remote_setting(manager, True)
    one = manager.data_root / "rollout-one.jsonl"
    two = manager.data_root / "rollout-two.jsonl"
    one.write_text("{}\n", encoding="utf-8")
    two.write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(host_sessions, "get_host_session", lambda sid: {"session_id": sid} if sid == "duplicate" else None)
    monkeypatch.setattr(host_sessions, "is_subagent_session", lambda _sid: False)
    monkeypatch.setattr(host_sessions, "_child_files", lambda: [])
    monkeypatch.setattr(host_sessions, "_session_files", lambda: [(one, "codex"), (two, "codex")])
    monkeypatch.setattr(host_sessions, "_summary", lambda *_args: {"session_id": "duplicate", "available": True})
    ambiguous = _rpc(adapter, "send_host_session_message", {"session_id": "duplicate", "message": "continue"})
    assert "ambiguous" in ambiguous["error"]["message"]
    missing = _rpc(adapter, "get_host_session", {"session_id": "missing"})
    assert "Host session not found" in missing["error"]["message"]


def test_audit_rotates_after_one_megabyte(setup):
    manager, _adapter = setup
    audit = manager.data_root / "host-remote-audit.jsonl"
    audit.write_text("x" * 1_000_000, encoding="utf-8")
    _audit_host_call(manager, "list_host_sessions")
    rotated = audit.with_suffix(audit.suffix + ".1")
    assert rotated.exists() and rotated.stat().st_size == 1_000_000
    assert rotated.stat().st_mode & 0o777 == 0o600
    assert audit.stat().st_size < 1000


def test_corrupt_remote_settings_fail_closed(setup):
    manager, adapter = setup
    (manager.data_root / "host-remote.json").write_text("[]", encoding="utf-8")
    response = _rpc(adapter, "list_host_sessions")
    assert "disabled" in response["error"]["message"]


def test_tool_schemas_omit_workspace_key_for_host_tools():
    host_tools = {tool["name"]: tool for tool in _tool_definitions(True) if tool["name"].endswith("host_sessions") or "host_session" in tool["name"]}
    assert "workspace_key" not in host_tools["list_host_sessions"]["inputSchema"]["properties"]
    assert "workspace_key" not in host_tools["send_host_session_message"]["inputSchema"]["required"]
    assert "project" in host_tools["list_host_sessions"]["inputSchema"]["properties"]
    assert "query" in host_tools["list_host_sessions"]["inputSchema"]["properties"]
    assert "wait_seconds" in host_tools["send_host_session_message"]["inputSchema"]["properties"]


def test_common_credentials_are_filtered_from_remote_text():
    text = "Bearer abcdefghijklmnop sk-0123456789abcdefghijkl password=hunter2"
    cleaned = _scrub_host_text(text)
    assert "abcdefghijklmnop" not in cleaned
    assert "sk-0123456789" not in cleaned
    assert "hunter2" not in cleaned


def test_native_start_directory_options_and_per_request_model(setup, tmp_path, monkeypatch):
    from agent_slack import runners
    manager, adapter = setup
    root = tmp_path / "My Folder"
    root.mkdir()
    monkeypatch.setattr(manager, "list_servers", lambda: [{"project_root": str(root)}])
    monkeypatch.setattr(host_sessions, "list_host_sessions", lambda: [])
    monkeypatch.setattr(runners, "list_runners", lambda: {"runners": [
        {"id": "codex", "available": True, "models": [{"id": "test-model"}]}]})
    assert "error" in _rpc(adapter, "get_host_session_options")
    set_host_remote_setting(manager, True)
    options = _result(_rpc(adapter, "get_host_session_options", {"query": "my fo"}))
    assert options["directories"][0]["name"] == "My Folder"
    assert str(tmp_path) not in json.dumps(options)
    args = dict(provider="codex", model="test-model", directory=options["directories"][0]["directory"], message="hello")
    started = []
    def start(directory, provider, body, **kwargs):
        started.append((directory, provider, body, kwargs["model"]))
        return {"status": "running", "request_id": "req", "session_id": "job"}
    monkeypatch.setattr(host_sessions, "start_native_session", start)
    assert "error" in _rpc(adapter, "start_host_session", dict(args, directory=str(tmp_path)))
    assert "error" in _rpc(adapter, "start_host_session", dict(args, model="--bad"))
    assert _result(_rpc(adapter, "start_host_session", args))["poll_session_id"] == "job"
    assert started == [(str(root.resolve()), "codex", "hello", "test-model")]
    monkeypatch.setattr(host_sessions, "get_host_session", lambda sid: {"session_id": sid})
    monkeypatch.setattr(host_sessions, "is_subagent_session", lambda sid: False)
    monkeypatch.setattr(host_sessions, "_child_files", lambda: [])
    monkeypatch.setattr(host_sessions, "_session_files", lambda: [(root / "session", "codex")])
    monkeypatch.setattr(host_sessions, "_summary", lambda *a: {"session_id": "live", "available": True})
    monkeypatch.setattr(host_sessions, "host_session_resume_status", lambda *a: {"status": "running"})
    sent = []
    monkeypatch.setattr(host_sessions, "start_host_session_resume", lambda sid, text, **kw:
                        sent.append(kw) or {"status": "queued", "session_id": sid})
    result = _result(_rpc(adapter, "send_host_session_message", dict(
        session_id="live", message="next", model="test-model", queue_if_busy=True)))
    assert result["status"] == "queued"
    assert sent[0]["model"] == "test-model" and sent[0]["queue_if_busy"] and sent[0]["request_id"]
