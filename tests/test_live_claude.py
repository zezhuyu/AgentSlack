import sys

import pytest

from agent_slack import host_sessions, live_claude


def run_script(tmp_path, script, register, *, new=False):
    cli = tmp_path / "claude.py"
    cli.write_text("""
import json, sys
def receive():
    return json.loads(sys.stdin.readline())
def emit(**event):
    print(json.dumps(event), flush=True)
assert sys.argv[1:] == ["--print", "--output-format", "stream-json", "--input-format", "stream-json", "--replay-user-messages"]
assert receive()["message"]["content"] == "first"
""" + script)
    command = [sys.executable, str(cli), "--print", "--output-format", "stream-json"]
    return live_claude.run(command + (["--"] if new else []) + ["first"], str(tmp_path), None, "test-live", register)


def test_followup_keeps_stdin_open_across_initial_result(tmp_path, monkeypatch):
    events = []
    monkeypatch.setattr(host_sessions, "_resume_event", lambda sid, e: events.append(e))
    registrations = []

    def register(proc, send):
        registrations.append(send)
        if send:
            send("second\nline")
            send("third")

    result = run_script(tmp_path, """
followups = []
for expected in ["second\\nline", "third"]:
    msg = receive()
    assert msg["message"]["content"] == expected
    emit(type="command_lifecycle", command_uuid=msg["uuid"], state="queued")
    followups.append(msg)
emit(type="result", result="initial")
for msg in followups:
    emit(type="command_lifecycle", command_uuid=msg["uuid"], state="started")
    emit(**msg)
emit(type="result", result="combined")
assert sys.stdin.read() == ""
""", register, new=True)
    assert result.returncode == 0, result.stderr
    assert [e.get("result") for e in events if e["type"] == "result"] == ["initial", "combined"]
    assert host_sessions._native_reply("claude", result, "test-live")["reply"] == "combined"
    assert registrations[-1] is None
    with pytest.raises(ValueError, match="finished"):
        registrations[0]("late")


def test_unacknowledged_write_is_uncertain_not_retried(tmp_path):
    def register(proc, send):
        if send:
            with pytest.raises(TimeoutError, match="Check the transcript"):
                send("one followup")

    with pytest.raises(ValueError, match="unprocessed"):
        run_script(tmp_path, """
assert receive()["message"]["content"] == "one followup"
emit(type="result", result="initial")
""", register)


def test_single_prompt_closes_stdin_on_result(tmp_path):
    result = run_script(tmp_path, """
emit(type="result", result="finished")
assert sys.stdin.read() == ""
""", lambda *_: None)
    assert result.returncode == 0
    assert "finished" in result.stdout
