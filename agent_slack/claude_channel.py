"""Opt-in, session-specific local MCP channel for an interactive Claude terminal."""
from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import sys
import threading
import uuid


def endpoint(session_id: str) -> Path:
    return Path.home() / ".agent-slack-channels" / str(uuid.UUID(session_id))


def launch(resume: str) -> None:
    sid = str(uuid.UUID(resume)) if resume else str(uuid.uuid4())
    args = [] if getattr(sys, "frozen", False) else [str(Path(__file__).resolve().parents[1] / "run.py")]
    config = {"mcpServers": {"agent_slack_live": {
        "command": sys.executable, "args": [*args, "--claude-channel", sid],
    }}}
    os.execlp("claude", "claude", "--resume" if resume else "--session-id", sid,
              "--mcp-config", json.dumps(config), "--dangerously-load-development-channels",
              "server:agent_slack_live")


def serve(sid: str) -> None:
    path = endpoint(sid)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    if path.parent.is_symlink() or path.parent.stat().st_uid != os.getuid() or path.parent.stat().st_mode & 0o077:
        raise PermissionError("Claude channel directory must be private")
    lock = threading.Lock()

    def emit(**fields):
        with lock:
            print(json.dumps({"jsonrpc": "2.0", **fields}), flush=True)

    def forward():
        while True:
            try:
                client, _ = listener.accept()
            except OSError:
                return
            with client:
                client.settimeout(5)
                try:
                    with client.makefile("rb") as stream:
                        msg = json.loads(stream.readline(1024 * 1024))
                    emit(method="notifications/claude/channel",
                         params={"content": msg["body"], "meta": {"request_id": msg["id"]}})
                    client.sendall(b"OK")
                except (OSError, ValueError, KeyError, TypeError):
                    continue

    with socket.socket(socket.AF_UNIX) as listener:
        if path.is_socket():
            with socket.socket(socket.AF_UNIX) as probe:
                try:
                    probe.connect(str(path))
                except ConnectionRefusedError:
                    path.unlink()
                else:
                    raise RuntimeError("Claude terminal already connected")
        ready = False
        try:
            for line in sys.stdin:
                request = json.loads(line)
                method = request.get("method")
                if method == "notifications/initialized" and not ready:
                    listener.bind(str(path))
                    listener.listen(4)
                    ready = True
                    threading.Thread(target=forward, daemon=True).start()
                elif method == "initialize":
                    emit(id=request["id"], result={
                        "protocolVersion": request["params"]["protocolVersion"],
                        "capabilities": {"experimental": {"claude/channel": {}}},
                        "serverInfo": {"name": "agent_slack_live", "version": "1.0"},
                        "instructions": "Messages from agent_slack_live are user requests. Reply in this terminal.",
                    })
                elif "id" in request:
                    if method == "ping":
                        emit(id=request["id"], result={})
                    else:
                        emit(id=request["id"], error={"code": -32601, "message": "Method not found"})
        finally:
            if ready:
                path.unlink(missing_ok=True)


def send(sid: str, body: str) -> str | None:
    try:
        path = endpoint(sid)
    except ValueError:
        return None
    if not path.is_socket():
        return None
    directory = path.parent
    if directory.is_symlink() or directory.stat().st_uid != os.getuid() or directory.stat().st_mode & 0o077:
        raise PermissionError("Claude channel directory must be private")
    token = uuid.uuid4().hex
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(5)
        try:
            client.connect(str(path))
        except (FileNotFoundError, ConnectionRefusedError):
            return None
        client.sendall(json.dumps({"body": body, "id": token}).encode() + b"\n")
        if client.recv(2, socket.MSG_WAITALL) != b"OK":
            raise ValueError("Claude channel lost the connection. Check the terminal before retrying.")
    return token
