import pytest
from agent_slack import host_sessions as host, live_codex


@pytest.fixture
def active(monkeypatch):
    monkeypatch.setattr(host, "_RESUME_RECEIPTS", {})
    monkeypatch.setattr(host, "_RESUME_ACTIVE_TOKEN", {"s": "token"})
    monkeypatch.setattr(host, "_RESUMES", {"s": {"backend": "codex", "token": "token", "request_id": "original", "status": "running"}})
    monkeypatch.setattr(host, "_RESUME_QUEUES", {"s": []})
    sent = []
    monkeypatch.setattr(live_codex, "steer", lambda *args: sent.append(args))
    return sent


def test_steering_preserves_running_turn_and_deduplicates(active):
    for _ in range(2):
        assert host.steer_host_session("s", "now", "n")["status"] == "completed"
    assert active == [("s", "now", "n")]
    assert host.host_session_resume_status("s", request_id="n")["status"] == "completed"
    assert host._RESUMES["s"]["request_id"] == "original"


def test_promote_uses_original_payload_and_leaves_rest_in_order(active, monkeypatch):
    for key in "abc":
        host.start_host_session_resume("s", key, request_id=key, queue_if_busy=True)
    assert host.steer_host_session("s", "changed", "b", promote=True)["status"] == "completed"
    assert active == [("s", "b", "b")]
    def unavailable(*args):
        raise live_codex.Unavailable()
    monkeypatch.setattr(live_codex, "steer", unavailable)
    assert host.steer_host_session("s", "a", "a", promote=True)["status"] == "queued"
    assert [q["body"] for q in host._RESUME_QUEUES["s"]] == ["a", "c"]


def test_lost_claude_ack_cannot_resubmit(active, monkeypatch):
    def send(text):
        active.append(text)
        raise TimeoutError()
    monkeypatch.setattr(host, "_LIVE_INPUTS", {"s": ("token", send)})
    with pytest.raises(ValueError, match="uncertain"):
        host.steer_host_session("s", "hi", "x")
    assert host.start_host_session_resume("s", "hi", request_id="x", queue_if_busy=True)["status"] == "failed"
    assert active == ["hi"]
    assert not host._RESUME_QUEUES["s"]
