"""Deliver follow-ups directly to the active Codex daemon turn."""
import socket

from . import host_answers, host_sessions
from .realtime.protocol import ConnectionClosed


class Unavailable(ValueError):
    """No steer was attempted, so the caller can safely queue the prompt."""


def is_available() -> bool:
    return bool(host_sessions._codex_server_args())


def steer(sid: str, text: str, request_id: str = "") -> None:
    """Confirm the same turn accepted the input. Never start a replacement turn."""
    attempted = False
    try:
        with socket.socket(socket.AF_UNIX) as sock:
            ws = host_answers._connect(sock)
            turns = host_answers._rpc(ws, 2, "thread/turns/list", {
                "threadId": sid, "limit": 1, "itemsView": "notLoaded",
            })["data"]
            if not turns or turns[0]["status"] != "inProgress" or not turns[0]["id"]:
                raise Unavailable("Codex has no active turn to steer.")
            turn_id = turns[0]["id"]
            params = {
                "threadId": sid,
                "expectedTurnId": turn_id,
                "input": [{"type": "text", "text": text, "text_elements": []}],
            }
            if request_id:
                params["clientUserMessageId"] = request_id
            attempted = True
            response = host_answers._rpc(ws, 3, "turn/steer", params)
            if response["turnId"] != turn_id:
                raise ValueError("Unexpected Codex turn ID")
    except Unavailable:
        raise
    except (OSError, ConnectionClosed, KeyError, TypeError, ValueError) as exc:
        if attempted:
            raise ValueError("Codex delivery uncertain. Check the transcript before retrying.") from exc
        raise Unavailable("Could not reach the active Codex turn.") from exc


def thread_status(sid):
    """Read only the status, without resuming the thread or fetching its turns."""
    try:
        with socket.socket(socket.AF_UNIX) as sock:
            ws = host_answers._connect(sock)
            return host_answers._rpc(ws, 2, "thread/read", {
                "threadId": sid, "includeTurns": False,
            })["thread"]["status"]
    except (OSError, ConnectionClosed, KeyError, TypeError, ValueError):
        return None


def loaded_statuses():
    """One bounded background refresh for the sidebar, never one RPC per transcript."""
    import time
    statuses = {}
    deadline = time.monotonic() + 4
    with socket.socket(socket.AF_UNIX) as sock:
        ws = host_answers._connect(sock)
        ids = host_answers._rpc(ws, 2, "thread/loaded/list", {"limit": 200})["data"]
        for index, sid in enumerate(ids):
            if time.monotonic() >= deadline:
                break
            try:
                statuses[sid] = host_answers._rpc(ws, index + 3, "thread/read", {
                    "threadId": sid, "includeTurns": False,
                })["thread"]["status"]
            except (KeyError, ValueError):
                continue
    return statuses
