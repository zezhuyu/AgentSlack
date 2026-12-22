from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import claude_channel
from .titles import is_injected, short_title

_SUMMARY_CACHE: dict[str, tuple[int, int, dict[str, Any] | None]] = {}
_CHILD_CACHE: dict[str, tuple[int, int, dict[str, Any] | None]] = {}
# A completed worker starts the next queued turn under the same lock.
_RESUME_LOCK = threading.RLock()
_STARTING_THREADS: dict[str, str] = {}  # native Codex ID -> launch job until first turn finishes
_RESUME_QUEUES: dict[str, list[dict[str, Any]]] = {}
_RESUME_RECEIPTS: dict[tuple[str, str], dict[str, Any]] = {}
_NOTIFY_STATE_LOCK = threading.RLock()
_RESUMES: dict[str, dict[str, Any]] = {}
_RESUME_OUTPUT: set[tuple[str, int]] = set()
_TRANSCRIPT_CACHE: dict[str, tuple[int, int, int, bytes, list[dict[str, Any]]]] = {}
_RESUME_ALIASES: dict[str, str] = {}
_RESUME_ALIAS_TIMESTAMPS: dict[str, float] = {}
_RESUME_ALIASES_LOADED = False
_RESUME_ALIASES_LOCK = threading.Lock()
_CHILD_FILES_CACHE: dict[str, tuple[float, list[tuple[Path, str, str]]]] = {}
_CHILD_FILES_LOCK = threading.Lock()
_CHILD_FILES_TTL = 2.0

_TRANSCRIPT_INJECTION_BLOCKS = re.compile(
    r"<(system-reminder|claude-mem-context|claude-mem)\b[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL
)
_CLAUDE_COMMAND_WRAPPER = re.compile(
    r"<command-name>\s*(.*?)\s*</command-name>(?:\s*<command-args>(.*?)</command-args>)?",
    re.IGNORECASE | re.DOTALL,
)


def _display_transcript_text(body: str, role: str) -> str:
    """Remove provider-injected context and render Claude slash-command wrappers as the command."""
    body = _TRANSCRIPT_INJECTION_BLOCKS.sub("", body)
    if "claude-mem" in body.lower():
        return ""
    if role == "user":
        replies = _question_reply(body)
        if replies is not None:
            return "\n\n".join(f"Re: {r.get('question', '')}\n{r.get('answer', '')}" for r in replies)
        body = _CLAUDE_COMMAND_WRAPPER.sub(
            lambda match: " ".join(part.strip() for part in match.groups() if part and part.strip()), body
        )
        if is_injected(body):
            return ""
    return body.strip()


def _final_fingerprint(path: Path, backend: str) -> str:
    try:
        rows_raw = _transcript_rows(path)
        if backend == "claude":
            turn_start = max((i for i, row in enumerate(rows_raw) if row.get("type") == "user" and not any(isinstance(b, dict) and b.get("type") == "tool_result" for b in ((row.get("message") or {}).get("content") or []))), default=-1)
            turn_rows = rows_raw[turn_start + 1:]
            assistants = [row for row in turn_rows if row.get("type") == "assistant" and not row.get("isSidechain") and not row.get("isMeta")]
            final_marker = bool(assistants) and (assistants[-1].get("message") or {}).get("stop_reason") == "end_turn"
            pending_tools = set()
            completed_tools = set()
            for row in turn_rows:
                message = row.get("message") or {}
                for block in message.get("content") or []:
                    if isinstance(block, dict) and block.get("type") == "tool_use": pending_tools.add(str(block.get("id") or ""))
                    if isinstance(block, dict) and block.get("type") == "tool_result": completed_tools.add(str(block.get("tool_use_id") or ""))
            final_marker = final_marker and pending_tools <= completed_tools
        else:
            turn_start = max((i for i, row in enumerate(rows_raw) if row.get("type") == "response_item" and (row.get("payload") or {}).get("role") == "user"), default=-1)
            turn_rows = rows_raw[turn_start + 1:]
            terminal = next(((row.get("payload") or {}).get("type") for row in reversed(turn_rows) if row.get("type") == "event_msg" and (row.get("payload") or {}).get("type") in {"task_complete", "turn_aborted"}), None)
            final_marker = terminal != "turn_aborted" and (terminal == "task_complete" or any(row.get("type") == "response_item" and (row.get("payload") or {}).get("type") == "message" and (row.get("payload") or {}).get("phase") == "final_answer" for row in turn_rows))
        if not final_marker:
            return ""
        if backend == "claude":
            rows = _claude_messages(path, rows_raw)[0]
        else:
            rows = _codex_messages(path, turn_rows)[0]
        answer = next((item["body"] for item in reversed(rows)
                       if item["author_type"] == "assistant" and item.get("phase") != "commentary"), "")
        return hashlib.sha256(answer.encode("utf-8")).hexdigest() if answer else ""
    except (OSError, ValueError):
        return ""


def _turn_has_terminal_marker(path: Path, backend: str) -> bool:
    try:
        rows = _transcript_rows(path)
    except (OSError, ValueError):
        return False
    if backend == "claude":
        assistants = [r for r in rows if r.get("type") == "assistant" and not r.get("isSidechain") and not r.get("isMeta")]
        return bool(assistants) and (assistants[-1].get("message") or {}).get("stop_reason") in {"end_turn", "stop_sequence"}
    terminal = next(((r.get("payload") or {}).get("type") for r in reversed(rows)
                     if r.get("type") == "event_msg" and (r.get("payload") or {}).get("type") in {"task_complete", "turn_aborted"}), None)
    return terminal is not None


def _last_turn_incomplete(path: Path, backend: str, rows: list[dict[str, Any]] | None = None) -> bool:
    """Warn only when the transcript gives evidence that its latest turn was interrupted."""
    try:
        rows = rows if rows is not None else _transcript_rows(path)
        if backend == "claude":
            if time.time() - path.stat().st_mtime < 15 * 60:
                return False
            turn_start = max((i for i, row in enumerate(rows) if row.get("type") == "user"
                              and not any(isinstance(block, dict) and block.get("type") == "tool_result"
                                          for block in ((row.get("message") or {}).get("content") or []))), default=-1)
            turn = rows[turn_start + 1:]
            assistants = [row for row in turn if row.get("type") == "assistant" and not row.get("isSidechain")]
            if not assistants or (assistants[-1].get("message") or {}).get("stop_reason") != "tool_use":
                return False
            pending, completed = set(), set()
            for row in turn:
                for block in ((row.get("message") or {}).get("content") or []):
                    if isinstance(block, dict) and block.get("type") == "tool_use":
                        pending.add(str(block.get("id") or ""))
                    elif isinstance(block, dict) and block.get("type") == "tool_result":
                        completed.add(str(block.get("tool_use_id") or ""))
            return bool(pending - completed)
        terminal_events = [str((row.get("payload") or {}).get("type")) for row in rows
                           if row.get("type") == "event_msg" and
                           (row.get("payload") or {}).get("type") in {"task_started", "task_complete", "turn_aborted"}]
        return bool(terminal_events and terminal_events[-1] in {"task_started", "turn_aborted"})
    except (OSError, ValueError):
        return False


def mark_host_session_notified(data_root: Path, session_id: str, fingerprint: str) -> None:
    """Deduplicate completion pushes shared by resume and transcript watcher."""
    claim_host_session_notification(data_root, session_id, fingerprint)


def claim_host_session_notification(data_root: Path, session_id: str, fingerprint: str) -> bool:
    """Atomically claim a completion fingerprint before either push path sends."""
    path = Path(data_root) / "host_session_notify.json"
    with _NOTIFY_STATE_LOCK:
        state = _load_notify_state(path)
        record = state.setdefault(session_id, {})
        if record.get("notified") == fingerprint:
            return False
        record["notified"] = fingerprint
        _save_notify_state(path, state)
        return True


