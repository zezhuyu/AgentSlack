"""Send running Claude Code sessions additional prompts through the same process."""
from __future__ import annotations

import json
import subprocess
import threading
import time
import uuid

from . import host_sessions as host


def run(command, cwd, env, sid, register):
    # New-session commands end in "--", prompt. Resume commands end in prompt.
    args = command[:-2] if command[-2] == "--" else command[:-1]
    args = [*args, "--input-format", "stream-json", "--replay-user-messages"]
    try:
        proc = subprocess.Popen(args, cwd=cwd, env=env, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    except OSError as exc:
        raise ValueError(f"Could not start Claude: {exc}") from exc

    lock = threading.Condition()
    pending = set()
    unconfirmed = set()
    closed = False
    stdout, stderr = [], []
    finished_early = False
    finished = threading.Event()

    def write(text, followup):
        uid = str(uuid.uuid4())
        data = {"type": "user", "uuid": uid, "session_id": "", "parent_tool_use_id": None,
                "message": {"role": "user", "content": text}}
        with lock:
            if closed or proc.poll() is not None:
                raise ValueError("Claude finished before the message could be sent")
            if followup:
                pending.add(uid)
                unconfirmed.add(uid)
        try:
            proc.stdin.write((json.dumps(data) + "\n").encode())
            proc.stdin.flush()
        except (OSError, ValueError) as exc:
            with lock:
                pending.discard(uid)
                unconfirmed.discard(uid)
            if followup:
                raise TimeoutError("Claude disconnected. Check the transcript before retrying.") from exc
            raise ValueError("Claude closed its input before starting") from exc
        if followup:
            with lock:
                lock.wait_for(lambda: uid not in unconfirmed or closed, timeout=10)
                if uid in unconfirmed:
                    raise TimeoutError("Claude has not confirmed delivery. Check the transcript before retrying.")

    def send(text):
        write(text, True)

    def read_events():
        nonlocal closed
        try:
            for raw in proc.stdout:
                stdout.append(raw)
                with host._RESUME_LOCK:
                    host._RESUME_OUTPUT.add((sid, proc.pid))
                try:
                    event = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                kind = event.get("type")
                with lock:
                    if kind == "command_lifecycle" and event.get("state") in ("queued", "started", "completed"):
                        uid = event.get("command_uuid")
                        unconfirmed.discard(uid)
                        if event["state"] != "queued":
                            pending.discard(uid)
                    elif kind == "user":
                        uid = event.get("uuid")
                        unconfirmed.discard(uid)
                        pending.discard(uid)
                    # A result can precede the start of a follow-up already
                    # accepted by the CLI. Keep stdin open until it runs.
                    elif kind == "result" and (not pending or event.get("is_error")):
                        closed = True
                        finished.set()
                    lock.notify_all()
                host._resume_event(sid, event)
                if finished.is_set():
                    return
        finally:
            with lock:
                closed = True
                lock.notify_all()

    def read_errors():
        for raw in proc.stderr:
            stderr.append(raw)

    readers = [threading.Thread(target=target, daemon=True) for target in (read_events, read_errors)]
    for reader in readers:
        reader.start()
    try:
        write(command[-1], False)
        register(proc, send)
        deadline = time.monotonic() + host._resume_timeout()
        while proc.poll() is None and not finished.wait(0.1):
            if time.monotonic() >= deadline:
                raise ValueError("Timed out waiting for Claude")
        if finished.is_set():
            try:
                proc.stdin.close()
            except BrokenPipeError:
                pass
            try:
                proc.wait(timeout=host.RESUME_RESULT_GRACE)
            except subprocess.TimeoutExpired:
                finished_early = True
                host._kill_group(proc)
    finally:
        with lock:
            closed = True
            lock.notify_all()
        register(proc, None)
        if proc.poll() is None:
            host._kill_group(proc)
        for reader in readers:
            reader.join(timeout=2)
        with host._RESUME_LOCK:
            host._RESUME_OUTPUT.discard((sid, proc.pid))
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            try:
                stream.close()
            except OSError:
                pass
    if pending and not proc.returncode:
        raise ValueError("Claude exited with unprocessed messages. Check the transcript before retrying.")
    return subprocess.CompletedProcess(command, 0 if finished_early else proc.returncode,
                                       b"".join(stdout).decode(errors="replace"),
                                       b"".join(stderr).decode(errors="replace"))
