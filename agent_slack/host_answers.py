"""Answer a currently pending native question without replaying the original prompt."""
import base64
import json
import os
import socket
import threading
import time

from . import host_sessions, permissions
from .realtime.protocol import ConnectionClosed, WebSocketConnection, accept_key

_lock = threading.Lock()
_submitted = {}


def _connect(sock):
    path = host_sessions._roots()[1].parent / "app-server-control" / "app-server-control.sock"
    sock.settimeout(5)
    sock.connect(str(path))
    key = base64.b64encode(os.urandom(16)).decode()
    sock.sendall(("GET / HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                  f"Sec-WebSocket-Version: 13\r\nSec-WebSocket-Key: {key}\r\n\r\n").encode())
    header = bytearray()
    while len(header) < 8192 and not header.endswith(b"\r\n\r\n"):
        char = sock.recv(1)
        if not char:
            raise ConnectionClosed()
        header.extend(char)
    if not header.startswith(b"HTTP/1.1 101 ") or accept_key(key).encode() not in header:
        raise ConnectionClosed()
    ws = WebSocketConnection(sock, client=True)
    _rpc(ws, 1, "initialize", {"clientInfo": {"name": "agent_slack", "version": "1.0"}})
    ws.send_json({"method": "initialized", "params": {}})
    return ws


def _rpc(ws, request_id, method, params):
    ws.send_json({"id": request_id, "method": method, "params": params})
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        response = json.loads(ws.recv_message().payload)
        if response.get("id") != request_id or "method" in response:
            continue
        if "error" in response:
            raise ValueError("Codex could not accept this answer. Check the original session.")
        return response["result"]
    raise TimeoutError()


def _codex_answer(sid, question, answers):
    if question.get("tool") != "request_user_input_async" or not question.get("turn_id"):
        raise ValueError("This question requires the original Codex client. Your selections are preserved.")
    replies = [{"question": item["text"], "answer": answers[item["text"]],
                "questionItemId": json.dumps([question["tool"], question["id"], item["index"]], separators=(",", ":"))}
               for item in question["items"]]
    text = "<send_user_message_question_reply>\n" + json.dumps(replies) + "\n</send_user_message_question_reply>"
    params = {"threadId": sid, "input": [{"type": "text", "text": text, "text_elements": []}]}
    with socket.socket(socket.AF_UNIX) as sock:
        try:
            ws = _connect(sock)
            turns = _rpc(ws, 2, "thread/turns/list", {"threadId": sid, "limit": 1})["data"]
        except (OSError, ConnectionClosed, KeyError) as exc:
            raise ValueError("Could not reach Codex. Reconnect the original session and try again.") from exc
        if not turns or turns[0]["id"] != question["turn_id"]:
            raise ValueError("The session moved on. Refresh the question before answering.")
        if turns[0]["status"] == "inProgress":
            params["expectedTurnId"] = question["turn_id"]
            result = _rpc(ws, 3, "turn/steer", params)
            if result.get("turnId") == question["turn_id"]:
                return
        elif turns[0]["status"] == "completed":
            result = _rpc(ws, 3, "turn/start", params)
            if result.get("turn", {}).get("id"):
                return
        raise ValueError("Codex did not confirm delivery. Check the session before retrying.")


def _claude_answer(sid, answers):
    matches = [p for p in permissions.store.list()
               if p["status"] == "pending" and p["source"] == "claude" and p["session_id"] == sid
               and p["tool_name"] == "AskUserQuestion"
               and [q["question"] for q in p["tool_input"]["questions"]] == list(answers)]
    if len(matches) == 1:
        status, _ = permissions.store.decide(matches[0]["request_id"], "allow", answers=answers)
        if status == 200:
            return
    raise ValueError("Claude’s answer window is unavailable. Answer in the terminal.")


def answer_question(sid, question_id, answers):
    found = host_sessions._find_session_path_direct(sid)
    if not found:
        raise ValueError("This session is unavailable.")
    path, provider = found
    summary = host_sessions._summary(path, provider)
    question = host_sessions._public_summary(summary).get("awaiting") if summary and summary["session_id"] == sid else None
    if not question or question["kind"] != "question" or question["id"] != question_id:
        raise ValueError("This question is no longer pending.")
    titles = [item["text"] for item in question["items"]]
    if (not isinstance(answers, dict) or set(answers) != set(titles)
            or any(not isinstance(a, str) or not a.strip() or len(a) > 4096 for a in answers.values())):
        raise ValueError("Please answer each question.")
    key = (sid, question_id)
    with _lock:
        if key in _submitted:
            raise ValueError("This answer was already submitted. Check the session.")
        _submitted[key] = True
    try:
        if provider == "claude":
            _claude_answer(sid, {title: answers[title] for title in titles})
        else:
            _codex_answer(sid, question, answers)
    except ValueError:
        with _lock:
            _submitted.pop(key, None)
        raise
    except (OSError, ConnectionClosed, KeyError) as exc:
        raise ValueError("Could not confirm delivery. Check the original session before retrying.") from exc
    with _lock:
        if len(_submitted) > 500:
            _submitted.pop(next(iter(_submitted)))
    return {"ok": True}
