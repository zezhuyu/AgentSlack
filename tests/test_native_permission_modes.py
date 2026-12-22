import subprocess
from threading import Event

import pytest

from agent_slack import host_sessions as sessions


@pytest.mark.parametrize("mode", ["bypassPermissions", "danger-full-access", "--flag", None, [], 1])
def test_invalid_mode_never_queues(mode):
    with pytest.raises(ValueError, match="Invalid permission mode"):
        sessions.start_host_session_resume("unused", "text", permission_mode=mode)


@pytest.mark.parametrize("provider,mode", [
    ("claude", "plan"), ("claude", "default"), ("claude", "acceptEdits"),
    ("codex", "read-only"), ("codex", "workspace-write"),
    ("codex", "plan"), ("claude", "read-only"),
])
def test_provider_cli_mode(monkeypatch, tmp_path, provider, mode):
    path = tmp_path / "demo.jsonl"
    path.touch()
    monkeypatch.setattr(sessions, "_find_session_path_direct", lambda sid: (path, provider))
    monkeypatch.setattr(sessions, "_find_session_path", lambda sid: (path, provider))
    monkeypatch.setattr(sessions, "_summary", lambda *_: {
        "available": True, "project_root": str(tmp_path), "session_id": "demo"})
    monkeypatch.setattr(sessions.shutil, "which", lambda name: name)
    monkeypatch.setattr(sessions, "_live_claude_turn", lambda *_: pytest.fail("live injection ignores mode"))
    calls = []

    def invoke(cmd, *_):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "done", "")

    monkeypatch.setattr(sessions, "_run_resume_cli", invoke)
    monkeypatch.setattr(sessions, "_native_reply", lambda *_: {})
    if (provider == "codex") != (mode in {"read-only", "workspace-write"}):
        with pytest.raises(ValueError, match="Unsupported permission mode"):
            sessions.resume_host_session("demo", "message", permission_mode=mode)
        assert not calls
        return
    sessions.resume_host_session("demo", "message", permission_mode=mode)
    if provider == "codex":
        assert calls[0][:6] == ["codex", "exec", "--sandbox", mode, "resume", "demo"]
    else:
        assert calls[0][:3] == ["claude", "--permission-mode", mode]


def test_queued_permission_is_per_turn(monkeypatch):
    sid = "queue-permission-test"
    release, done = Event(), Event()
    seen = []

    def resume(session_id, body, **kwargs):
        seen.append(kwargs.get("permission_mode"))
        assert release.wait(4)
        return {"session_id": session_id, "reply": "done"}

    monkeypatch.setattr(sessions, "_find_session_path", lambda *_: None)
    monkeypatch.setattr(sessions, "resume_host_session", resume)
    sessions.start_host_session_resume(sid, "one", request_id="a")
    try:
        result = sessions.start_host_session_resume(
            sid, "two", request_id="b", permission_mode="plan", queue_if_busy=True,
            on_finished=lambda _: done.set())
        assert result["status"] == "queued"
    finally:
        release.set()
    assert done.wait(5)
    assert seen == [None, "plan"]
