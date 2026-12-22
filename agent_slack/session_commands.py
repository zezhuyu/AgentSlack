"""Provider context accounting and Codex's native compaction protocol."""
import json


def context_usage(rows, backend):
    for row in reversed(rows):
        if backend == "codex":
            event = row.get("payload")
            if not isinstance(event, dict) or event.get("type") != "token_count":
                continue
            info = event.get("info") or {}
            usage = info.get("last_token_usage") or {}
            if isinstance(usage.get("total_tokens"), int):
                return {"tokens": usage["total_tokens"], "window": info.get("model_context_window")}
        elif row.get("type") == "assistant":
            usage = (row.get("message") or {}).get("usage") or {}
            if isinstance(usage.get("input_tokens"), int):
                return {"tokens": sum(usage.get(k) or 0 for k in (
                    "input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))}
    return {}


def compact_thread(proc, session_id):
    """Drive stdio RPC without sending /compact as a user prompt."""
    def send(method, params, request=None):
        message = {"method": method, "params": params}
        if request is not None:
            message["id"] = request
        proc.stdin.write((json.dumps(message) + "\n").encode())
        proc.stdin.flush()

    send("initialize", {"clientInfo": {"name": "agent_slack", "version": "1"}}, 1)
    started = False
    for line in proc.stdout:
        msg = json.loads(line)
        if "error" in msg:
            raise ValueError(msg["error"].get("message", "Codex rejected compaction"))
        if msg.get("id") == 1 and "result" in msg:
            send("initialized", {})
            send("thread/resume", {"threadId": session_id}, 2)
        elif msg.get("id") == 2 and "result" in msg:
            if msg["result"]["thread"]["id"] != session_id:
                raise ValueError("Codex resumed a different thread")
            send("thread/compact/start", {"threadId": session_id}, 3)
            started = True
        elif started:
            params = msg.get("params") or {}
            if params.get("threadId") != session_id:
                continue
            method = msg.get("method")
            if method == "thread/compacted" or (
                method == "item/completed" and params["item"]["type"] == "contextCompaction"
            ):
                return {"reply": "Codex compacted the session context.", "session_id": session_id}
            if method in ("turn/completed", "error"):
                raise ValueError("Codex did not confirm compaction. Check the session before retrying.")
    raise ValueError("Codex disconnected before confirming compaction")
