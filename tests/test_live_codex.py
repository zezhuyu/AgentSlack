import pytest

from agent_slack import host_answers, live_codex


@pytest.fixture
def daemon(monkeypatch):
    calls = []
    replies = {
        "thread/turns/list": {"data": [{"id": "active", "status": "inProgress"}]},
        "turn/steer": {"turnId": "active"},
    }

    def rpc(ws, number, method, params):
        calls.append((method, params))
        result = replies[method]
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(host_answers, "_connect", lambda sock: object())
    monkeypatch.setattr(host_answers, "_rpc", rpc)
    return calls, replies


def test_steer_targets_current_turn_without_starting_another(daemon):
    calls, _ = daemon
    live_codex.steer("thread", "change direction\nnow", "request")
    assert calls == [
        ("thread/turns/list", {"threadId": "thread", "limit": 1, "itemsView": "notLoaded"}),
        ("turn/steer", {
            "threadId": "thread", "expectedTurnId": "active", "clientUserMessageId": "request",
            "input": [{"type": "text", "text": "change direction\nnow", "text_elements": []}],
        }),
    ]


@pytest.mark.parametrize("result", [{"data": []}, {"data": [{"status": "completed"}]}, TimeoutError()])
def test_no_active_turn_is_safe_to_queue(daemon, result):
    calls, replies = daemon
    replies["thread/turns/list"] = result
    with pytest.raises(live_codex.Unavailable):
        live_codex.steer("thread", "hello")
    assert len(calls) == 1


@pytest.mark.parametrize("result", [{"turnId": "different"}, {}, TimeoutError(), ValueError()])
def test_missing_ack_must_not_trigger_replay(daemon, result):
    calls, replies = daemon
    replies["turn/steer"] = result
    with pytest.raises(ValueError, match="uncertain") as error:
        live_codex.steer("thread", "hello")
    assert not isinstance(error.value, live_codex.Unavailable)
    assert len(calls) == 2


def test_old_transcript_keeps_live_approval_visible(monkeypatch):
    import time
    from agent_slack import host_sessions as host
    monkeypatch.setattr(host, "_codex_checked", time.monotonic())
    monkeypatch.setattr(host, "_codex_snapshot", {"thread": {"type": "active", "activeFlags": ["waitingOnApproval"]}})
    row = host._public_summary({"session_id": "thread", "agent_type": "codex",
                                "running_hint": True, "updated_epoch": time.time() - 36000})
    assert row["status"] == "Running"
    assert row["waiting_on_approval"]


@pytest.mark.parametrize("queued", [False, True])
def test_remote_busy_rejection_respects_delivery_choice(tmp_path, monkeypatch, queued):
    import subprocess
    from agent_slack import host_sessions as host
    path = tmp_path / "thread.jsonl"
    path.touch()
    monkeypatch.setattr(host, "_find_session_path_direct", lambda sid: (path, "codex"))
    monkeypatch.setattr(host, "_summary", lambda *_: {"session_id":"thread","project_root":str(tmp_path),"available":True})
    monkeypatch.setattr(host, "_codex_server_args", lambda: ["--remote","unix://"])
    monkeypatch.setattr(host.shutil, "which", lambda _: "/usr/bin/codex")
    monkeypatch.setattr(host._RESUME_CONTEXT, "defer_until_idle", queued, raising=False)
    monkeypatch.setattr(host._RESUME_CONTEXT, "request_id", "r", raising=False)
    calls = []
    def run(*args):
        calls.append("resume")
        if len(calls) == 1:
            return subprocess.CompletedProcess([], 1, "", "Reading additional input from stdin. Close stdin to start the turn.\nError: remote thread already has an active turn\n")
        return subprocess.CompletedProcess([], 0, "done", "")
    monkeypatch.setattr(host, "_run_resume_cli", run)
    monkeypatch.setattr(live_codex, "steer", lambda *args: calls.append(args))
    monkeypatch.setattr(live_codex, "thread_status", lambda sid: calls.append("check") or {"type":"idle"})
    result = host.resume_host_session("thread", "adjust")
    if queued:
        assert calls == ["resume", "check", "resume"]
        assert result["reply"] == "done"
    else:
        assert calls == ["resume", ("thread","adjust","r")]
        assert result["steered"]