def _load_notify_state(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_notify_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    state = dict(list(state.items())[-1000:])
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(state), encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _notify_question(data_root: Path, sid: str, summary: dict, awaiting: dict) -> None:
    from .push import notify_run_finished
    lead = "Plan ready for approval" if awaiting.get("kind") == "plan" else "Waiting for your answer"
    title = str(summary.get("title") or "Host session")
    body = f"{lead}: {awaiting.get('text') or ''}"
    # The packaged desktop supplies a private pipe. Web Push works independently.
    if os.environ.get("AGENT_SLACK_QUESTION_FD") == "3":
        try:
            os.write(3, (json.dumps({"title": title[:80], "body": body[:300], "sid": sid}) + "\n").encode())
        except OSError:
            pass
    notify_run_finished(data_root, title=title, body=body, deep_link=f"#host={sid}")


class HostSessionWatcher:
    def __init__(self, data_root: Path, interval: float = 5.0):
        self.data_root, self.interval = Path(data_root), interval
        self.stop_event = threading.Event()
        self.thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._pending: dict[str, tuple[str, float, int]] = {}

    def poll_once(self) -> None:
        path = self.data_root / "host_session_notify.json"
        with self._lock, _NOTIFY_STATE_LOCK:
            state = _load_notify_state(path)
            now = time.time()
            session_files = _session_files()
            by_session: dict[str, tuple[Path, str]] = {}
            for candidate_path, candidate_backend in session_files:
                candidate = _summary(candidate_path, candidate_backend)
                if candidate:
                    by_session.setdefault(str(candidate.get("session_id")), (candidate_path, candidate_backend))
            for summary in list_host_sessions():
                if summary.get("is_subagent"):
                    continue
                sid = str(summary.get("session_id") or "")
                if not sid or summary.get("agent_type") not in {"claude", "codex"}:
                    continue
                key = sid
                old = state.get(key)
                status = summary.get("status")
                found_path, backend = by_session.get(sid, (None, ""))
                awaiting = summary.get("awaiting")
                first_seen = old is None
                if first_seen:
                    old = state[key] = {"status": status, "fingerprint": "", "notified": ""}
                previous = old.get("status")
                old["status"] = status
                if awaiting and awaiting.get("id") and old.get("awaiting_notified") != awaiting["id"]:
                    old["awaiting_notified"] = awaiting["id"]
                    try:
                        timestamp = awaiting.get("at") if first_seen else summary.get("updated_at")
                        recent = now - datetime.fromisoformat(str(timestamp)).timestamp() < 30 * 60
                    except ValueError:
                        recent = False
                    if recent:
                        _notify_question(self.data_root, sid, summary, awaiting)
                if status != "Running" and found_path and (previous == "Running" or key in self._pending):
                    fingerprint = _final_fingerprint(found_path, backend)
                else:
                    fingerprint = ""
                old["fingerprint"] = fingerprint or old.get("fingerprint", "")
                if status != "Running" and fingerprint and (previous == "Running" or key in self._pending):
                    candidate = self._pending.get(key)
                    if candidate and candidate[0] == fingerprint:
                        count = candidate[2] + 1
                        started = candidate[1]
                    else:
                        count, started = 1, now
                    self._pending[key] = (fingerprint, started, count)
                    if (count >= 2 or now - started >= 3) and old.get("notified") != fingerprint:
                        if claim_host_session_notification(self.data_root, sid, fingerprint):
                            try:
                                from .push import notify_run_finished
                                notify_run_finished(self.data_root, title=str(summary.get("title") or summary.get("project_name") or "Host session"), body=str(next((m["body"] for m in reversed((get_host_session(sid) or {}).get("messages", [])) if m.get("author_type") == "assistant"), "Run completed")), deep_link=f"#host={sid}")
                            except Exception:
                                pass
                        old["notified"] = fingerprint
                    continue
                self._pending.pop(key, None)
            _save_notify_state(path, state)

    def _run(self) -> None:
        while not self.stop_event.is_set():
            try: self.poll_once()
            except Exception: pass
            self.stop_event.wait(self.interval)

    def start(self) -> None:
        if self.thread and self.thread.is_alive(): return
        self.stop_event.clear()
        self.thread = threading.Thread(target=self._run, name="host-session-watcher", daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        if self.thread and self.thread.is_alive(): self.thread.join(timeout=max(1, self.interval + 1))


def _claude_background_conflict(result: subprocess.CompletedProcess[str]) -> bool:
    candidates = [result.stderr or "", result.stdout or ""]
    for candidate in tuple(candidates):
        for line in candidate.splitlines():
            try:
                payload = json.loads(line)
            except ValueError:
                continue
            if isinstance(payload, dict):
                candidates.extend(str(payload[key]) for key in ("error", "message", "result") if payload.get(key))
    return any(re.search(r"session\s+is\s+running\s+in\s+the\s+background", value, re.IGNORECASE)
               for value in candidates)


def _release_idle_claude(executable: str, session_id: str, result: subprocess.CompletedProcess[str]) -> bool:
    """Release only a finished local owner after an unambiguous pre-turn rejection."""
    if result.returncode != 1 or (result.stdout or "").strip():
        return False
    match = re.search(r"(?m)^Error: That session is running in the background \(([0-9a-f]{8})\)", result.stderr or "")
    if not match or match[1] != session_id[:8]:
        return False
    token = getattr(_RESUME_CONTEXT, "token", None)
    try:
        if str(uuid.UUID(session_id)) != session_id:
            return False
        options = dict(cwd=str(Path.home()), stdin=subprocess.DEVNULL, capture_output=True,
                       text=True, timeout=10, check=True)
        agents = json.loads(subprocess.run([executable, "agents", "--json"], **options).stdout)
        if not isinstance(agents, list) or not all(isinstance(a, dict) for a in agents):
            return False
        owners = [a for a in agents if a.get("id") == match[1] or a.get("sessionId") == session_id]
        if len(owners) != 1:
            return False
        owner = owners[0]
        if (owner.get("sessionId"), owner.get("id"), owner.get("kind"), owner.get("state"), owner.get("status")) != (
                session_id, match[1], "background", "done", "idle"):
            return False
        with _RESUME_LOCK:
            job = _RESUMES.get(session_id, {})
            if token and (job.get("token") != token or job.get("status") != "running" or job.get("source") != "local"):
                return False
        subprocess.run([executable, "stop", match[1]], **options)
        return True
    except (ValueError, OSError, subprocess.SubprocessError):
        return False


def _codex_active_writer_conflict(result: subprocess.CompletedProcess[str]) -> bool:
    output = f"{result.stderr or ''}\n{result.stdout or ''}"
    return "already has an active writer" in output.lower()


def _codex_server_args() -> list[str]:
    # Use the same local daemon as the terminal TUI. A standalone exec
    # process cannot acquire a thread already owned by that daemon.
    socket = _roots()[1].parent / "app-server-control" / "app-server-control.sock"
    return ["--remote", "unix://"] if socket.is_socket() else []


def _resume_event(session_id: str, payload: dict[str, Any]) -> None:
    """Normalize provider JSONL into a small, cursor-addressable status stream."""
    kind = str(payload.get("type") or "event")
    text = ""
    assistant = False
    result_id = ""
    if payload.get("parent_tool_use_id") or payload.get("isSidechain") or payload.get("isMeta"):
        return
    if kind == "claude_transcript_text":
        text, assistant = payload["text"], True
    elif kind == "stream_event":
        event = payload.get("event") or {}
        delta = event.get("delta") or {}
        if delta.get("type") == "text_delta":
            text, assistant = str(delta.get("text") or ""), True
    elif kind == "assistant":
        message = payload.get("message") or {}
        content = message.get("content") or []
        text = _display_transcript_text(_text(content), "assistant")
        assistant = True
    elif kind == "result":
        result_id = str(payload.get("session_id") or "")
        text = str(payload.get("result") or "")
        assistant = bool(text)
    elif kind in {"thread.started", "thread.started_event"}:
        result_id = str(payload.get("thread_id") or payload.get("session_id") or "")
    elif kind == "system":
        result_id = str(payload.get("session_id") or "")
    elif kind == "item.delta":
        text = _codex_text_delta(payload)
        assistant = True
    elif kind in {"item.updated", "item.completed", "item.started"}:
        item = payload.get("item") or {}
        if item.get("type") in {"agent_message", "assistant_message", "message"}:
            text = str(item.get("text") or _text(item.get("content")) or "")
            assistant = True
    if result_id:
        _load_resume_aliases()
        with _RESUME_LOCK:
            state = _RESUMES.get(session_id)
            if state and state.get("status") == "running":
                state["session_id"] = result_id
                if state.get("launching") and result_id != session_id:
                    _STARTING_THREADS[result_id] = session_id
                if result_id != session_id:
                    _RESUME_ALIASES[session_id] = result_id
                    _RESUME_ALIAS_TIMESTAMPS[session_id] = time.time()
                    persist_alias = True
                else:
                    persist_alias = False
            else:
                persist_alias = False
        if persist_alias:
            try:
                with _RESUME_ALIASES_LOCK:
                    _save_resume_aliases()
            except OSError as exc:
                print(f"[resume] alias persistence failed: {exc}", file=sys.stderr, flush=True)
    if not text:
        return
    with _RESUME_LOCK:
        state = _RESUMES.get(session_id)
        if not state or state.get("status") != "running":
            return
        if kind == "claude_transcript_text" and state.get("partial_text"):
            text = "\n\n" + text
        if assistant and kind in {"assistant", "result", "item.updated", "item.completed"}:
            previous = str(state.get("partial_text") or "")
            if text.startswith(previous):
                text = text[len(previous):]
            elif previous.endswith(text) or previous == text:
                text = ""
        if not text:
            return
        events = state.setdefault("events", [])
        index = int(state.get("next") or 0)
        events.append({"i": index, "type": "assistant" if assistant else kind, "text": text})
        state["next"] = index + 1
        if assistant:
            state["partial_text"] = str(state.get("partial_text") or "") + text


def _roots() -> tuple[Path, Path]:
    home = Path.home()
    claude_home = Path(os.environ.get("CLAUDE_CONFIG_DIR") or home / ".claude").expanduser()
    codex_home = Path(os.environ.get("CODEX_HOME") or home / ".codex").expanduser()
    return claude_home / "projects", codex_home / "sessions"


def _compact_codex(executable, cwd, session_id):
    from .session_commands import compact_thread

    token = getattr(_RESUME_CONTEXT, "token", None)
    with _RESUME_LOCK:
        if token and ((session_id, token) in _RESUME_CANCELLED or _RESUME_ACTIVE_TOKEN.get(session_id) != token):
            raise ValueError("Cancelled")
        proc = subprocess.Popen([executable, "app-server"], cwd=cwd, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True)
        _RESUME_PROCS[session_id] = proc
    timer = threading.Timer(_resume_timeout(), _kill_group, args=(proc,))
    timer.start()
    try:
        return compact_thread(proc, session_id)
    finally:
        timer.cancel()
        with _RESUME_LOCK:
            if _RESUME_PROCS.get(session_id) is proc:
                del _RESUME_PROCS[session_id]
        if proc.poll() is None:
            _kill_group(proc)
        proc.stdin.close()
        proc.stdout.close()


def _session_commands(backend: str, cwd: str | None) -> list[str]:
    """Expose only command names from the selected provider's skill directories."""
    claude, codex = _roots()
    config = claude.parent if backend == "claude" else codex.parent
    skills = [config / "skills"]
    commands = []
    if backend == "claude":
        commands.append(config / "commands")
        if cwd:
            skills.append(Path(cwd) / ".claude/skills")
            commands.append(Path(cwd) / ".claude/commands")
    else:
        skills.append(Path.home() / ".agents/skills")
        if cwd:
            skills.extend([Path(cwd) / ".agents/skills", Path(cwd) / ".codex/skills"])
    names = set()
    for root in skills + commands:
        try:
            for entry in root.iterdir():
                if root in skills and (entry / "SKILL.md").is_file():
                    names.add(entry.name)
                elif root in commands and entry.suffix == ".md" and entry.is_file():
                    names.add(entry.stem)
        except OSError:
            continue
    return sorted(name for name in names if re.fullmatch(r"[\w][\w.:-]{0,127}", name))


def _text(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        parts = []
        for item in value:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("type") in {"text", "input_text", "output_text"}:
                parts.append(str(item.get("text") or ""))
        return "\n".join(part.strip() for part in parts if part.strip())
    return ""


_TRANSCRIPT_LIMIT = 4 * 1024 * 1024


def _transcript_rows(path: Path, limit: int = _TRANSCRIPT_LIMIT) -> list[dict[str, Any]]:
    """Read and parse a transcript tail once; append-only changes parse only new rows."""
    try:
        stat = path.stat()
        key = f"{path}\0{limit}"
        cached = _TRANSCRIPT_CACHE.get(key)
        inode = getattr(stat, "st_ino", 0)
        if cached and cached[:3] == (inode, stat.st_mtime_ns, stat.st_size):
            return cached[4]
        append_only = False
        if cached and cached[0] == inode and stat.st_size > cached[2]:
            probe = cached[3][-4096:]
            with path.open("rb") as source:
                source.seek(cached[2] - len(probe))
                append_only = source.read(len(probe)) == probe
        if append_only:
            old_data = cached[3]
            with path.open("rb") as source:
                source.seek(cached[2])
                appended = source.read()
            data = old_data + appended
            data = _trim_tail(data, limit)
            prefix_rows = cached[4]
            # If the old tail was trimmed by a large append, reparsing is necessary.
            if len(data) < len(old_data) + len(appended):
                rows = _parse_transcript_bytes(data)
            else:
                new_lines = appended.decode("utf-8", errors="replace").splitlines()
                if old_data and not old_data.endswith(b"\n") and new_lines:
                    # The first line completes the prior final partial row.
                    rows = _parse_transcript_bytes(data)
                else:
                    rows = prefix_rows + _parse_transcript_bytes(appended)
                    if len(rows) > 100_000:
                        rows = _parse_transcript_bytes(data)
        else:
            with path.open("rb") as source:
                source.seek(0, os.SEEK_END)
                size = source.tell()
                start = max(0, size - limit)
                while start:
                    source.seek(start - 1)
                    if source.read(1) == b"\n":
                        break
                    start -= min(64 * 1024, start)
                source.seek(start)
                data = source.read()
            rows = _parse_transcript_bytes(data)
        _TRANSCRIPT_CACHE[key] = (inode, stat.st_mtime_ns, stat.st_size, data, rows)
        return rows
    except OSError:
        return []


def _trim_tail(data: bytes, limit: int) -> bytes:
    if len(data) <= limit:
        return data
    start = len(data) - limit
    while start and data[start - 1:start] != b"\n":
        start -= 1
    return data[start:]


def _parse_transcript_bytes(data: bytes) -> list[dict[str, Any]]:
    rows = []
    for line in data.decode("utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _tail_lines(path: Path, limit: int = 4 * 1024 * 1024) -> list[str]:
    return [json.dumps(row, ensure_ascii=False) for row in _transcript_rows(path, limit)]


def _channel_prompt(row: dict[str, Any]) -> str:
    if row.get("type") != "user":
        return ""
    content = _text((row.get("message") or {}).get("content"))
    match = re.fullmatch(r'<channel\s+[^>]*source="agent_slack_live"[^>]*>(.*)</channel>', content, re.S)
    return match.group(1).strip() if match else ""


def _live_claude_turn(path: Path, session_id: str, body: str) -> dict[str, Any] | None:
    offset = path.stat().st_size
    request = claude_channel.send(session_id, body)
    if not request:
        return None
    # The MCP acknowledgement only confirms delivery to the channel process.
    # Require this request's transcript marker before accepting a response.
    started = time.monotonic()
    deadline = started + _resume_timeout()
    token = getattr(_RESUME_CONTEXT, "token", None)
    seen = False
    with path.open("rb") as transcript:
        transcript.seek(offset)
        while time.monotonic() < deadline:
            with _RESUME_LOCK:
                if token and (session_id, token) in _RESUME_CANCELLED:
                    raise ValueError("Cancelled")
            pos = transcript.tell()
            line = transcript.readline()
            if not line.endswith(b"\n"):
                transcript.seek(pos)
                if not seen and time.monotonic() > started + 60:
                    raise ValueError("Claude has not confirmed delivery. Check the channel prompt in the terminal before retrying.")
                time.sleep(0.25)
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row.get("isSidechain"):
                continue
            if not seen:
                seen = request.encode() in line and row.get("type") in {"user", "attachment"}
                continue
            message = row.get("message") or {}
            if row.get("type") == "user" and _text(message.get("content")) and not row.get("isMeta"):
                raise ValueError("Another terminal turn started. Check the transcript before retrying.")
            if row.get("type") != "assistant" or row.get("isMeta") or row.get("parent_tool_use_id"):
                continue
            # Claude can repeat the stop reason on thinking and text blocks.
            # Only public text should wake the UI or finish the attached turn.
            reply = _display_transcript_text(_text(message.get("content")), "assistant")
            if not reply:
                continue
            _resume_event(session_id, {"type": "claude_transcript_text", "text": reply})
            if message.get("stop_reason") in {"end_turn", "stop_sequence"}:
                return {"session_id": session_id, "reply": reply}
    raise ValueError("Timed out waiting for Claude. The terminal session may still be working.")


def _claude_messages(path: Path, rows: list[dict[str, Any]] | None = None) -> tuple[list[dict[str, str]], str, str]:
    messages: list[dict[str, str]] = []
    cwd = ""
    title = ""
    user_body = ""
    assistant_parts: dict[str, list[str]] = {}

    def finish_turn() -> None:
        nonlocal user_body, assistant_parts
        if user_body:
            messages.append({"author_type": "user", "author_label": "You", "body": user_body})
        elif assistant_parts and not messages and (not path.is_file() or path.stat().st_size <= _TRANSCRIPT_LIMIT):
            # Ignore orphaned replies unless the prompt fell outside the transcript tail.
            assistant_parts.clear()
        for parts in assistant_parts.values():
            body = "\n\n".join(parts)
            if body:
                messages.append({"author_type": "assistant", "author_label": "Claude", "body": body})
        user_body = ""
        assistant_parts = {}

    rows = rows if rows is not None else _transcript_rows(path)
    history = {}
    _awaiting_from_rows(rows, history)
    for row in rows:
        if id(row) in history:
            finish_turn()
            _append_question_history(messages, "Claude", history[id(row)])
        cwd = cwd or str(row.get("cwd") or "")
        channel_body = _channel_prompt(row)
        if row.get("type") not in {"user", "assistant"} or row.get("isSidechain") or (row.get("isMeta") and not channel_body):
            continue
        message = row.get("message") or {}
        body = channel_body or _display_transcript_text(_text(message.get("content")), str(message.get("role") or row.get("type")))
        if not body:
            continue
        role = str(message.get("role") or row.get("type"))
        if role not in {"user", "assistant"}:
            continue
        if role == "user":
            finish_turn()
            user_body = body
            title = title or body.splitlines()[0][:100]
        else:
            message_id = str(message.get("id") or f"__row_{len(assistant_parts)}")
            assistant_parts.setdefault(message_id, []).append(body)
    finish_turn()
    return messages, cwd, title


def _codex_messages(path: Path, rows: list[dict[str, Any]] | None = None) -> tuple[list[dict[str, str]], str, str, str]:
    messages: list[dict[str, str]] = []
    cwd = ""
    session_id = path.stem.removeprefix("rollout-")
    title = ""
    rows = rows if rows is not None else _transcript_rows(path)
    history = {}
    _awaiting_from_rows(rows, history)
    for row in rows:
        if id(row) in history:
            _append_question_history(messages, "Codex", history[id(row)])
            continue
        payload = row.get("payload") or {}
        if row.get("type") == "session_meta":
            cwd = cwd or str(payload.get("cwd") or "")
            session_id = str(payload.get("id") or session_id)
        if row.get("type") != "response_item" or payload.get("type") != "message":
            continue
        role = str(payload.get("role") or "")
        if role not in {"user", "assistant"}:
            continue
        if role == "assistant" and (payload.get("phase") not in {None, "commentary", "final_answer"}
                                    or payload.get("recipient") not in {None, "all"}):
            continue
        body = _display_transcript_text(_text(payload.get("content")), role)
        if not body:
            continue
        if role == "user":
            title = title or body.splitlines()[0][:100]
            messages.append({"author_type": "user", "author_label": "You", "body": body})
        else:
            message = {"author_type": "assistant", "author_label": "Codex", "body": body}
            if payload.get("phase") == "commentary":
                message["phase"] = "commentary"
            messages.append(message)
    return messages, cwd, title, session_id


# Claude Code blocks on these tools until a human answers in the terminal. A tool_use with no tool_result
# yet means the agent is waiting for you (not working), so the app should say so and send a push.
_INTERACTIVE_TOOLS = {"AskUserQuestion": "question", "ExitPlanMode": "plan"}
_AWAITING_MAX_AGE = 24 * 60 * 60


def _question_json(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except ValueError:
        return None


def _question_reply(body: str) -> list[dict] | None:
    if not body.startswith("<send_user_message_question_reply>"):
        return None
    items = _question_json(body.removeprefix("<send_user_message_question_reply>").removesuffix("</send_user_message_question_reply>"))
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


def _question_items(data: dict) -> list[dict]:
    items = []
    questions = data.get("questions")
    for q in questions if isinstance(questions, list) else []:
        if not isinstance(q, dict):
            continue
        text = str(q.get("question") or q.get("title") or q.get("header") or "").strip()
        if not text:
            continue
        choices = q.get("options")
        options = [o.get("label") if isinstance(o, dict) else o for o in choices] if isinstance(choices, list) else []
        items.append({"text": text[:2000], "options": [o[:300] for o in options if isinstance(o, str) and o][:20],
                      "multi": bool(q.get("multiSelect")), "key": str(q.get("id") or text)})
    return items


def _awaiting_from_rows(rows: list[dict[str, Any]], history: dict | None = None) -> dict[str, Any] | None:
    pending = {}
    turn_id = None

    def ask(key, data, at, kind="question"):
        if not isinstance(key, str) or not key or not isinstance(data, dict):
            return
        if kind == "plan":
            text = next((line.strip("# ").strip() for line in str(data.get("plan") or "").splitlines() if line.strip()), "Plan ready for approval")
            items = [{"text": text[:300], "options": [], "multi": False}]
        else:
            items = _question_items(data)
        if items:
            pending[key] = {"id": key, "kind": kind, "at": at, "items": items, "questions": len(items), **items[0]}

    def resolve(key, answers=None):
        question = pending.pop(key, None) if isinstance(key, str) else None
        if not question or history is None or question["kind"] != "question":
            return
        for item in question["items"]:
            answer = answers.get(item["key"], answers.get(item["text"])) if isinstance(answers, dict) else None
            if isinstance(answer, dict):
                answer = answer.get("answers")
            if isinstance(answer, list):
                answer = ", ".join(a for a in answer if isinstance(a, str))
            history.setdefault(id(row), []).append((item, answer if isinstance(answer, str) else ""))

    for row in rows:
        if row.get("isSidechain"):
            continue
        at = str(row.get("timestamp") or "")
        if row.get("type") == "event_msg" and (row.get("payload") or {}).get("type") == "task_started":
            turn_id = row["payload"].get("turn_id")
        if row.get("type") == "response_item":
            payload = row.get("payload") or {}
            kind = payload.get("type")
            key = payload.get("call_id")
            if kind == "function_call" and payload.get("name") in {"request_user_input", "request_user_input_async"}:
                ask(key, _question_json(payload.get("arguments")), at)
                if isinstance(key, str) and key in pending:
                    meta = payload.get("internal_chat_message_metadata_passthrough") or {}
                    pending[key].update(tool=payload["name"], turn_id=meta.get("turn_id") or turn_id)
                    for index, item in enumerate(pending[key]["items"]):
                        item["index"] = index
            elif kind == "function_call_output" and isinstance(key, str) and key in pending:
                output = _question_json(payload.get("output"))
                # Async acceptance is a delivery receipt. The user's answer comes later.
                if not isinstance(output, dict) or output.get("accepted") is not True:
                    resolve(key, output.get("answers") if isinstance(output, dict) else None)
            elif pending and kind == "message" and payload.get("role") == "user":
                body = _text(payload.get("content"))
                replies = _question_reply(body)
                if replies is not None:
                    for reply in replies:
                        ref = _question_json(reply.get("questionItemId"))
                        if not (isinstance(ref, list) and len(ref) == 3 and isinstance(ref[1], str)):
                            continue
                        call = pending.get(ref[1])
                        if not call:
                            continue
                        answered = next((q for q in call["items"] if q["text"] == reply.get("question")), None)
                        if answered:
                            if history is not None:
                                history.setdefault(id(row), []).append((answered, str(reply.get("answer") or "")))
                            call["items"].remove(answered)
                            if call["items"]:
                                call.update(call["items"][0], questions=len(call["items"]))
                            else:
                                pending.pop(ref[1])
                elif body and not is_injected(body):
                    pending.clear()
        elif row.get("type") == "event_msg" and (row.get("payload") or {}).get("type") == "turn_aborted":
            pending.clear()
        elif row.get("type") in {"assistant", "user"} and not row.get("isMeta") and not row.get("queueTranscriptOnly"):
            content = (row.get("message") or {}).get("content")
            if pending and row["type"] == "user" and _text(content):
                pending.clear()
            for block in content if isinstance(content, list) else []:
                if not isinstance(block, dict):
                    continue
                if row["type"] == "assistant" and block.get("type") == "tool_use" and block.get("name") in _INTERACTIVE_TOOLS:
                    ask(block.get("id"), block.get("input") or {}, at, _INTERACTIVE_TOOLS[block["name"]])
                elif row["type"] == "user" and block.get("type") == "tool_result":
                    result = row.get("toolUseResult")
                    resolve(block.get("tool_use_id"), result.get("answers") if isinstance(result, dict) else None)
    return next(reversed(pending.values()), None) if pending else None


def _append_question_history(messages, label, history):
    for item, answer in history:
        body = "\n".join([item["text"], *("- " + opt for opt in item.get("options", []))])
        messages.append({"author_type": "assistant", "author_label": label, "body": body, "phase": "commentary"})
        if answer:
            messages.append({"author_type": "user", "author_label": "You", "body": answer})


# Claude Code logs messages submitted while it is busy as queue-operation rows: "enqueue" adds one,
# "dequeue" hands the oldest to a new turn, "remove" drops one (e.g. absorbed into the running turn).
_QUEUE_SYSTEM_PREFIXES = ("<task-notification", "<system-reminder", "<local-command", "<command-", "[SYSTEM")


def _queue_from_rows(rows: list[dict[str, Any]]) -> list[dict[str, str]]:
    pending: list[dict[str, str]] = []
    dequeued = 0

    def apply_dequeues() -> None:
        nonlocal dequeued
        del pending[:dequeued]
        dequeued = 0

    for row in rows:
        kind = row.get("type")
        if kind == "queue-operation":
            operation = row.get("operation")
            content = str(row.get("content") or "")
            if operation == "dequeue":
                dequeued = min(dequeued + 1, len(pending))
                continue
            apply_dequeues()
            if operation == "enqueue":
                pending.append({"content": content, "at": str(row.get("timestamp") or "")})
            elif operation == "remove":
                index = next((i for i, item in enumerate(pending) if item["content"] == content), None)
                if index is not None:
                    pending.pop(index)
            elif operation in {"popAll", "clear"}:
                pending.clear()
        elif dequeued and not row.get("isSidechain"):
            message = row.get("message") or {}
            if kind == "user" and not row.get("isMeta"):
                body = _text(message.get("content")).strip()
                if body:
                    # Queue events can omit a removal for older system messages.
                    # Use the delivered prompt to identify the entry before falling back to FIFO.
                    index = next((i for i, item in enumerate(pending) if item["content"].strip() == body), None)
                    if index is not None:
                        pending.pop(index)
                        if row.get("queueTranscriptOnly") and body.startswith(_QUEUE_SYSTEM_PREFIXES):
                            # An observed notification can skip old internal entries that
                            # Claude never dequeued. Keep earlier human prompts in order.
                            pending[:index] = [
                                item for item in pending[:index]
                                if item["content"].strip()
                                and not item["content"].lstrip().startswith(_QUEUE_SYSTEM_PREFIXES)
                            ]
                        dequeued -= 1
                    else:
                        apply_dequeues()
            elif kind == "assistant" or (kind == "system" and row.get("subtype") == "turn_duration"):
                apply_dequeues()
    apply_dequeues()
    visible = [item for item in pending if item["content"].strip() and not item["content"].lstrip().startswith(_QUEUE_SYSTEM_PREFIXES)]
    return [{"id": hashlib.sha1(f"{item['at']}|{item['content']}".encode("utf-8")).hexdigest()[:12],
             "content": item["content"].strip()[:500], "at": item["at"]} for item in visible[-10:]]


def _claude_queue(path: Path, rows: list[dict[str, Any]] | None = None) -> list[dict[str, str]]:
    return _queue_from_rows(rows if rows is not None else _transcript_rows(path))


# Only fixed captions can come from shell commands or Codex's JavaScript wrapper.
# Never execute the input or copy its arguments into the activity feed.
_ACTIVITY_LABELS = (
    (r"(?:^|await\s+)tools\.write_stdin\b", "Check running process"),
    (r"(?:^|await\s+)tools\.web__run\b", "Search the web"),
    (r"(?:^|await\s+)tools\.view_image\b", "Inspect image"),
    (r"(?:^|await\s+)tools\.mcp__seens_notify__notify\b", "Send notification"),
    (r"\b(?:apply_patch|write_text)\b", "Edit files"),
    (r"\bpytest\b", "Run Python tests"),
    (r"\bnode\s+--test\b", "Run JavaScript tests"),
    (r"\bnode\s+--check\b", "Check JavaScript syntax"),
    (r"\bplaywright\b", "Test browser UI"),
    (r"\bgit\s+status\b", "Check Git status"),
    (r"\bgit\s+diff\b", "Review changes"),
    (r"\b(?:npm|pnpm|yarn)\s+(?:run\s+)?build\b|build-backend\.sh", "Build app"),
    (r"\bcodesign\b", "Check or sign app"),
    (r"\bcurl\b", "Check HTTP"),
    (r"\b(?:_progress|get_host_session|_transcript_rows)\(", "Inspect session"),
    (r"\bmdb\s+search\b", "Search project memory"),
    (r"\bmdb\s+handoff\s+write\b", "Save project handoff"),
    (r"\b(?:rg|grep|find)\s", "Search files"),
    (r"\b(?:cat|head|tail|sed -n)\s", "Read files"),
    (r"\b(?:ps|pgrep)\s", "Check processes"),
)


def _tool_preview(name: str, value: Any) -> str:
    if name in {"wait", "write_stdin"}:
        return "Check running process"
    if name.lower() not in {"exec", "exec_command", "bash", "shell", "shell_command", "terminal", "powershell"}:
        return name[:120]
    if isinstance(value, dict):
        value = value.get("command") or value.get("cmd")
    source = value[:4096] if isinstance(value, str) else ""
    labels = []
    for pattern, caption in _ACTIVITY_LABELS:
        if re.search(pattern, source):
            labels.append(caption)
            if len(labels) == 2:
                break
    if len(labels) < 2 and "Run Python tests" not in labels:
        if re.search(r"\bpython[23]?\s", source):
            labels.append("Run Python")
        elif re.search(r"\bnode\s", source):
            labels.append("Run JavaScript")
    return " · ".join(labels) or "Run script"


def _progress(path: Path, backend: str, rows: list[dict[str, Any]] | None = None) -> list[dict[str, str]]:
    """Return safe, bounded activity for the current unfinished provider turn."""
    rows = rows if rows is not None else _transcript_rows(path)
    # Find the current user turn boundary; older steps must not leak into it.
    last_user = -1
    for index, row in enumerate(rows):
        if backend == "claude":
            if row.get("type") == "user" and not row.get("isSidechain") and not any(isinstance(b, dict) and b.get("type") == "tool_result" for b in ((row.get("message") or {}).get("content") or [])):
                last_user = index
        elif row.get("type") == "response_item" and (row.get("payload") or {}).get("role") == "user":
            last_user = index
    if last_user < 0:
        return []
    current = rows[last_user + 1:]
    steps: list[dict[str, str]] = []
    tool_by_id: dict[str, int] = {}
    final = False
    for row in current:
        if backend == "claude":
            if row.get("type") == "user":
                for block in ((row.get("message") or {}).get("content") or []):
                    if isinstance(block, dict) and block.get("type") == "tool_result":
                        idx = tool_by_id.get(str(block.get("tool_use_id") or ""))
                        if idx is not None:
                            steps[idx]["state"] = "done"
                continue
            if row.get("type") != "assistant" or row.get("isSidechain") or row.get("isMeta"):
                continue
            message = row.get("message") or {}
            content = message.get("content") or []
            if message.get("stop_reason") in {"end_turn", "stop_sequence"}:
                final = True
            for block in content if isinstance(content, list) else []:
                if not isinstance(block, dict):
                    continue
                kind = block.get("type")
                if kind == "tool_use":
                    value = block.get("input") or {}
                    hint = next((str(value[k]) for k in ("file_path", "path", "pattern") if isinstance(value, dict) and value.get(k)), "")
                    label = (_tool_preview(str(block.get("name") or "Tool"), value) + (": " + hint if hint else ""))[:120]
                    tool_by_id[str(block.get("id") or "")] = len(steps)
                    steps.append({"id": str(block.get("id") or len(steps)), "kind": "tool", "label": label, "state": "running", "at": str(row.get("timestamp") or "")})
                elif kind == "thinking" and block.get("thinking"):
                    steps.append({"id": str(len(steps)), "kind": "thinking", "label": "Thinking", "state": "done", "at": str(row.get("timestamp") or "")})
                elif kind == "text" and str(block.get("text") or "").strip() and not final:
                    label = _display_transcript_text(str(block["text"]), "assistant")
                    if label:
                        steps.append({"id": str(len(steps)), "kind": "commentary", "label": label[:120], "state": "done", "at": str(row.get("timestamp") or "")})
        else:
            payload = row.get("payload") or {}
            if row.get("type") == "event_msg":
                if payload.get("type") == "task_complete": final = True
                if payload.get("type") in {"tool_started", "function_call"}:
                    name = str(payload.get("name") or payload.get("tool_name") or "Tool")
                    label = _tool_preview(name, payload.get("arguments"))
                    steps.append({"id": str(len(steps)), "kind": "tool", "label": label, "state": "running", "at": str(row.get("timestamp") or "")})
            elif row.get("type") == "response_item":
                item = payload
                if item.get("type") in {"function_call", "tool_call", "custom_tool_call"}:
                    name = str(item.get("name") or "Tool")
                    label = _tool_preview(name, item.get("input") or item.get("arguments"))
                    call_id = str(item.get("call_id") or len(steps))
                    tool_by_id[call_id] = len(steps)
                    steps.append({"id": call_id, "kind": "tool", "label": label, "state": "running", "at": str(row.get("timestamp") or "")})
                elif item.get("type") in {"function_call_output", "tool_result", "custom_tool_call_output"}:
                    idx = tool_by_id.get(str(item.get("call_id") or item.get("tool_call_id") or ""))
                    if idx is not None:
                        steps[idx]["state"] = "done"
                elif item.get("type") == "message" and item.get("role") == "assistant" and item.get("phase") == "commentary":
                    body = _display_transcript_text(_text(item.get("content")), "assistant")
                    if body: steps.append({"id": str(len(steps)), "kind": "commentary", "label": body[:120], "state": "done", "at": str(row.get("timestamp") or "")})
    if final:
        return []
    return steps[-40:]


_CODEX_NAMES: tuple[float, dict[str, str]] = (-1.0, {})


def _codex_thread_names() -> dict[str, str]:
    """Names Codex itself wrote for its threads (~/.codex/session_index.jsonl), cached by mtime."""
    global _CODEX_NAMES
    index = _roots()[1].parent / "session_index.jsonl"
    try:
        mtime = index.stat().st_mtime
    except OSError:
        return {}
    if _CODEX_NAMES[0] == mtime:
        return _CODEX_NAMES[1]
    names: dict[str, str] = {}
    try:
        for line in index.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row.get("id") and str(row.get("thread_name") or "").strip():
                names[str(row["id"])] = str(row["thread_name"]).strip()
    except OSError:
        return {}
    _CODEX_NAMES = (mtime, names)
    return names


_FIRST_PROMPTS: dict[str, str] = {}


def _first_prompt(path: Path, backend: str, budget: int = 6 * 1024 * 1024) -> str:
    """First genuine user message of a transcript. Codex files open with hundreds of KB of injected
    developer/AGENTS.md text, so scan forward (bounded) instead of trusting a fixed head window.
    The start of a file never changes, so a hit is cached for the life of the process."""
    key = str(path)
    if key in _FIRST_PROMPTS:
        return _FIRST_PROMPTS[key]
    found, read = "", 0
    try:
        with path.open("rb") as source:
            for raw in source:
                read += len(raw)
                if read > budget:
                    break
                if len(raw) > 2_000_000:
                    continue
                try:
                    row = json.loads(raw)
                except ValueError:
                    continue
                if backend == "claude":
                    message = row.get("message") or {}
                    role = str(message.get("role") or row.get("type") or "")
                    body = _text(message.get("content")) if row.get("type") in {"user", "assistant"} else ""
                else:
                    payload = row.get("payload") or {}
                    role = str(payload.get("role") or "")
                    body = _text(payload.get("content")) if row.get("type") == "response_item" and payload.get("type") == "message" else ""
                if role == "user" and body and (not is_injected(body) or "<command-name>" in body):
                    found = body
                    break
    except OSError:
        return ""
    if found:
        _FIRST_PROMPTS[key] = found
    return found


def _session_title(backend: str, session_id: str, head_rows: list[dict[str, Any]], tail_rows: list[dict[str, Any]],
                   prompts: list[str], project: str) -> tuple[str, str]:
    """Best short name for a session and where it came from."""
    if backend == "claude":
        for key, source in (("custom-title", "custom"), ("ai-title", "ai")):
            field = "customTitle" if key == "custom-title" else "aiTitle"
            found = next((str(r.get(field)).strip() for r in [*reversed(tail_rows), *reversed(head_rows)]
                          if r.get("type") == key and str(r.get(field) or "").strip()), "")
            if found:
                return found[:80], source
    else:
        name = _codex_thread_names().get(session_id)
        if name:
            return name[:80], "thread"
    for prompt in prompts:
        generated = short_title(prompt)
        if generated:
            return generated, "generated"
    return f"{project} session", "fallback"


def _is_interrupt_row(row: dict[str, Any]) -> bool:
    text = _text((row.get("message") or {}).get("content"))
    return text.strip().startswith("[Request interrupted by user")


def _tail_has_text(tail: str, backend: str) -> bool:
    """True when the window holds at least one user/assistant row with readable text (not just tool traffic)."""
    for line in tail.splitlines():
        if '"user"' not in line and '"assistant"' not in line and '"message"' not in line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if backend == "claude":
            if row.get("type") in {"user", "assistant"} and _text((row.get("message") or {}).get("content")).strip():
                return True
        else:
            payload = row.get("payload") or {}
            if row.get("type") == "response_item" and payload.get("type") == "message" and _text(payload.get("content")).strip():
                return True
    return False


def _summary(path: Path, backend: str) -> dict[str, Any] | None:
    try:
        stat = path.stat()
        cache_key = str(path)
        cached = _SUMMARY_CACHE.get(cache_key)
        if cached and cached[:2] == (stat.st_mtime_ns, stat.st_size):
            return dict(cached[2]) if cached[2] is not None else None
        with path.open("rb") as source:
            # Codex's first line (session_meta + base instructions) alone can exceed 128 KB, which used to hide
            # every real prompt: read that line whole, then a window of the rows after it.
            first_line = source.readline(4 * 1024 * 1024)
            head = first_line.decode("utf-8", errors="replace") + source.read(192 * 1024).decode("utf-8", errors="replace")
            size = source.seek(0, os.SEEK_END)
            # Some transcripts end with huge request-log rows and no readable message in the last 128 KB.
            # Widen the window (up to 16 MiB) until a message turns up, otherwise the session looks empty
            # and every lookup says "not found".
            for window in (128 * 1024, 1024 * 1024, 4 * 1024 * 1024, 16 * 1024 * 1024):
                source.seek(max(0, size - window))
                tail = source.read().decode("utf-8", errors="replace")
                if window >= size or _tail_has_text(tail, backend):
                    break
            # An asynchronous question can precede many tool events. Keep it
            # visible until its matching answer, even outside the preview window.
            if size > window and window < _TRANSCRIPT_LIMIT and time.time() - stat.st_mtime < _AWAITING_MAX_AGE:
                source.seek(max(0, size - _TRANSCRIPT_LIMIT))
                prefix = source.read(min(size, _TRANSCRIPT_LIMIT) - window)
                if any(marker in prefix for marker in (b'request_user_input', b'AskUserQuestion', b'ExitPlanMode')):
                    tail = prefix.decode("utf-8", errors="replace") + tail
        session_id = path.stem if backend == "claude" else path.stem.removeprefix("rollout-")
        cwd = ""
        parent_thread_id = ""
        forked_from_id = ""
        title = ""
        title_source = ""
        prompts: list[str] = []
        preview = ""
        running = False
        sdk_prompt = False
        session_meta_seen = False
        head_rows = []
        for line in head.splitlines():
            try:
                head_rows.append(json.loads(line))
            except ValueError:
                continue
        tail_rows = []
        for line in tail.splitlines():
            try:
                tail_rows.append(json.loads(line))
            except ValueError:
                continue
        for row in head_rows:
            if backend == "claude":
                cwd = cwd or str(row.get("cwd") or "")
                message = row.get("message") or {}
                role = str(message.get("role") or row.get("type") or "")
                body = _text(message.get("content")) if row.get("type") in {"user", "assistant"} else ""
            else:
                payload = row.get("payload") or {}
                if row.get("type") == "session_meta":
                    cwd = cwd or str(payload.get("cwd") or "")
                    # A rollout can embed metadata from another thread later in
                    # its head window. Its first session_meta is authoritative.
                    if not session_meta_seen:
                        session_id = str(payload.get("id") or session_id)
                        source = payload.get("source") or {}
                        source = source if isinstance(source, dict) else {}
                        subagent = source.get("subagent") or {}
                        subagent = subagent if isinstance(subagent, dict) else {}
                        thread_spawn = subagent.get("thread_spawn") or {}
                        thread_spawn = thread_spawn if isinstance(thread_spawn, dict) else {}
                        parent_thread_id = str(payload.get("parent_thread_id") or thread_spawn.get("parent_thread_id") or "")
                        forked_from_id = str(payload.get("forked_from_id") or "")
                        session_meta_seen = True
                role = str(payload.get("role") or "")
                body = _text(payload.get("content")) if row.get("type") == "response_item" and payload.get("type") == "message" else ""
            if role == "user" and body and not is_injected(body) or role == "user" and "<command-name>" in body:
                prompts.append(body)
        if backend == "codex":
            for row in reversed(tail_rows):
                payload = row.get("payload") or {}
                if row.get("type") == "event_msg" and payload.get("type") in {"task_started", "task_complete", "turn_aborted"}:
                    running = payload.get("type") == "task_started"
                    break
        else:
            latest_turn_message = next((row for row in reversed(tail_rows)
                                        if (row.get("type") in {"user", "assistant"} and not row.get("isSidechain"))
                                        or (row.get("type") == "system" and row.get("subtype") == "turn_duration")), None)
            if latest_turn_message and latest_turn_message.get("type") == "system":
                running = False  # Claude writes turn_duration when a turn is over, whatever the last message looked like
            elif latest_turn_message and latest_turn_message.get("type") == "user" and _is_interrupt_row(latest_turn_message):
                running = False  # the user stopped the turn; nothing is working any more
            elif latest_turn_message:
                if latest_turn_message.get("type") == "user":
                    sdk_prompt = (latest_turn_message.get("entrypoint") == "sdk-cli"
                                  and latest_turn_message.get("promptSource") == "sdk"
                                  and not latest_turn_message.get("queueTranscriptOnly"))
                    running = time.time() - stat.st_mtime < 15 * 60
                else:
                    # Real transcripts record "tool_use" while a tool call is in flight and "end_turn" when the
                    # turn is over; only an empty reason or tool_use means the agent is still working.
                    running = (latest_turn_message.get("message") or {}).get("stop_reason") in {None, "tool_use"}
        for row in reversed(tail_rows):
            if backend == "claude":
                message = row.get("message") or {}
                role = str(message.get("role") or row.get("type") or "")
                body = _text(message.get("content")) if row.get("type") in {"user", "assistant"} else ""
            else:
                payload = row.get("payload") or {}
                role = str(payload.get("role") or "")
                body = _text(payload.get("content")) if row.get("type") == "response_item" and payload.get("type") == "message" else ""
            if role in {"user", "assistant"} and body:
                preview = body[:160]
                break
        if not preview:
            return None
        updated = datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat()
    except (OSError, ValueError):
        return None
    project = Path(cwd).name if cwd else "Unknown folder"
    title, title_source = _session_title(backend, session_id, head_rows, tail_rows, prompts, project)
    if title_source == "fallback":
        generated = short_title(_first_prompt(path, backend))
        if generated:
            title, title_source = generated, "generated"
    if "/.claude-mem/observer-sessions" in cwd:
        _SUMMARY_CACHE[cache_key] = (stat.st_mtime_ns, stat.st_size, None)
        return None
    result = {
        "session_id": session_id,
        "parent_thread_id": parent_thread_id,
        "forked_from_id": forked_from_id,
        "agent_type": backend,
        "project_name": project,
        "project_root": cwd,
        "title": title,
        "title_source": title_source,
        "last_message_preview": preview,
        "updated_at": updated,
        "available": Path(cwd).is_dir(),
        "running_hint": bool(running),
        "sdk_prompt": sdk_prompt,
        "updated_epoch": stat.st_mtime,
        "queued_count": len(_queue_from_rows(tail_rows)) if backend == "claude" else 0,
        "awaiting": _awaiting_from_rows(tail_rows),
    }
    _SUMMARY_CACHE[cache_key] = (stat.st_mtime_ns, stat.st_size, result)
    return dict(result)


LIVENESS_IDLE_SECONDS = 60
_PROCESS_CACHE: dict[str, Any] = {"at": 0.0, "procs": []}


def _live_agent_processes() -> list[dict[str, str]]:
    """Running claude/codex processes with their working directory and arguments (cached for a few seconds)."""
    now = time.monotonic()
    if now - float(_PROCESS_CACHE["at"]) < 3:
        return list(_PROCESS_CACHE["procs"])
    procs: list[dict[str, str]] = []
    try:
        listing = subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True, text=True, timeout=5).stdout
        pids = []
        for line in listing.splitlines():
            pid, _, command = line.strip().partition(" ")
            executable = Path(command.split(" ", 1)[0]).name if command else ""
            if re.search(r"daemon|bg-pty-host|--bg-spare|app-server|mcp", command):
                continue  # Claude/Codex infrastructure, not a session
            if pid.isdigit() and executable in {"claude", "codex", "node"} and re.search(r"(^|/)(claude|codex)(\s|$)", command.split(" -", 1)[0] if executable == "node" else command):
                pids.append(pid)
                procs.append({"pid": pid, "command": command, "cwd": ""})
        if pids:
            out = subprocess.run(["lsof", "-a", "-d", "cwd", "-p", ",".join(pids), "-Fpn"], capture_output=True, text=True, timeout=5).stdout
            current = ""
            by_pid = {item["pid"]: item for item in procs}
            for line in out.splitlines():
                if line.startswith("p"):
                    current = line[1:]
                elif line.startswith("n") and current in by_pid:
                    by_pid[current]["cwd"] = line[1:]
    except (OSError, subprocess.SubprocessError):
        return [{"pid": "?", "command": "unknown", "cwd": ""}]  # cannot tell: assume alive, fall back to the timer
    _PROCESS_CACHE.update(at=now, procs=procs)
    return list(procs)


def _agent_process_alive(summary: dict[str, Any]) -> bool:
    """True when some claude/codex process could be working on this session (matched by id or project folder)."""
    sid = str(summary.get("session_id") or "")
    root = str(summary.get("project_root") or "")
    for proc in _live_agent_processes():
        if proc["command"] == "unknown" or (sid and sid in proc["command"]):
            return True
        # An idle interactive terminal in the same directory cannot be the
        # headless process that submitted this SDK prompt.
        if summary.get("sdk_prompt"):
            continue
        if root and proc["cwd"] and proc["cwd"] == root:
            return True
    return False


def _is_stopped(summary: dict[str, Any]) -> bool:
    stopped_at = _STOPPED_AT.get(str(summary.get("session_id") or ""))
    return stopped_at is not None and float(summary.get("updated_epoch") or 0) <= stopped_at + 1


_CODEX_STATUS_LOCK = threading.Lock()
_codex_snapshot = {}
_codex_checked = 0.0


def _refresh_codex_snapshot():
    global _codex_checked, _codex_snapshot
    from . import live_codex
    try:
        _codex_snapshot = live_codex.loaded_statuses()
    except (OSError, ValueError, KeyError, TypeError, live_codex.ConnectionClosed):
        _codex_snapshot = {}
    finally:
        _codex_checked = time.monotonic()
        _CODEX_STATUS_LOCK.release()


def _apply_codex_status(result, status):
    if status and status.get("type") == "active":
        result["status"] = "Running"
        result["waiting_on_approval"] = "waitingOnApproval" in status.get("activeFlags", [])


def _public_summary(summary: dict[str, Any]) -> dict[str, Any]:
    """Project cached metadata into a fresh public summary with live status."""
    result = {key: value for key, value in summary.items() if key not in {"running_hint", "updated_epoch", "status", "resuming", "sdk_prompt"}}
    resuming = _is_resuming(str(summary["session_id"]))
    fresh = time.time() - float(summary.get("updated_epoch") or 0) < 15 * 60
    stopped = _is_stopped(summary)
    idle = time.time() - float(summary.get("updated_epoch") or 0)
    if summary.get("running_hint") and not resuming and not stopped and fresh \
            and (summary.get("sdk_prompt") or idle > LIVENESS_IDLE_SECONDS) \
            and not _agent_process_alive(summary):
        stopped = True  # the transcript says "mid-turn" but no agent process exists for it any more
    result["status"] = "Running" if (summary.get("running_hint") and fresh and not stopped) or resuming else "History"
    if result["status"] != "Running":
        result["queued_count"] = 0  # a stale queue belongs to a session that is no longer working
    if time.time() - float(summary.get("updated_epoch") or 0) > _AWAITING_MAX_AGE:
        result["awaiting"] = None
    if result.get("agent_type") == "codex" and time.monotonic() - _codex_checked < 15:
        _apply_codex_status(result, _codex_snapshot.get(summary["session_id"]))
    result["resuming"] = resuming
    return result


def _session_files() -> list[tuple[Path, str]]:
    claude_root, codex_root = _roots()
    files = [(path, "claude") for path in claude_root.glob("*/*.jsonl")
             if "claude-mem-observer-sessions" not in path.parent.name]
    files.extend((path, "codex") for path in codex_root.glob("*/*/*/*.jsonl"))
    return files


def _child_files() -> list[tuple[Path, str, str]]:
    """Return (path, backend, parent id) for provider-native subagent transcripts."""
    claude_root, codex_root = _roots()
    cache_key = f"{claude_root}\0{codex_root}"
    now = time.monotonic()
    with _CHILD_FILES_LOCK:
        cached = _CHILD_FILES_CACHE.get(cache_key)
        if cached and now - cached[0] < _CHILD_FILES_TTL:
            return list(cached[1])
    children: list[tuple[Path, str, str]] = []
    for path in claude_root.glob("*/**/subagents/*.jsonl"):
        parent_id = path.parent.parent.name
        children.append((path, "claude", parent_id))
    for path in (p for p, backend in _session_files() if backend == "codex"):
        try:
            # session_meta is the first line and can exceed 128 KB (it embeds the base instructions),
            # so read that one line whole instead of truncating the file and failing the parse.
            with path.open("rb") as source:
                meta = json.loads(source.readline(4 * 1024 * 1024).decode("utf-8", "replace") or "{}")
        except (OSError, ValueError):
            continue
        payload = meta.get("payload") or {} if meta.get("type") == "session_meta" else {}
        source = payload.get("source") or {}
        source = source if isinstance(source, dict) else {}
        subagent = source.get("subagent") or {}
        subagent = subagent if isinstance(subagent, dict) else {}
        thread_spawn = subagent.get("thread_spawn") or {}
        thread_spawn = thread_spawn if isinstance(thread_spawn, dict) else {}
        parent_id = str(payload.get("parent_thread_id") or thread_spawn.get("parent_thread_id") or "")
        if payload.get("thread_source") == "subagent" or subagent:
            children.append((path, "codex", parent_id))
    with _CHILD_FILES_LOCK:
        _CHILD_FILES_CACHE[cache_key] = (now, children)
    return children


def _bare_child_summary(path: Path, backend: str) -> dict[str, Any] | None:
    """Sub-agent transcripts often have no previewable text; they still need a status entry."""
    try:
        stat = path.stat()
        with path.open("rb") as source:
            first = json.loads(source.readline(4 * 1024 * 1024).decode("utf-8", "replace") or "{}")
    except (OSError, ValueError):
        return None
    session_id = path.stem.removeprefix("rollout-")
    return {"session_id": session_id, "updated_at": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(),
            "updated_epoch": stat.st_mtime}


def _child_summary_uncached(path: Path, backend: str, parent_id: str) -> dict[str, Any] | None:
    summary = _summary(path, backend) or _bare_child_summary(path, backend)
    if not summary:
        return None
    if backend == "codex":
        # The rollout filename is the canonical thread id. Some Codex subagent
        # session_meta rows carry the parent id in the id field, which otherwise
        # makes the parent look like a read-only child and blocks resuming it.
        summary = {**summary, "session_id": path.stem.removeprefix("rollout-")}
    if backend == "claude":
        agent_id = path.stem.removeprefix("agent-")
        nickname, role = agent_id[:40], "subagent"
        rows = []
        try:
            rows = _transcript_rows(path)
            first = rows[0] if rows else {}
            agent_id = str(first.get("agentId") or agent_id)
            nickname = agent_id[:40]
        except (OSError, ValueError):
            pass
        assistant = next((row for row in reversed(rows) if row.get("type") == "assistant" and not row.get("isSidechain") and not row.get("isMeta")), {})
        reason = (assistant.get("message") or {}).get("stop_reason")
        if reason in {"end_turn", "stop_sequence"}: status = "done"
        elif reason in {"error", "failed"}: status = "failed"
        elif reason in {"aborted", "cancelled"}: status = "aborted"
        elif time.time() - float(summary.get("updated_epoch") or 0) > 15 * 60: status = "stalled"
        else: status = "running"
        progress = _progress(path, backend)
    else:
        rows = []
        rows = _transcript_rows(path)
        meta = next((r.get("payload") or {} for r in rows if r.get("type") == "session_meta"), {})
        nickname = str(meta.get("agent_nickname") or summary["session_id"][:12])[:40]
        role = str(meta.get("agent_role") or "subagent")[:60]
        last_user = max((i for i, row in enumerate(rows) if row.get("type") == "response_item" and (row.get("payload") or {}).get("role") == "user"), default=-1)
        turn_rows = rows[last_user + 1:]
        last_state = next(((r.get("payload") or {}).get("type") for r in reversed(turn_rows)
                           if r.get("type") == "event_msg" and (r.get("payload") or {}).get("type") in {"task_started", "task_complete", "task_failed", "turn_aborted"}), "")
        if last_state == "turn_aborted": status = "aborted"
        elif last_state == "task_failed": status = "failed"
        elif last_state == "task_complete" or any((r.get("payload") or {}).get("phase") == "final_answer" for r in turn_rows if r.get("type") == "response_item"): status = "done"
        else: status = "running"
        progress = _progress(path, backend)
    updated_epoch = float(summary.get("updated_epoch") or 0)
    if status == "running" and time.time() - updated_epoch > 15 * 60: status = "stalled"
    messages = _claude_messages(path)[0] if backend == "claude" else _codex_messages(path)[0]
    started_at = summary["updated_at"]
    try:
        with path.open("rb") as source:
            first_line = source.readline().decode("utf-8", "replace")
        first = json.loads(first_line) if first_line.strip() else {}
        started_at = str(first.get("timestamp") or first.get("created_at") or started_at)
    except (OSError, ValueError):
        pass
    # Codex injects AGENTS.md / environment context as leading user messages; the real task follows them.
    injected = ("# AGENTS.md instructions", "<environment_context", "<user_instructions", "<INSTRUCTIONS", "<permissions instructions")
    user_lines = [m["body"].strip().splitlines()[0] for m in messages if m["author_type"] == "user" and m["body"].strip()]
    task = next((line[:140] for line in user_lines if not line.startswith(injected)), (user_lines[0][:140] if user_lines else ""))
    result = next((m["body"][:200] for m in reversed(messages) if m["author_type"] == "assistant"), "") if status == "done" else ""
    return {"id": summary["session_id"], "backend": backend, "nickname": nickname, "role": role, "task": task,
            "status": status, "started_at": started_at, "updated_at": summary["updated_at"],
            "current_step": next((p["label"] for p in reversed(progress) if p.get("state") == "running"), ""),
            "result_preview": result, "parent_id": parent_id, "path": str(path)}


def _child_summary(path: Path, backend: str, parent_id: str) -> dict[str, Any] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    key = str(path)
    cached = _CHILD_CACHE.get(key)
    if cached and cached[:2] == (stat.st_mtime_ns, stat.st_size):
        child = dict(cached[2]) if cached[2] else None
    else:
        child = _child_summary_uncached(path, backend, parent_id)
        _CHILD_CACHE[key] = (stat.st_mtime_ns, stat.st_size, dict(child) if child else None)
    if child and child["status"] == "running" and time.time() - stat.st_mtime > 15 * 60:
        child["status"] = "stalled"
    return child


def _child_index() -> tuple[dict[str, list[dict[str, Any]]], dict[str, list[dict[str, Any]]]]:
    parents: dict[str, list[dict[str, Any]]] = {}
    by_id: dict[str, list[dict[str, Any]]] = {}
    for path, backend, parent_id in _child_files():
        child = _child_summary(path, backend, parent_id)
        if not child: continue
        by_id.setdefault(child["id"], []).append(child)
        if parent_id: parents.setdefault(parent_id, []).append(child)
    for children in parents.values(): children.sort(key=lambda c: c["updated_at"], reverse=True)
    return parents, by_id


def _is_resuming(session_id: str) -> bool:
    """True while a native resume job for this session is running (lets a reloaded page re-attach to it)."""
    with _RESUME_LOCK:
        return (_RESUMES.get(_STARTING_THREADS.get(session_id, session_id)) or {}).get("status") == "running"


def _filename_session_id(path: Path, backend: str) -> str:
    return path.stem if backend == "claude" else path.stem.removeprefix("rollout-")


def _preferred_session_path(candidates: list[tuple[Path, str, dict[str, Any] | None]], session_id: str
                            ) -> tuple[Path, str, dict[str, Any] | None]:
    """Choose one transcript consistently: exact filename ID, then newest file."""
    def modified_ns(path: Path) -> int:
        try:
            return path.stat().st_mtime_ns
        except OSError:
            return 0

    return max(candidates, key=lambda item: (
        _filename_session_id(item[0], item[1]) == session_id,
        modified_ns(item[0]),
        str(item[0]),
    ))


def list_host_sessions() -> list[dict[str, Any]]:
    if time.monotonic() - _codex_checked > 4 and _codex_server_args() and _CODEX_STATUS_LOCK.acquire(False):
        threading.Thread(target=_refresh_codex_snapshot, daemon=True, name="codex-status").start()
    child_files = _child_files()
    child_paths = {str(path) for path, _, _ in child_files}
    indexed: dict[str, list[dict[str, Any]]] = {}
    for path, backend, parent_id in child_files:
        if not parent_id: continue
        child = _child_summary(path, backend, parent_id)
        if child: indexed.setdefault(parent_id, []).append(child)
    candidates: dict[str, list[tuple[Path, str, dict[str, Any]]]] = {}
    found_ids = set()
    for path, backend in _session_files():
        summary = _summary(path, backend)
        if not summary: continue
        sid = str(summary["session_id"])
        found_ids.add(sid)
        # Codex's child transcript may also be in the normal session glob.
        if str(path) in child_paths: continue
        candidates.setdefault(sid, []).append((path, backend, summary))
    sessions = []
    for sid, choices in candidates.items():
        path, backend, summary = _preferred_session_path(choices, sid)
        if summary is None:
            continue
        public = _public_summary(summary)
        public["resuming"] = _is_resuming(sid)
        children = indexed.get(sid, [])
        public["subagents_total"] = len(children)
        public["subagents_running"] = sum(c["status"] == "running" for c in children)
        if public["status"] != "Running" and children and any(c["status"] == "running" for c in children) and not _turn_has_terminal_marker(path, backend) and not _is_stopped(summary):
            public["status"] = "Running"
        sessions.append(public)
    for parent_id, children in indexed.items():
        if parent_id in found_ids: continue
        for child in children:
            child_summary = _summary(Path(child["path"]), child["backend"])
            if child_summary:
                orphan = _public_summary(child_summary)
                orphan.update(is_subagent=True, parent_missing=True, subagents_total=0, subagents_running=0)
                sessions.append(orphan)
    sessions.sort(key=lambda item: item["updated_at"], reverse=True)
    return sessions


def get_host_session(session_id: str) -> dict[str, Any] | None:
    # Own transcript first; the fork alias only applies when the id no longer resolves by itself.
    if _find_session_path_direct(session_id) is None:
        session_id = _resolve_resume_alias(session_id)
    children, _ = _child_index()
    matches = []
    child_paths = {str(path) for path, _, _ in _child_files()}
    for path, backend in _session_files():
        summary = _summary(path, backend)
        if summary and summary["session_id"] == session_id and str(path) not in child_paths:
            matches.append((path, backend, summary))
    if matches:
        path, backend, summary = _preferred_session_path(matches, session_id)
        rows = _transcript_rows(path)
        messages = _claude_messages(path, rows)[0] if backend == "claude" else _codex_messages(path, rows)[0]
        messages = messages[-200:]
        for message in messages:
            message["body"] = message["body"][-50_000:]
        progress = _progress(path, backend, rows)
        from .session_commands import context_usage
        public_children = [{key: value for key, value in child.items() if key not in {"path", "parent_id"}}
                           for child in children.get(session_id, [])[:50]]
        public = _public_summary(summary)
        if backend == "codex" and _codex_server_args() and public["status"] != "Running":
            from . import live_codex
            _apply_codex_status(public, live_codex.thread_status(session_id))
        size_info = resume_size_info(path)
        hints = []
        if size_info["large"]:
            hints.append(f"Large session ({size_info['size_mb']:.0f} MB): resuming can take a few minutes.")
        incomplete = public["status"] != "Running" and _last_turn_incomplete(path, backend, rows)
        if summary.get("sdk_prompt") and public["status"] != "Running":
            incomplete = True
            hints.insert(0, "Claude exited without answering the last message. Ask it to answer the previous question or review the transcript before retrying.")
        elif incomplete:
            hints.append("This session ended mid-task; the agent may continue that work before answering.")
        queued = _claude_queue(path, rows) if backend == "claude" and public["status"] == "Running" else []
        return {**public, **size_info, "resuming": _is_resuming(session_id), "resume_hint": " ".join(hints), "last_turn_incomplete": incomplete,
                "commands": _session_commands(backend, summary.get("project_root")),
                "context_usage": context_usage(rows, backend), "permission_modes": sorted(_PERMISSION_MODES[backend]),
                "messages": messages, "progress": progress, "queued": queued,
                "subagents": public_children}
    return None


def get_host_subagent(parent_id: str, sub_id: str) -> dict[str, Any] | None:
    children, _ = _child_index()
    child = next((item for item in children.get(parent_id, []) if item["id"] == sub_id), None)
    if not child: return None
    path, backend = Path(child["path"]), child["backend"]
    messages = _claude_messages(path)[0] if backend == "claude" else _codex_messages(path)[0]
    messages = [m for m in messages if m["author_type"] == "assistant"][-200:]
    for message in messages: message["body"] = message["body"][-50_000:]
    return {**{k: v for k, v in child.items() if k not in {"path", "parent_id"}}, "messages": messages,
            "progress": _progress(path, backend)}


def is_subagent_session(session_id: str) -> bool:
    _, by_id = _child_index()
    return bool(by_id.get(session_id))


_RESUME_PROCS: dict[str, "subprocess.Popen[bytes]"] = {}
_RESUME_ACTIVE_TOKEN: dict[str, str] = {}
_RESUME_CANCELLED: set[tuple[str, str]] = set()
_RESUME_CONTEXT = threading.local()
LARGE_SESSION_MB = 25
RESUME_ALIAS_MAX_AGE = 30 * 24 * 60 * 60


def _resume_alias_path() -> Path:
    return Path.home() / ".agent-slack" / "host_session_aliases.json"


def _load_resume_aliases() -> None:
    global _RESUME_ALIASES_LOADED
    with _RESUME_ALIASES_LOCK:
        if _RESUME_ALIASES_LOADED:
            return
        _RESUME_ALIASES_LOADED = True
        try:
            value = json.loads(_resume_alias_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        now = time.time()
        if not isinstance(value, dict):
            return
        has_expired = False
        for source, record in value.items():
            if not isinstance(source, str) or not isinstance(record, dict):
                has_expired = True
                continue
            target = record.get("session_id")
            try:
                updated = float(record.get("updated_at", 0))
            except (TypeError, ValueError):
                has_expired = True
                continue
            if isinstance(target, str) and target and 0 <= now - updated <= RESUME_ALIAS_MAX_AGE:
                _RESUME_ALIASES[source] = target
                _RESUME_ALIAS_TIMESTAMPS[source] = updated
            else:
                has_expired = True
        if has_expired:
            try:
                _save_resume_aliases()
            except OSError as exc:
                print(f"[resume] alias pruning failed: {exc}", file=sys.stderr, flush=True)


def _save_resume_aliases() -> None:
    now = time.time()
    aliases = {source: target for source, target in _RESUME_ALIASES.items()
               if source and target and 0 <= now - _RESUME_ALIAS_TIMESTAMPS.get(source, 0) <= RESUME_ALIAS_MAX_AGE}
    for source in set(_RESUME_ALIASES) - set(aliases):
        _RESUME_ALIASES.pop(source, None)
        _RESUME_ALIAS_TIMESTAMPS.pop(source, None)
    path = _resume_alias_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {source: {"session_id": target, "updated_at": _RESUME_ALIAS_TIMESTAMPS[source]}
               for source, target in aliases.items()}
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(payload), encoding="utf-8")
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)


def _remember_resume_alias(source: str, target: str) -> None:
    if not source or not target or source == target:
        return
    _load_resume_aliases()
    with _RESUME_ALIASES_LOCK:
        _RESUME_ALIASES[source] = target
        _RESUME_ALIAS_TIMESTAMPS[source] = time.time()
        try:
            _save_resume_aliases()
        except OSError as exc:
            print(f"[resume] alias persistence failed: {exc}", file=sys.stderr, flush=True)


def _resolve_resume_alias(session_id: str) -> str:
    _load_resume_aliases()
    seen = set()
    current = session_id
    while current not in seen:
        seen.add(current)
        target = _RESUME_ALIASES.get(current)
        if not target:
            break
        current = target
    return current


def _resume_timeout() -> float:
    try:
        return max(60.0, float(os.environ.get("AGENT_SLACK_RESUME_TIMEOUT", "1800")))
    except ValueError:
        return 1800.0


def _kill_group(proc: "subprocess.Popen[bytes]") -> None:
    """Stop the CLI and everything it spawned (tools, hooks, MCP servers)."""
    import signal
    pgid = proc.pid  # start_new_session makes the CLI the process-group leader.
    try:
        os.killpg(pgid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        proc.wait()
        return
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline:
        try:
            os.killpg(pgid, 0)
        except (ProcessLookupError, PermissionError, OSError):
            break
        time.sleep(0.05)
    else:
        try:
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass
        proc.wait()


RESUME_RESULT_GRACE = 3.0  # seconds to let the CLI flush its transcript after it reports the final answer


_LIVE_INPUTS = {}
_STEERING = set()


def _run_live_claude(command, cwd, env, sid, token):
    from . import live_claude

    def register(proc, send):
        with _RESUME_LOCK:
            cancelled = _RESUME_ACTIVE_TOKEN.get(sid) != token or (sid, token) in _RESUME_CANCELLED
            if not cancelled:
                _RESUME_PROCS[sid] = proc
                if send is None:
                    _LIVE_INPUTS.pop(sid, None)
                else:
                    _LIVE_INPUTS[sid] = (token, send)
        if cancelled and proc.poll() is None:
            _kill_group(proc)

    try:
        return live_claude.run(command, cwd, env, sid, register)
    finally:
        with _RESUME_LOCK:
            if _RESUME_ACTIVE_TOKEN.get(sid) == token:
                _LIVE_INPUTS.pop(sid, None)
                proc = _RESUME_PROCS.pop(sid, None)
                if proc:
                    _RESUME_OUTPUT.discard((sid, proc.pid))


def steer_host_session(session_id, body, request_id, *, promote=False):
    """Claim one follow-up without holding the session lock across provider I/O."""
    from .live_codex import steer, Unavailable
    if not request_id or not body.strip():
        raise ValueError("A message and request ID are required")
    with _RESUME_LOCK:
        sid = _STARTING_THREADS.get(session_id, session_id)
        key = (sid, request_id)
        current = _RESUMES.get(sid, {})
        if key in _RESUME_RECEIPTS:
            return dict(_RESUME_RECEIPTS[key])
        if current.get("request_id") == request_id:
            return {"status": current["status"], "session_id": sid, "request_id": request_id}
        if key in _STEERING:
            raise ValueError("Delivery already in progress")
        waiting = _RESUME_QUEUES.get(sid, [])
        queued = next((q for q in waiting if q["request_id"] == request_id), None)
        if queued:
            if not promote:
                return {"status": "queued", "session_id": sid, "request_id": request_id}
            if queued.get("model") or queued.get("permission_mode"):
                raise ValueError("Changing the model or permissions requires a separate turn")
            body = queued["body"]
            position = waiting.index(queued)
            waiting.pop(position)
        elif promote:
            raise ValueError("This message is no longer queued")
        _STEERING.add(key)
        token, send = _LIVE_INPUTS.get(sid, (None, None))
        backend = current.get("backend") if current.get("status") == "running" else None
        target = current.get("session_id", session_id) if current.get("status") == "running" else session_id
        if token != _RESUME_ACTIVE_TOKEN.get(sid) or current.get("status") != "running":
            send = None
    receipt = {"status": "failed", "session_id": target, "request_id": request_id,
               "error": "Delivery uncertain. Check the transcript before retrying."}
    try:
        if send:
            try:
                send(body)
            except ValueError as exc:
                raise Unavailable(str(exc)) from exc
        else:
            if not backend:
                found = _find_session_path(target)
                if not found:
                    raise Unavailable("No active session found")
                backend = found[1]
            if backend == "codex":
                steer(target, body, request_id)
            elif not claude_channel.send(target, body):
                raise Unavailable("Claude has no live input channel")
        receipt.update(status="completed", finished_at=time.time())
        receipt.pop("error")
        return receipt
    except Unavailable:
        with _RESUME_LOCK:
            if queued and _RESUME_QUEUES.get(sid) is waiting and current.get("token") == _RESUME_ACTIVE_TOKEN.get(sid) and current.get("status") == "running":
                waiting.insert(position, queued)
                receipt = None
                return {"status": "queued", "session_id": sid, "request_id": request_id}
            receipt = None
        raise
    except (OSError, ValueError) as exc:
        raise ValueError(receipt["error"]) from exc
    finally:
        with _RESUME_LOCK:
            _STEERING.discard(key)
            if receipt:
                _remember_turn(sid, receipt)
                if sid != target:
                    _remember_turn(target, receipt)


def _run_resume_cli(command: list[str], cwd: str, env: dict[str, str] | None, session_id: str) -> "subprocess.CompletedProcess[str]":
    """Run the CLI so it can be cancelled and never waits for input (the CLIs pause 3 s on an open stdin)."""
    timeout = _resume_timeout()
    # Only Claude's stream-json mode reports a final `result` event while the process may stay alive afterwards.
    finish_on_result = Path(command[0]).name == "claude" and "stream-json" in command
    token = getattr(_RESUME_CONTEXT, "token", None)
    with _RESUME_LOCK:
        if token and ((session_id, token) in _RESUME_CANCELLED or _RESUME_ACTIVE_TOKEN.get(session_id) != token):
            raise ValueError("Cancelled")
    if token and finish_on_result and "--print" in command and "--output-format" in command:
        return _run_live_claude(command, cwd, env, session_id, token)
    try:
        proc = subprocess.Popen(command, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    except OSError as exc:
        raise ValueError(f"Could not start {Path(command[0]).name}: {exc}") from exc
    with _RESUME_LOCK:
        _RESUME_PROCS[session_id] = proc
        cancelled_before_registration = bool(token and
            ((session_id, token) in _RESUME_CANCELLED or _RESUME_ACTIVE_TOKEN.get(session_id) != token))
    if cancelled_before_registration:
        _kill_group(proc)
    output: dict[str, list[bytes]] = {"stdout": [], "stderr": []}
    result_seen = threading.Event()
    result_at = [0.0]
    def drain(name: str, stream) -> None:
        pending = b""
        try:
            while chunk := (stream.read1(4096) if hasattr(stream, "read1") else stream.read(4096)):
                output[name].append(chunk)
                with _RESUME_LOCK:
                    _RESUME_OUTPUT.add((session_id, proc.pid))
                if name == "stdout":
                    pending += chunk
                    complete = pending.split(b"\n")
                    pending = complete.pop()
                    for raw in complete:
                        try:
                            payload = json.loads(raw)
                        except (ValueError, UnicodeDecodeError):
                            continue
                        if isinstance(payload, dict):
                            _resume_event(session_id, payload)
                            if finish_on_result and payload.get("type") == "result" and not result_seen.is_set():
                                result_at[0] = time.monotonic()
                                result_seen.set()
        finally:
            if name == "stdout" and pending.strip():
                try:
                    payload = json.loads(pending)
                    if isinstance(payload, dict):
                        _resume_event(session_id, payload)
                except (ValueError, UnicodeDecodeError):
                    pass
            stream.close()
    readers = [threading.Thread(target=drain, args=(name, stream), daemon=True)
               for name, stream in (("stdout", proc.stdout), ("stderr", proc.stderr)) if stream]
    for reader in readers:
        reader.start()
    finished_early = False
    try:
        deadline = time.monotonic() + timeout
        while True:
            try:
                proc.wait(timeout=0.5)
                break
            except subprocess.TimeoutExpired:
                pass
            if result_seen.is_set() and time.monotonic() - result_at[0] >= RESUME_RESULT_GRACE:
                # `claude --print` reports its final answer, then keeps running until every background task
                # (monitors, `run_in_background` shells) has ended, which can take minutes or never. The answer is
                # already in the transcript, so stop the leftover work instead of making the user wait for it.
                finished_early = True
                _kill_group(proc)
                break
            if time.monotonic() > deadline:
                _kill_group(proc)
                raise ValueError(f"Timed out after {int(timeout)} s. The session is large or the agent is still working; "
                                 "raise AGENT_SLACK_RESUME_TIMEOUT or try a smaller session.") from None
    finally:
        for reader in readers:
            reader.join(timeout=2)
        with _RESUME_LOCK:
            if _RESUME_PROCS.get(session_id) is proc:
                _RESUME_PROCS.pop(session_id, None)
            _RESUME_OUTPUT.discard((session_id, proc.pid))
    with _RESUME_LOCK:
        cancelled = bool(token and
            ((session_id, token) in _RESUME_CANCELLED or _RESUME_ACTIVE_TOKEN.get(session_id) != token))
    if cancelled:
        raise ValueError("Cancelled")
    stdout = b"".join(output["stdout"]).decode(errors="replace")
    stderr = b"".join(output["stderr"]).decode(errors="replace")
    return subprocess.CompletedProcess(command, 0 if finished_early else proc.returncode, stdout, stderr)


def _explain_resume_failure(backend: str, result: "subprocess.CompletedProcess[str]") -> tuple[str, str]:
    """Turn a failed CLI run into a message a person can act on, plus the raw tail for diagnosis."""
    stdout, stderr = (result.stdout or "").strip(), (result.stderr or "").strip()
    text = ""
    is_error = False
    payloads = _jsonl_objects(stdout)
    payload = next((item for item in reversed(payloads) if item.get("type") == "result"), None)
    if payload is None and payloads:
        payload = payloads[-1]
    if payload:
        is_error = bool(payload.get("is_error"))
        text = str(payload.get("result") or payload.get("error") or payload.get("message") or "")
    raw = "\n".join(part for part in (text, stderr, stdout if not text or not is_error else "") if part).strip()
    low = raw.lower()
    name = "Claude" if backend == "claude" else "Codex"
    if backend == "codex" and _codex_active_writer_conflict(result):
        message = ("Another Codex process owns this session. Close the standalone session, then "
                   "reopen it with codex resume --remote unix:// <session-id> and retry.")
    elif backend == "codex" and "failed to connect to remote app server" in low:
        message = "Codex shared server is unavailable. Run codex app-server daemon start and retry."
    elif "no conversation found" in low or "no saved session" in low or "session not found" in low:
        message = f"{name} can't find this conversation's saved transcript. It may have been moved, deleted or cleaned up."
    elif re.search(r"not logged in|please run /login|invalid api key|authentication|unauthorized|\b401\b", low):
        message = f"{name} is not signed in. Open a terminal, run `{backend}` and log in, then try again."
    elif re.search(r"usage limit|rate limit|\b429\b|overloaded|quota", low):
        message = f"{name} hit a usage or rate limit. Try again later."
    elif re.search(r"prompt is too long|context.{0,20}(too long|exceed|limit)|too many tokens", low):
        message = "This conversation is too long to resume. Start a new session instead."
    elif backend == "claude" and _claude_background_conflict(result):
        owner = re.search(r"running in the background \(([0-9a-f]{8})\)", low)
        if owner:
            message = (f"Claude still owns this session. Run claude attach {owner[1]} to check for "
                       "pending work or approvals, then retry when idle.")
        else:
            message = "Claude still owns this session. Check claude agents before using claude stop."
    elif re.search(r"project.{0,30}(folder|directory).{0,30}(not found|missing)|no such file or directory", low):
        message = "The session's project folder is missing or unavailable. Restore the folder to resume this session."
    elif re.search(r"command not found|no such file|not found", low) and "conversation" not in low:
        message = f"{name} CLI is not installed or could not be found. Install it and try again."
    else:
        first = next((line.strip() for line in raw.splitlines() if line.strip()), "")
        message = first[:220] or f"{name} exited with code {result.returncode} without an error message."
    return message, raw[-300:]


def _resume_failed(backend: str, result: "subprocess.CompletedProcess[str]") -> bool:
    if result.returncode != 0:
        return True
    if backend != "claude":
        return False
    return any(bool(payload.get("is_error")) for payload in _jsonl_objects(result.stdout or ""))


def _jsonl_objects(output: str) -> list[dict[str, Any]]:
    objects = []
    for line in output.splitlines():
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            objects.append(value)
    if not objects:
        try:
            value = json.loads(output)
        except ValueError:
            return []
        if isinstance(value, dict):
            objects.append(value)
    return objects


def resume_size_info(path: Path) -> dict[str, Any]:
    try:
        size_mb = path.stat().st_size / 1_000_000
    except OSError:
        size_mb = 0.0
    return {"size_mb": round(size_mb, 1), "large": size_mb > LARGE_SESSION_MB}


_PERMISSION_MODES = {
    "claude": ("default", "plan", "acceptEdits"),
    "codex": ("read-only", "workspace-write"),
}


def resume_host_session(session_id: str, body: str, model: str = "", permission_mode: str = "") -> dict[str, Any]:
    """Resume a native session and attach bounded diagnostics to any failure."""
    _RESUME_CONTEXT.diagnostics = {}
    try:
        return _resume_host_session(session_id, body, model, permission_mode)
    except Exception as exc:
        details = getattr(_RESUME_CONTEXT, "diagnostics", {}) or {}
        detail = (
            f"transcript_path={details.get('path', '') or '(unresolved)'}; "
            f"backend={details.get('backend', 'unknown')}; "
            f"session_id={session_id}; embedded_id={details.get('embedded_id', '')}; "
            f"filename_id={details.get('filename_id', '')}; "
            f"parent_thread_id={details.get('parent_thread_id', '')}; "
            f"forked_from_id={details.get('forked_from_id', '')}; "
            f"cwd={details.get('cwd', '')}; argv={details.get('argv', [])}; "
            f"exit_code={details.get('exit_code', 'unknown')}; "
            f"stderr_tail={details.get('stderr_tail', '')}"
        )
        previous = str(getattr(exc, "detail", "") or "")
        if previous:
            detail += f"; cli_detail={previous}"
        try:
            exc.detail = detail  # type: ignore[attr-defined]
        except Exception:
            pass
        print(f"[resume] failure {detail}", file=sys.stderr, flush=True)
        raise


def _resume_host_session(session_id: str, body: str, model: str = "", permission_mode: str = "") -> dict[str, Any]:
    if not body.strip():
        raise ValueError("A message is required")
    requested_session_id = session_id
    if _find_session_path_direct(session_id) is None:  # an id with its own transcript is never redirected to a fork
        session_id = _resolve_resume_alias(session_id)
    resolved = getattr(_RESUME_CONTEXT, "resolved", None)
    found = resolved if resolved else _find_session_path(session_id)
    if not found:
        raise KeyError(_host_session_not_found(requested_session_id))
    path, backend = found
    summary = _summary(path, backend)
    filename_id = _filename_session_id(path, backend)
    if (not summary or summary["session_id"] != session_id) and filename_id != session_id:
        raise KeyError(_host_session_not_found(requested_session_id))
    if not summary:
        if backend == "claude":
            _messages, cwd, _title = _claude_messages(path)
        else:
            _messages, cwd, _title, _embedded_id = _codex_messages(path)
        summary = {"session_id": session_id, "parent_thread_id": "", "forked_from_id": "",
                   "project_root": cwd, "available": bool(cwd and Path(cwd).is_dir()),
                   "agent_type": backend}
    _RESUME_CONTEXT.diagnostics = {
        "path": str(path), "backend": backend, "embedded_id": summary.get("session_id", ""),
        "filename_id": _filename_session_id(path, backend),
        "parent_thread_id": summary.get("parent_thread_id", ""),
        "forked_from_id": summary.get("forked_from_id", ""), "cwd": summary.get("project_root", ""),
        "argv": [], "exit_code": "unknown", "stderr_tail": "",
    }
    if not summary["available"]:
        raise ValueError("The session's project folder is unavailable")
    if model:
        from .runners import validate_choice
        validate_choice(backend, model)
    if permission_mode and permission_mode not in _PERMISSION_MODES.get(backend, ()):
        raise ValueError(f"Unsupported permission mode for {backend}")
    if backend == "claude" and not model and not permission_mode:
        live = _live_claude_turn(path, session_id, body)
        if live is not None:
            return live
    executable = shutil.which(backend)
    if not executable:
        raise ValueError(f"{backend.title()} CLI is not installed or available on PATH")
    if backend == "codex" and body.strip() == "/compact":
        return _compact_codex(executable, summary["project_root"], session_id)
    run_cwd = summary["project_root"]
    run_env = None
    if backend == "claude":
        project_root = Path(summary["project_root"])
        if sys.platform == "darwin" and project_root.parts[:2] == ("/", "Volumes"):
            # Claude can block in getcwd() when started inside a mounted volume.
            # Keep the CLI process on the local disk while granting access to
            # the original project and loading its CLAUDE.md instructions.
            run_cwd = str(Path.home())
            run_env = os.environ.copy()
            run_env["CLAUDE_CODE_ADDITIONAL_DIRECTORIES_CLAUDE_MD"] = "1"
            command = [executable, "--add-dir", str(project_root), "--resume", session_id,
                       "--print", "--output-format", "stream-json", "--include-partial-messages", "--verbose", body]
        else:
            command = [executable, "--resume", session_id, "--print", "--output-format", "stream-json",
                       "--include-partial-messages", "--verbose", body]
    else:
        command = [executable, "exec", "resume", session_id, "--skip-git-repo-check", "--json",
                   *_codex_server_args(), "--", body]
    if model:
        if backend == "claude":
            command[1:1] = ["--model", model]
        else:
            command[3:3] = ["--model", model]
    if permission_mode:
        if backend == "claude":
            command[1:1] = ["--permission-mode", permission_mode]
        else:
            command[2:2] = ["--sandbox", permission_mode]
    _RESUME_CONTEXT.diagnostics.update(
        cwd=run_cwd, argv=["[REDACTED]" if arg == body else arg for arg in command]
    )
    start_offset = path.stat().st_size if backend == "claude" and path.is_file() else 0
    result = _run_resume_cli(command, run_cwd, run_env, session_id)
    # A terminal can own a turn long after the transcript freshness window.
    # Only the CLI's explicit pre-start rejection permits another delivery attempt.
    if (backend == "codex" and "--remote" in command and result.returncode == 1
            and "Error: remote thread already has an active turn" in (result.stderr or "").splitlines()
            and not any(event.get("type") == "turn.started" for event in _jsonl_objects(result.stdout or ""))):
        from . import live_codex
        token = getattr(_RESUME_CONTEXT, "token", None)
        def check_cancelled():
            with _RESUME_LOCK:
                if token and ((session_id, token) in _RESUME_CANCELLED or _RESUME_ACTIVE_TOKEN.get(session_id) != token):
                    raise ValueError("Cancelled")
        check_cancelled()
        if not (model or permission_mode or body.lstrip().startswith("/") or getattr(_RESUME_CONTEXT, "defer_until_idle", False)):
            live_codex.steer(session_id, body, getattr(_RESUME_CONTEXT, "request_id", ""))
            return {"session_id": session_id, "reply": "", "steered": True}
        deadline = time.monotonic() + _resume_timeout()
        while time.monotonic() < deadline:
            check_cancelled()
            status = live_codex.thread_status(session_id)
            if not status:
                raise ValueError("Could not confirm that Codex is idle. Message not sent.")
            if status.get("type") == "idle":
                check_cancelled()
                result = _run_resume_cli(command, run_cwd, run_env, session_id)
                break
            time.sleep(2)
        else:
            raise ValueError("Codex is still busy. Check for a pending approval before retrying.")
    if backend == "claude" and _release_idle_claude(executable, session_id, result):
        result = _run_resume_cli(command, run_cwd, run_env, session_id)
    _RESUME_CONTEXT.diagnostics.update(exit_code=result.returncode, stderr_tail=(result.stderr or "")[-300:])
    return _native_reply(backend, result, session_id, path, start_offset)


def _native_reply(backend, result, session_id, path=None, start_offset=0):
    resumed_id = session_id
    if _resume_failed(backend, result):
        message, detail = _explain_resume_failure(backend, result)
        error = ValueError(message)
        error.detail = detail  # type: ignore[attr-defined]
        raise error
    output = result.stdout or ""
    reply = ""
    empty_reply = False
    if backend == "claude":
        events = _jsonl_objects(output)
        if not events and output.strip() and not output.lstrip().startswith(("{", "[")):
            reply = output.strip()
        response = next((item for item in reversed(events) if item.get("type") == "result"), None)
        if response and isinstance(response.get("result"), str):
            reply = response["result"].strip()
        if not reply:
            streamed = []
            for item in events:
                if item.get("type") == "stream_event":
                    delta = (item.get("event") or {}).get("delta") or {}
                    if delta.get("type") == "text_delta" and delta.get("text"):
                        streamed.append(str(delta["text"]))
                elif item.get("type") == "assistant":
                    text = _text((item.get("message") or {}).get("content"))
                    if text:
                        streamed = [text]
            reply = "".join(streamed).strip()
        if not reply and path:
            reply = _last_transcript_assistant(path, backend, start_offset)
        if not reply:
            raise ValueError("Claude exited without answering. Check the transcript before retrying. Queued follow-ups were stopped.")
        if response:
            resumed_id = str(response.get("session_id") or session_id)
        else:
            resumed_id = next((str(item.get("session_id")) for item in reversed(events)
                               if item.get("type") == "system" and item.get("session_id")), session_id)
    else:
        codex_events = _jsonl_objects(output)
        if path is None:
            resumed_id = next((str(event["thread_id"]) for event in codex_events if event.get("thread_id")), "")
            if not resumed_id:
                raise ValueError("Codex did not return a session ID")
        if not codex_events and output.strip() and not output.lstrip().startswith(("{", "[")):
            reply = output.strip()
        final_item = next((item.get("item") or {} for item in reversed(codex_events)
                           if item.get("type") == "item.completed" and
                           (item.get("item") or {}).get("type") in {"agent_message", "assistant_message", "message"}), None)
        if final_item:
            reply = str(final_item.get("text") or _text(final_item.get("content")) or "").strip()
        if not reply:
            reply = _last_codex_stream_text(codex_events)
        if not reply and path:
            reply = _last_transcript_assistant(path, backend)
    if not reply:
        reply = "The agent finished without a text reply (it ended on tool calls). Open the transcript to see what it did."
        empty_reply = True
    result_data = {"reply": reply, "session_id": resumed_id}
    if empty_reply:
        result_data["empty_reply"] = True
    return result_data


def _last_transcript_assistant(path: Path, backend: str, start_offset: int = 0) -> str:
    for key in [key for key in _TRANSCRIPT_CACHE if key.startswith(f"{path}\0")]:
        _TRANSCRIPT_CACHE.pop(key, None)
    try:
        if backend == "claude":
            # Only the new turn may supply a missing CLI result.
            added = path.stat().st_size - start_offset
            if added <= 0:
                return ""
            with path.open("rb") as transcript:
                transcript.seek(start_offset + max(0, added - _TRANSCRIPT_LIMIT))
                rows = _parse_transcript_bytes(transcript.read(_TRANSCRIPT_LIMIT))
            messages = _claude_messages(path, rows)[0]
        else:
            messages = _codex_messages(path)[0]
    except (OSError, ValueError):
        return ""
    for message in reversed(messages):
        if message["author_type"] == "user":
            break
        if message.get("phase") != "commentary":
            return message["body"].strip()
    return ""


def _codex_text_delta(event: dict[str, Any]) -> str:
    item = event.get("item") or {}
    kind = item.get("type") or event.get("item_type")
    delta = event.get("delta")
    if kind not in {None, "agent_message", "assistant_message", "message"} or not isinstance(delta, str):
        return ""
    return delta


def _last_codex_stream_text(events: list[dict[str, Any]]) -> str:
    streamed = ""
    for item in events:
        if item.get("type") == "item.delta" and item.get("delta"):
            streamed += _codex_text_delta(item)
        elif item.get("type") in {"item.updated", "item.completed"}:
            message = item.get("item") or {}
            if message.get("type") in {"agent_message", "assistant_message", "message"}:
                text = str(message.get("text") or _text(message.get("content")) or "").strip()
                if text:
                    streamed = text
    return streamed.strip()


def _host_session_not_found(session_id: str) -> str:
    child_rollouts = []
    for path, backend, parent_id in _child_files():
        if parent_id == session_id:
            child_rollouts.append(path.name)
    hint = f" (referenced as the parent of child transcript(s): {', '.join(sorted(set(child_rollouts))[:3])})" if child_rollouts else ""
    return (f"Host session not found: {session_id}{hint}; searched ~/.claude/projects and "
            "~/.codex/sessions; it may have been cleaned up")


def _clear_session_lookup_caches() -> None:
    _SUMMARY_CACHE.clear()
    _CHILD_CACHE.clear()
    _TRANSCRIPT_CACHE.clear()
    with _CHILD_FILES_LOCK:
        _CHILD_FILES_CACHE.clear()


def _find_session_path(session_id: str) -> tuple[Path, str] | None:
    # A session that still has its own transcript always wins; the fork alias only covers ids that no
    # longer resolve (otherwise an original session would be redirected to an unreadable fork).
    direct = _find_session_path_direct(session_id)
    if direct:
        return direct
    aliased = _resolve_resume_alias(session_id)
    return _find_session_path_direct(aliased) if aliased != session_id else None


def _find_session_path_direct(session_id: str) -> tuple[Path, str] | None:
    for attempt in range(2):
        if attempt:
            _clear_session_lookup_caches()
        files = _session_files()
        child_paths = {str(path) for path, _, _ in _child_files()}
        candidates: list[tuple[Path, str, dict[str, Any] | None]] = []
        for path, backend in files:
            if str(path) in child_paths:
                continue
            if backend == "claude" and any("claude-mem-observer-sessions" in part or part == "observer-sessions"
                                            for part in path.parts):
                continue
            filename_id = _filename_session_id(path, backend)
            summary = _summary(path, backend)
            if backend == "claude" and summary is None and filename_id == session_id:
                try:
                    _messages, cwd, _title = _claude_messages(path)
                except (OSError, ValueError):
                    cwd = ""
                if "/.claude-mem/observer-sessions" in cwd:
                    continue
            if filename_id == session_id or (summary and summary.get("session_id") == session_id):
                candidates.append((path, backend, summary))
        if candidates:
            path, backend, _summary_data = _preferred_session_path(candidates, session_id)
            return path, backend
    return None


def _remember_turn(session_id: str, state: dict[str, Any]) -> None:
    # A slow or suspended client may ask for the previous turn after a new one starts.
    key = (session_id, state["request_id"])
    _RESUME_RECEIPTS[key] = {k: state[k] for k in (
        "session_id", "request_id", "status", "error", "detail", "finished_at", "model"
    ) if k in state}
    if state.get("reply"):
        _RESUME_RECEIPTS[key]["reply"] = state["reply"][-16000:]
    while len(_RESUME_RECEIPTS) > 256:
        del _RESUME_RECEIPTS[next(iter(_RESUME_RECEIPTS))]


def _cancel_waiting_turns(session_id: str) -> None:
    for item in _RESUME_QUEUES.pop(session_id, []):
        _remember_turn(session_id, {"session_id": session_id, "request_id": item["request_id"],
                                    "status": "cancelled", "finished_at": time.time()})


def start_native_session(directory, provider, body, *, model="", request_id="", source="local"):
    # Claude accepts a caller-supplied UUID. Codex announces its thread ID on stdout.
    sid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"agent-slack:{source}:{directory}:{provider}:{request_id}")) if request_id else str(uuid.uuid4())
    return start_host_session_resume(sid, body, request_id=request_id, source=source,
                                     model=model, new_session=(directory, provider))


def _launch_native_session(sid, directory, provider, body, model):
    executable = shutil.which(provider)
    if not executable:
        raise ValueError(f"{provider} CLI unavailable")
    selection = ["--model", model] if model else []
    if provider == "codex":
        command = [executable, "exec", "--skip-git-repo-check", "--json", *_codex_server_args(),
                   *selection, "--", body]
    else:
        command = [executable, "--session-id", sid, "--print", "--output-format", "stream-json",
                   "--include-partial-messages", "--verbose", *selection, "--", body]
    result = _run_resume_cli(command, directory, None, sid)
    return _native_reply(provider, result, sid)


def start_host_session_resume(session_id: str, body: str, on_finished=None, request_id: str | None = None,
                              source: str | None = None, *, queue_if_busy: bool = False, defer_until_idle: bool = False,
                              model: str = "", permission_mode: str = "", new_session: tuple[str, str] | None = None) -> dict[str, str]:
    """Start a native CLI resume without holding the HTTP request open."""
    if not body.strip():
        raise ValueError("A message is required")
    if model and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/@-]{0,127}", model):
        raise ValueError("Invalid model identifier")
    if permission_mode != "" and (new_session or not any(permission_mode in modes for modes in _PERMISSION_MODES.values())):
        raise ValueError("Invalid permission mode")
    # Resolve and inspect the transcript in the worker. Doing that in this HTTP
    # handler made the Send action wait on filesystem scans before the CLI even
    # started, especially when the provider has many saved sessions.
    path, backend = None, "unknown"
    info = {"size_mb": 0.0, "large": False}
    token = uuid.uuid4().hex
    started = time.time()
    with _RESUME_LOCK:
        session_id = _STARTING_THREADS.get(session_id, session_id)
        current = _RESUMES.get(session_id)
        if (session_id, request_id) in _STEERING:
            raise ValueError("Delivery already in progress")
        if current and request_id and current.get("request_id") == request_id:
            return {"status": current["status"], "session_id": session_id, "request_id": request_id}
        if request_id:
            receipt = _RESUME_RECEIPTS.get((session_id, request_id))
            if receipt:
                return {"status": receipt["status"], "session_id": session_id, "request_id": request_id}
        if current and current["status"] == "running":
            if not queue_if_busy or not request_id:
                raise ValueError("A resume is already running for this session")
            waiting = _RESUME_QUEUES.setdefault(session_id, [])
            if not any(item["request_id"] == request_id for item in waiting):
                if len(waiting) >= 50:
                    raise ValueError("This session already has 50 queued messages")
                waiting.append(dict(body=body, defer_until_idle=True, request_id=request_id, on_finished=on_finished, source=source, model=model,
                                    permission_mode=permission_mode))
            return {"status": "queued", "session_id": session_id, "request_id": request_id}
        if current and current.get("request_id"):
            _remember_turn(session_id, current)
        _RESUME_ACTIVE_TOKEN[session_id] = token
        _RESUMES[session_id] = {"status": "running", "started_at": started, "token": token,
                                "_path": str(path or ""), "request_id": str(request_id or uuid.uuid4().hex),
                                "source": str(source or "local")[:32], "model": model, "launching": bool(new_session),
                                **({"backend": new_session[1]} if new_session else {}),
                                "events": [], "next": 0, "partial_text": "", "session_id": session_id, **info}
    def run() -> None:
        nonlocal path, backend
        job_info = dict(info)
        try:
            _RESUME_CONTEXT.token = token
            _RESUME_CONTEXT.defer_until_idle = defer_until_idle or queue_if_busy
            _RESUME_CONTEXT.request_id = request_id or ""
            found = None if new_session else _find_session_path(session_id)
            if new_session:
                backend = new_session[1]
            if found:
                path, backend = found
                resume_info = resume_size_info(path)
                job_info = resume_info
                _RESUME_CONTEXT.resolved = found
                with _RESUME_LOCK:
                    if (_RESUMES.get(session_id) or {}).get("token") == token:
                        _RESUMES[session_id].update(_path=str(path), backend=backend, **resume_info)
            print(f"[resume] start {session_id[:8]} backend={backend} size={job_info['size_mb']}MB",
                  file=sys.stderr, flush=True)
            if new_session:
                result = _launch_native_session(session_id, *new_session, body, model)
            elif permission_mode:
                result = resume_host_session(session_id, body, model=model, permission_mode=permission_mode)
            elif model:
                result = resume_host_session(session_id, body, model=model)
            else:
                result = resume_host_session(session_id, body)
            if result.get("session_id") and result["session_id"] != session_id:
                _remember_resume_alias(session_id, str(result["session_id"]))
            state = {"status": "completed", **result}
        except Exception as exc:  # surfaced to the browser by polling the job
            if str(exc) == "Cancelled" or (session_id, token) in _RESUME_CANCELLED:
                state = {"status": "cancelled"}
            else:
                state = {"status": "failed", "error": str(exc), "detail": str(getattr(exc, "detail", "") or str(exc))[:2000]}
        finally:
            if getattr(_RESUME_CONTEXT, "token", None) == token:
                del _RESUME_CONTEXT.token
                del _RESUME_CONTEXT.defer_until_idle
                del _RESUME_CONTEXT.request_id
            if hasattr(_RESUME_CONTEXT, "resolved"):
                del _RESUME_CONTEXT.resolved
        state.update(started_at=started, finished_at=time.time(), token=token, **job_info)
        with _RESUME_LOCK:
            # A cancelled job may already have been replaced by a newer resume: never overwrite that one,
            # and never clear the newer job's cancel flag.
            if (_RESUMES.get(session_id) or {}).get("token") == token:
                previous = _RESUMES[session_id]
                merged = {**previous, **state}
                # Some streaming protocols announce the fork ID before the
                # final result, whose session_id may still be the source ID.
                if state.get("session_id") == session_id and previous.get("session_id") != session_id:
                    merged["session_id"] = previous["session_id"]
                _RESUMES[session_id] = merged
                target = session_id
                if new_session:
                    target = merged.get("session_id") or session_id
                    _STARTING_THREADS.pop(target, None)
                    merged.pop("launching", None)
                    merged["created"] = True
                    if target != session_id:
                        _RESUMES[target] = merged
                waiting = _RESUME_QUEUES.get(session_id)
                if waiting:
                    if merged["status"] != "completed" or merged.get("session_id") != target:
                        # Never silently replay follow-ups after a failed or redirected turn.
                        _cancel_waiting_turns(session_id)
                    else:
                        following = waiting.pop(0)
                        _RESUME_QUEUES.pop(session_id)
                        if waiting:
                            _RESUME_QUEUES[target] = waiting
                        start_host_session_resume(target, **following)
            if _RESUME_ACTIVE_TOKEN.get(session_id) == token:
                _RESUME_ACTIVE_TOKEN.pop(session_id, None)
            _RESUME_CANCELLED.discard((session_id, token))
        outcome = state.get("error") or (str(state.get("reply") or "ok")[:160] if state["status"] == "completed" else state["status"])
        print(f"[resume] end {session_id[:8]} backend={backend} size={job_info['size_mb']}MB {state['status']} "
              f"in {time.time() - started:.1f}s: {outcome}", file=sys.stderr, flush=True)
        if on_finished and state["status"] != "cancelled" and not state.get("steered"):
            try:
                on_finished(state)
            except Exception:
                pass

    threading.Thread(target=run, name=f"host-session-resume-{session_id[:8]}", daemon=True).start()
    return {"status": "running", "session_id": session_id,
            "request_id": str(request_id or (_RESUMES.get(session_id) or {}).get("request_id") or "")}


# A killed CLI leaves a transcript with no end-of-turn marker, which would read as "Running" for 15 minutes.
# Remember when the user stopped the session; it stays idle until the transcript is written again.
_STOPPED_AT: dict[str, float] = {}


def cancel_host_session_resume(session_id: str) -> dict[str, str]:
    """Stop a running resume (kills the CLI and its children) and free the session for a new one."""
    with _RESUME_LOCK:
        session_id = _STARTING_THREADS.get(session_id, session_id)
        state = _RESUMES.get(session_id)
        if not state or state.get("status") != "running":
            raise LookupError("No resume is running for this session")
        token = str(state.get("token") or "")
        _RESUME_CANCELLED.add((session_id, token))
        _STARTING_THREADS.pop(state.get("session_id"), None)
        _cancel_waiting_turns(session_id)
        proc = _RESUME_PROCS.get(session_id)
        _RESUMES[session_id] = {**state, "status": "cancelled", "finished_at": time.time()}
    stopped_ids = {session_id, str(state.get("session_id") or "")} - {""}
    if proc is not None:
        _kill_group(proc)
        time.sleep(0.3)  # let the dying CLI flush its last transcript write before the stop time is taken
    for stopped_id in stopped_ids:
        _STOPPED_AT[stopped_id] = time.time()
    print(f"[resume] cancelled {session_id[:8]}", file=sys.stderr, flush=True)
    return {"status": "cancelled", "session_id": session_id}


def host_session_resume_status(session_id: str, after: int = -1, request_id: str = "") -> dict[str, Any]:
    with _RESUME_LOCK:
        session_id = _STARTING_THREADS.get(session_id, session_id)
        state = dict(_RESUMES.get(session_id) or {"status": "unknown"})
        if request_id and state.get("request_id") != request_id and state.get("created") and state.get("session_id") in _RESUMES:
            session_id = state["session_id"]
            state = dict(_RESUMES[session_id])
        if request_id and state.get("request_id") != request_id:
            receipt = _RESUME_RECEIPTS.get((session_id, request_id))
            if receipt:
                return dict(receipt)
            if any(item["request_id"] == request_id for item in _RESUME_QUEUES.get(session_id, [])):
                return {"status": "queued", "session_id": session_id, "request_id": request_id}
        aliases = dict(_RESUME_ALIASES)
    events = state.get("events") or []
    state["events"] = [event for event in events if int(event.get("i", -1)) > after]
    state["next"] = max((int(event.get("i", -1)) for event in events), default=-1) + 1
    state["aliases"] = aliases
    path = state.pop("_path", "")
    state.pop("token", None)
    if state.get("started_at") is not None:
        started = float(state["started_at"])
        state["elapsed"] = round(max(0.0, float(state.get("finished_at") or time.time()) - started), 1)
    if state.get("status") == "running":
        try:
            grew = bool(path) and Path(path).stat().st_mtime > started
        except OSError:
            grew = False
        with _RESUME_LOCK:
            proc = _RESUME_PROCS.get(session_id)
            produced_output = bool(proc and (session_id, proc.pid) in _RESUME_OUTPUT)
        state["stage"] = "working" if grew or produced_output else "starting"
    return state
