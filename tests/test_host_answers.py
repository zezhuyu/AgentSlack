import json
import pytest

from agent_slack import host_answers as ha, host_sessions as hs, permissions


@pytest.fixture
def setup(monkeypatch, tmp_path):
    monkeypatch.setattr(ha, "_submitted", {})
    monkeypatch.setattr(permissions, "store", permissions.PermissionStore())

    def create(provider, rows):
        path = tmp_path / "session.jsonl"
        path.write_text("".join(json.dumps(r) + "\n" for r in rows))
        monkeypatch.setattr(hs, "_find_session_path_direct", lambda sid: (path, provider))
    return create


def test_claude_answer_only_matches_live_question(setup):
    fields = {"questions": [{"question": "Scope?", "options": [{"label": "Both"}]}]}
    setup("claude", [
        {"type": "user", "message": {"content": "Build"}},
        {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "AskUserQuestion", "id": "q", "input": fields}]}}
    ])
    event = {"tool_name": "AskUserQuestion", "session_id": "other", "tool_input": fields}
    other = permissions.store.create(event, "claude")
    with pytest.raises(ValueError, match="terminal"):
        ha.answer_question("session", "q", {"Scope?": "Both"})
    request = permissions.store.create(dict(event, session_id="session"), "claude")
    assert ha.answer_question("session", "q", {"Scope?": "Both"})["ok"]
    assert permissions.store.wait(request["request_id"], 0)["answers"] == {"Scope?": "Both"}
    assert permissions.store.wait(other["request_id"], 0)["decision"] == "none"


@pytest.mark.parametrize("status,method", [("inProgress", "turn/steer"), ("completed", "turn/start")])
def test_live_codex_answer(setup, monkeypatch, status, method):
    setup("codex", [
        {"type": "session_meta", "payload": {"id": "session"}},
        {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t1"}},
        {"type": "response_item", "payload": {"type": "message", "role": "user", "content": "Build"}},
        {"type": "response_item", "payload": {"type": "function_call", "call_id": "q",
            "name": "request_user_input_async", "arguments": {"questions": [{"title": "Scope?", "options": ["Both"]}]}}},
    ])
    calls = []
    turn = {"status": status, "id": "t2"}

    def rpc(ws, i, op, args):
        if op == "thread/turns/list":
            return {"data": [turn]}
        calls.append((op, args))
        return {"turnId": "t1", "turn": {"id": "t3"}}

    def disconnected(sock):
        raise ConnectionRefusedError()

    monkeypatch.setattr(ha, "_connect", disconnected)
    with pytest.raises(ValueError, match="Could not reach"):
        ha.answer_question("session", "q", {"Scope?": "Both"})
    monkeypatch.setattr(ha, "_connect", lambda sock: None)
    monkeypatch.setattr(ha, "_rpc", rpc)
    with pytest.raises(ValueError, match="no longer pending"):
        ha.answer_question("session", "old", {"Scope?": "Both"})
    with pytest.raises(ValueError, match="moved on"):
        ha.answer_question("session", "q", {"Scope?": "Both"})
    turn["id"] = "t1"
    assert ha.answer_question("session", "q", {"Scope?": "Both"})["ok"]
    with pytest.raises(ValueError, match="already submitted"):
        ha.answer_question("session", "q", {"Scope?": "Both"})
    assert len(calls) == 1
    op, params = calls[0]
    assert op == method
    if status == "inProgress":
        assert params["expectedTurnId"] == "t1"
    reply = hs._question_reply(params["input"][0]["text"])[0]
    assert json.loads(reply["questionItemId"]) == ["request_user_input_async", "q", 0]
    assert reply["answer"] == "Both"
