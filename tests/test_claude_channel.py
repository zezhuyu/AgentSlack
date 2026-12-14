import json
import subprocess
import sys
import time
import uuid

from agent_slack import claude_channel, host_sessions


def test_live_channel_roundtrip(tmp_path, monkeypatch):
    sid = str(uuid.uuid4())
    # macOS limits Unix socket paths to 103 bytes.
    import tempfile
    with tempfile.TemporaryDirectory(dir="/tmp") as home:
        monkeypatch.setenv("HOME", home)
        path = claude_channel.endpoint(sid)
        with subprocess.Popen([sys.executable, "run.py", "--claude-channel", sid],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as proc:
            try:
                proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "initialize", "id": 1,
                                             "params": {"protocolVersion": "2025-06-18"}}) + "\n")
                proc.stdin.flush()
                result = json.loads(proc.stdout.readline())["result"]
                assert result["capabilities"]["experimental"] == {"claude/channel": {}}
                proc.stdin.write('{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
                proc.stdin.flush()
                for _ in range(100):
                    if path.is_socket():
                        break
                    time.sleep(.02)
                assert claude_channel.send(str(uuid.uuid4()), "wrong") is None
                token = claude_channel.send(sid, "continue\nplease")
                assert token
                msg = json.loads(proc.stdout.readline())
                assert msg["method"] == "notifications/claude/channel"
                assert msg["params"] == {"content": "continue\nplease", "meta": {"request_id": token}}
            finally:
                proc.stdin.close()
                proc.wait(timeout=5)
        assert not path.exists()


def test_live_reply_belongs_to_matching_turn(tmp_path, monkeypatch):
    transcript = tmp_path / "chat.jsonl"
    transcript.touch()
    def send(sid, body):
        rows = [
            {"type": "assistant", "message": {"content": "stale", "stop_reason": "end_turn"}},
            {"type": "user", "isMeta": True, "message": {"content":
                '<channel source="agent_slack_live" request_id="test-token">\nhello\n</channel>'}},
            {"type": "assistant", "message": {"content": "working", "stop_reason": "tool_use"}},
            {"type": "assistant", "message": {"content": "done", "stop_reason": "end_turn"}},
        ]
        transcript.write_text("".join(json.dumps(row) + "\n" for row in rows))
        return "test-token"
    monkeypatch.setattr(claude_channel, "send", send)
    assert host_sessions._live_claude_turn(transcript, "sid", "hello") == {"session_id": "sid", "reply": "done"}
    assert [m["body"] for m in host_sessions._claude_messages(transcript)[0]] == ["hello", "working", "done"]


def test_live_turn_streams_public_updates_before_final_text(tmp_path, monkeypatch):
    path = tmp_path / "live.jsonl"
    path.touch()
    state = {"status": "running"}
    monkeypatch.setitem(host_sessions._RESUMES, "live", state)

    def send(sid, body):
        def assistant(block, stop="tool_use", **flags):
            return {"type": "assistant", "message": {"content": [block], "stop_reason": stop}, **flags}

        rows = [
            {"type": "user", "isMeta": True, "message": {"content":
                '<channel source="agent_slack_live" request_id="token">hello</channel>'}},
            assistant({"type": "text", "text": "Checking"}),
            assistant({"type": "tool_use", "input": {"command": "hidden"}}),
            {"type": "user", "message": {"content": [{"type": "tool_result", "content": "hidden"}]}},
            assistant({"type": "text", "text": "hidden"}, isMeta=True),
            assistant({"type": "text", "text": "hidden"}, isSidechain=True),
            assistant({"type": "text", "text": "Testing"}),
            assistant({"type": "thinking", "thinking": "private"}, "end_turn"),
        ]
        path.write_text("".join(json.dumps(row) + "\n" for row in rows))
        return "token"

    def finish(delay):
        assert state["partial_text"] == "Checking\n\nTesting"
        with path.open("a") as out:
            out.write(json.dumps({"type": "assistant", "message": {"content": "Done", "stop_reason": "end_turn"}}) + "\n")

    monkeypatch.setattr(claude_channel, "send", send)
    monkeypatch.setattr(host_sessions.time, "sleep", finish)
    assert host_sessions._live_claude_turn(path, "live", "hello")["reply"] == "Done"
    assert [e["text"].strip() for e in state["events"]] == ["Checking", "Testing", "Done"]
