"""Small MCP-compatible stdio adapter for AgentSlack.

Project tools are workspace scoped; this server never exposes a shell or
arbitrary file access.
"""
from __future__ import annotations

import json
import sys
import argparse
import base64
from hashlib import sha256
from datetime import datetime, timezone
import re
import os
import tempfile
import threading
import uuid
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable

from .servers import AgentServerManager
from .titles import short_title
from .storage import utc_now

_HOST_SENDS: deque[float] = deque()
_HOST_SENDS_LOCK = threading.Lock()
_HOST_AUDIT_LOCK = threading.Lock()
_HOST_REMOTE_TOOLS = {"get_host_session_options", "start_host_session", "list_host_sessions", "get_host_session", "send_host_session_message",
                      "get_host_session_resume_status", "cancel_host_session_resume"}


def _reserve_host_send():
    with _HOST_SENDS_LOCK:
        now = time.monotonic()
        while _HOST_SENDS and now - _HOST_SENDS[0] >= 60:
            _HOST_SENDS.popleft()
        if len(_HOST_SENDS) >= 10:
            raise ValueError("Remote session send rate limit reached; try again later")
        _HOST_SENDS.append(now)


def _host_remote_path(manager: AgentServerManager) -> Path:
    return Path(manager.data_root) / "host-remote.json"


def _host_remote_enabled(manager: AgentServerManager) -> bool:
    if os.environ.get("AGENT_SLACK_REMOTE_HOST_SESSIONS", "").strip() == "0":
        return False
    try:
        value = json.loads(_host_remote_path(manager).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        value = {}
    return isinstance(value, dict) and value.get("enabled") is True


def _scrub_host_text(value: str) -> str:
    """Remove common credential-shaped strings before remote text leaves the host."""
    value = re.sub(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{12,}", "Bearer [redacted]", value)
    value = re.sub(r"\b(?:sk-[A-Za-z0-9_-]{16,}|xox[baprs]-[A-Za-z0-9-]{12,})\b", "[redacted credential]", value)
    value = re.sub(r"(?i)\b(password|token|secret|api[_-]?key)\s*([:=])\s*([^\s,;]+)", r"\1\2[redacted]", value)
    return value


def get_host_remote_setting(manager: AgentServerManager) -> dict[str, bool]:
    forced_off = os.environ.get("AGENT_SLACK_REMOTE_HOST_SESSIONS", "").strip() == "0"
    return {"enabled": _host_remote_enabled(manager), "forced_off": forced_off}


def set_host_remote_setting(manager: AgentServerManager, enabled: bool) -> dict[str, bool]:
    path = _host_remote_path(manager)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".host-remote-", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump({"enabled": bool(enabled)}, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        os.chmod(path, 0o600)
    finally:
        try: os.unlink(temporary)
        except FileNotFoundError: pass
    return get_host_remote_setting(manager)


def _audit_host_call(manager: AgentServerManager, tool: str, session_id: str = "", request_id: str = "",
                     ok: bool = True, message: str = "") -> None:
    path = Path(manager.data_root) / "host-remote-audit.jsonl"
    record = {"ts": utc_now(), "tool": tool, "session_id": session_id[:256], "request_id": request_id[:128],
              "ok": bool(ok), "body_sha256": sha256(message.encode("utf-8")).hexdigest() if message else "",
              "body_length": len(message)}
    encoded = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
    with _HOST_AUDIT_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size + len(encoded) > 1_000_000:
            rotated = path.with_suffix(path.suffix + ".1")
            try: rotated.unlink()
            except FileNotFoundError: pass
            os.replace(path, rotated)
            os.chmod(rotated, 0o600)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try: os.write(fd, encoded)
        finally: os.close(fd)
        os.chmod(path, 0o600)


def _safe_host_progress(progress: Any) -> list[dict[str, str]]:
    if not isinstance(progress, list):
        return []
    safe = []
    for step in progress[-40:]:
        if not isinstance(step, dict):
            continue
        label = _scrub_host_text(re.sub(r"(?:/[^\s:]+)+", "[path]", str(step.get("label") or ""))[:160])
        safe.append({"kind": str(step.get("kind") or "")[:32], "state": str(step.get("state") or "")[:32],
                     "label": label})
    return safe


def _read_session_records(path: Path) -> dict[str, dict[str, Any]]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_session_records(path: Path, records: dict[str, dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".mcp_sessions-", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(records, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        os.chmod(path, 0o600)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


class AgentSlackMCP:
    MAX_MEMORY_RESULT_CHARS = 1200
    MAX_STATUS_TASKS = 50
    MAX_MEMORY_RESULTS = 8
    _session_locks: dict[str, threading.RLock] = {}
    _session_locks_guard = threading.Lock()

    def __init__(self, manager: AgentServerManager, enable_remote_host_sessions: bool = False):
        self.manager = manager
        self.enable_remote_host_sessions = enable_remote_host_sessions
        self._call_context = threading.local()

    @staticmethod
    def _compact_agent(agent: dict[str, Any]) -> dict[str, Any]:
        """Keep MCP status responses small; system prompts stay local."""
        allowed = ("agent_id", "name", "title", "summary", "source_path", "group", "kind", "tools")
        return {key: agent[key] for key in allowed if key in agent}

    @classmethod
    def _compact_task(cls, task: dict[str, Any]) -> dict[str, Any]:
        compact = dict(task)
        if isinstance(compact.get("instruction"), str):
            compact["instruction"] = compact["instruction"][:cls.MAX_MEMORY_RESULT_CHARS]
        if isinstance(compact.get("result"), str):
            compact["result"] = compact["result"][:cls.MAX_MEMORY_RESULT_CHARS]
        elif compact.get("result") is not None:
            try:
                encoded = json.dumps(compact["result"], ensure_ascii=False)
                compact["result"] = encoded[:cls.MAX_MEMORY_RESULT_CHARS]
            except (TypeError, ValueError):
                compact["result"] = str(compact["result"])[:cls.MAX_MEMORY_RESULT_CHARS]
        return compact

    def _app(self, workspace_key: str):
        if not str(workspace_key or "").strip():
            raise ValueError("workspace_key is required")
        return self.manager.app_for_workspace(workspace_key)

    def get_project_status(self, workspace_key: str) -> dict[str, Any]:
        app = self._app(workspace_key)
        active_runs = []
        for run in app.list_active_runs():
            compact_run = {key: value for key, value in run.items() if key != "tasks"}
            compact_run["tasks"] = []
            for task in list(run.get("tasks") or [])[:self.MAX_STATUS_TASKS]:
                compact_task = dict(task)
                if isinstance(compact_task.get("text"), str):
                    compact_task["text"] = compact_task["text"][-self.MAX_MEMORY_RESULT_CHARS:]
                compact_run["tasks"].append(compact_task)
            active_runs.append(compact_run)
        return {
            "workspace_key": app.workspace_key,
            "architecture": app.architecture_summary(),
            "agents": [self._compact_agent(agent) for agent in app.list_agents()],
            "active_runs": active_runs,
            "tasks": [self._compact_task(task) for task in app.list_tasks()[:self.MAX_STATUS_TASKS]],
        }

    def get_agent_status(self, workspace_key: str, agent_id: str | None = None) -> Any:
        app = self._app(workspace_key)
        if agent_id:
            agent = app.get_agent(agent_id)
            if agent is None:
                raise KeyError(f"Agent not found: {agent_id}")
            return self._compact_agent(agent)
        return [self._compact_agent(agent) for agent in app.list_agents()]

    def search_memory(self, workspace_key: str, query: str, sources: list[str] | None = None,
                      limit: int = 10) -> list[dict[str, Any]]:
        safe_limit = min(max(1, int(limit or 10)), self.MAX_MEMORY_RESULTS)
        return self._app(workspace_key).search_memory(query, sources=sources, limit=safe_limit)

    def get_project_memory(self, workspace_key: str) -> dict[str, Any]:
        return self._app(workspace_key).get_project_memory()

    def append_project_decision(self, workspace_key: str, content: str, rationale: str | None = None,
                                source: str | None = None) -> dict[str, Any]:
        return self._app(workspace_key).append_project_decision(content, rationale, source or "chatgpt")

    def append_project_insight(self, workspace_key: str, content: str, insight_type: str = "general",
                               source: str | None = None) -> dict[str, Any]:
        return self._app(workspace_key).append_project_insight(content, insight_type, source or "chatgpt")

    def update_project_summary(self, workspace_key: str, section: str, content: str,
                               source: str | None = None) -> dict[str, Any]:
        return self._app(workspace_key).update_project_summary(section, content, source or "chatgpt")

    def list_project_files(self, workspace_key: str) -> list[dict[str, Any]]:
        return self._app(workspace_key).list_project_files()

    def search_project_files(self, workspace_key: str, query: str) -> list[dict[str, Any]]:
        return self._app(workspace_key).search_project_files(query)

    def read_project_file(self, workspace_key: str, path: str) -> dict[str, Any]:
        return self._app(workspace_key).read_project_file(path)

    def list_tasks(self, workspace_key: str) -> list[dict[str, Any]]:
        return self._app(workspace_key).list_tasks()

    def get_task(self, workspace_key: str, task_id: str) -> dict[str, Any] | None:
        return self._app(workspace_key).get_task(task_id)

    def create_task(self, workspace_key: str, agent_id: str, instruction: str,
                    session_id: str | None = None) -> dict[str, Any]:
        return self.create_session_task(workspace_key, agent_id, instruction, session_id, getattr(self._call_context, "meta", None))

    def create_session_task(self, workspace_key: str, agent_id: str, instruction: str,
                            session_id: str | None, meta: dict[str, Any] | None,
                            skill_name: str | None = None) -> dict[str, Any]:
        app = self._app(workspace_key)
        explicit = session_id is not None
        if explicit and (not isinstance(session_id, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", session_id)):
            raise ValueError("session_id must be 1-128 characters using letters, digits, '.', '_', ':', or '-'")
        source = "explicit"
        conversation = session_id or ""
        if not explicit:
            meta = meta if isinstance(meta, dict) else {}
            for key, label in (("openai/session", "chatgpt"), ("anthropic/session", "claude"),
                               ("claude/conversation_id", "claude"), ("conversationId", "claude"),
                               ("conversation_id", "claude")):
                candidate = meta.get(key)
                if isinstance(candidate, str) and candidate:
                    source, conversation = label, candidate
                    break
        path = app.data_root / "mcp_sessions.json"
        with self._session_locks_guard:
            lock = self._session_locks.setdefault(str(path), threading.RLock())
        mapping_key = sha256(f"{source}|{conversation}|{agent_id}".encode()).hexdigest() if conversation else ""
        with lock:
            records = _read_session_records(path)
            if explicit and session_id.startswith("as_"):
                if not re.fullmatch(r"as_[0-9a-f]{16}", session_id):
                    raise ValueError("Invalid session_id token")
                found = next(((key, value) for key, value in records.items()
                              if value.get("token") == session_id and value.get("agent_id") == agent_id), None)
                if found is None:
                    raise ValueError("Unknown session_id token")
                mapping_key, record = found
                conversation = record.get("conversation_id_hash", session_id)
                source = record.get("source", source)
            record = records.get(mapping_key) if mapping_key else None
            chat = app.get_chat(record.get("chat_id")) if record else None
            reused = bool(chat and agent_id in (chat.get("member_ids") or []))
            if not reused:
                agent = app.get_agent(agent_id)
                if agent is None:
                    raise ValueError(f"Agent not found: {agent_id}")
                label = str(agent.get("name") or agent.get("title") or agent_id)
                title_source = {"chatgpt": "ChatGPT", "claude": "Claude", "explicit": "Session"}[source]
                chat = app.create_chat(f"{title_source} · {short_title(instruction) or label}", [agent_id], kind="task")
                if not mapping_key:
                    conversation = uuid.uuid4().hex
                    mapping_key = sha256(f"explicit|{conversation}|{agent_id}".encode()).hexdigest()
                token = "as_" + uuid.uuid4().hex[:16]
                record = {"chat_id": chat["chat_id"], "agent_id": agent_id, "source": source,
                          "conversation_id_hash": sha256(conversation.encode()).hexdigest(),
                          "created": utc_now(), "last_used": utc_now(), "task_count": 0, "token": token}
                records[mapping_key] = record
            else:
                token = record.get("token") or ("as_" + uuid.uuid4().hex[:16])
            record["last_used"] = utc_now()
            record["task_count"] = int(record.get("task_count", 0)) + 1
            # Explicit tokens resolve to the same record on later calls.
            record["token"] = token
            records[mapping_key] = record
            if len(records) > 500:
                records = dict(sorted(records.items(), key=lambda pair: pair[1].get("last_used", ""))[-500:])
            _write_session_records(path, records)
        instruction_text = instruction
        if skill_name:
            skill = resolve_project_skill(app.project_root, skill_name)
            instruction_text = (f"Use the project skill {skill['skill_name']} from {skill['path']}. Read its complete SKILL.md before acting.\n\nUser request:\n{instruction}")
        task = app.create_task(agent_id, instruction_text, source=source, chat_id=chat["chat_id"],
                               extra={"session_id": token, "session_reused": reused,
                                      **({"skill_name": skill_name} if skill_name else {})})
        return {**task, "session_id": token, "chat_id": chat["chat_id"], "session_reused": reused}

    def cancel_task(self, workspace_key: str, task_id: str) -> dict[str, Any]:
        return self._app(workspace_key).cancel_task_record(task_id)

    def list_task_artifacts(self, workspace_key: str, task_id: str) -> list[dict[str, Any]]:
        return self._app(workspace_key).list_task_artifacts(task_id)

    def get_task_artifact(self, workspace_key: str, task_id: str, artifact_id: str) -> dict[str, Any]:
        app = self._app(workspace_key)
        path, metadata = app.get_task_artifact(task_id, artifact_id)
        max_resource_bytes = 25 * 1024 * 1024
        if path.stat().st_size > max_resource_bytes:
            raise ValueError("Artifact is too large for an MCP file response; use the local AgentSlack app")
        return {
            "uri": f"agent-slack://{app.workspace_key}/tasks/{task_id}/artifacts/{artifact_id}",
            "mimeType": metadata.get("content_type", "application/octet-stream"),
            "blob": base64.b64encode(path.read_bytes()).decode("ascii"),
            "name": metadata.get("filename", path.name),
            "size": path.stat().st_size,
        }

    def download_task_artifact(self, workspace_key: str, task_id: str, artifact_id: str) -> dict[str, Any]:
        """Return a materializable MCP file resource for any safe artifact type.

        ``file_id`` is the stable AgentSlack artifact ID. ChatGPT uses the
        embedded resource or resource URI to fetch the bytes through MCP and
        can then materialize the file in its conversation/file surface. The
        artifact's extension is deliberately not used as an allow-list: the
        project-scoped storage/security checks have already rejected secrets
        and files outside the task artifact directory.
        """
        app = self._app(workspace_key)
        path, metadata = app.get_task_artifact(task_id, artifact_id)
        max_resource_bytes = 25 * 1024 * 1024
        if path.stat().st_size > max_resource_bytes:
            raise ValueError("Artifact is too large for an MCP file response; use the local AgentSlack app")
        uri = f"agent-slack://{app.workspace_key}/tasks/{task_id}/artifacts/{artifact_id}"
        return {
            "file_uri": {
                "download_url": uri,
                "file_id": artifact_id,
                "mime_type": metadata.get("content_type", "application/octet-stream"),
                "file_name": metadata.get("filename", path.name),
            },
            "uri": uri,
            "name": metadata.get("filename", path.name),
            "mimeType": metadata.get("content_type", "application/octet-stream"),
            "size": path.stat().st_size,
            # Kept out of structuredContent below; this is the actual binary
            # payload for MCP hosts that cannot dereference agent-slack://.
            "_blob": base64.b64encode(path.read_bytes()).decode("ascii"),
        }

    @staticmethod
    def _artifact_content(value: dict[str, Any]) -> list[dict[str, Any]]:
        """Build MCP content that works for binary and human-readable files.

        The embedded ``resource`` is the canonical download representation for
        every MIME type, including OBJ/BLEND/PDF/JSON/Markdown/video and
        unknown binary formats. Native image/audio blocks are added as hints so
        clients that support inline media can preview those files without
        sacrificing the generic downloadable resource.
        """
        mime_type = value["mimeType"]
        blob = value["_blob"]
        content: list[dict[str, Any]] = [{
            "type": "resource",
            "resource": {"uri": value["uri"], "mimeType": mime_type, "blob": blob},
        }]
        if mime_type.startswith("image/"):
            content.insert(0, {"type": "image", "data": blob, "mimeType": mime_type})
        elif mime_type.startswith("audio/"):
            content.insert(0, {"type": "audio", "data": blob, "mimeType": mime_type})
        content.append({
            "type": "resource_link", "uri": value["uri"], "name": value["name"],
            "mimeType": mime_type, "size": value["size"],
        })
        return content

    def read_resource(self, uri: str) -> dict[str, Any]:
        """Read only an AgentSlack resource URI previously issued by this server."""
        match = re.fullmatch(r"agent-slack://([^/]+)/tasks/([^/]+)/artifacts/([0-9a-f]{32})", uri)
        if not match:
            raise ValueError("Unsupported or invalid AgentSlack resource URI")
        workspace_key, task_id, artifact_id = match.groups()
        return self.get_task_artifact(workspace_key, task_id, artifact_id)

    def list_project_skills(self, workspace_key: str) -> list[dict[str, Any]]:
        return self._app(workspace_key).list_project_skills()

    def run_project_skill(self, workspace_key: str, agent_id: str, skill_name: str,
                          instruction: str, session_id: str | None = None) -> dict[str, Any]:
        return self.create_session_task(workspace_key, agent_id, instruction, session_id,
                                        getattr(self._call_context, "meta", None), skill_name)

    def remote_host_sessions_enabled(self) -> bool:
        return self.enable_remote_host_sessions and _host_remote_enabled(self.manager)

    def _remote_host_call(self, name: str, **arguments: Any) -> Any:
        session_id = str(arguments.get("session_id") or "")
        request_id = str(arguments.get("request_id") or "")
        message = str(arguments.get("message") or "")
        call_meta = getattr(self._call_context, "meta", {})
        source = "chatgpt" if isinstance(call_meta, dict) and isinstance(call_meta.get("openai/session"), str) else "mcp"
        ok = False
        try:
            if not self.remote_host_sessions_enabled():
                raise PermissionError("Remote host sessions are disabled in Server Settings")
            if len(request_id) > 128:
                raise ValueError("request_id must be at most 128 characters")
            if len(session_id) > 256:
                raise ValueError("session_id must be at most 256 characters")
            from . import host_sessions as hs
            from . import session_options
            model = str(arguments.get("model") or "")
            if name == "get_host_session_options":
                value = session_options.options(self.manager, str(arguments.get("query") or ""), remote=True)
            elif name == "start_host_session":
                if not message.strip() or len(message) > 8000:
                    raise ValueError("message must contain 1 to 8000 characters")
                _reserve_host_send()
                value = session_options.start(self.manager, str(arguments.get("directory") or ""),
                                              str(arguments.get("provider") or ""), model, message,
                                              request_id, remote=True, source=source)
                session_id = value["session_id"]
                value["poll_session_id"] = session_id
                request_id = value["request_id"]
            elif name == "list_host_sessions":
                scope = arguments.get("scope", "active")
                if scope not in {"active", "all"}:
                    raise ValueError("scope must be 'active' or 'all'")
                limit = min(50, max(1, int(arguments.get("limit", 20))))
                rows = hs.list_host_sessions()
                if scope == "active":
                    rows = [row for row in rows if row.get("status") == "Running" or row.get("resuming")]
                project = str(arguments.get("project") or "").casefold()
                query = str(arguments.get("query") or "").casefold()
                if len(project) > 256 or len(query) > 256:
                    raise ValueError("project and query must be at most 256 characters")
                if project:
                    rows = [row for row in rows if project in str(row.get("project_name") or "").casefold()]
                if query:
                    rows = [row for row in rows if query in " ".join(
                        str(row.get(key) or "") for key in ("session_id", "title", "project_name", "preview")
                    ).casefold()]
                fields = ("session_id", "agent_type", "title", "project_name", "status", "updated_at",
                          "preview", "resuming", "subagents_total", "subagents_running")
                value = [{key: (_scrub_host_text(str(row.get(key) or "")[:160])
                                if key in {"preview", "title", "project_name"} else row.get(key))
                          for key in fields} for row in rows[:limit]]
            elif name == "get_host_session":
                limit = min(50, max(1, int(arguments.get("message_limit", 20))))
                detail = hs.get_host_session(session_id)
                if not detail:
                    raise KeyError(f"Host session not found: {session_id}")
                messages = [{"author_type": str(item.get("author_type") or "")[:32],
                             "body": _scrub_host_text(str(item.get("body") or "")[-4000:])} for item in detail.get("messages", [])[-limit:]]
                value = {key: detail.get(key) for key in ("session_id", "agent_type", "title", "project_name",
                         "status", "updated_at", "preview", "subagents_total", "subagents_running",
                         "resuming") if key in detail}
                progress = _safe_host_progress(detail.get("progress"))
                value["progress"] = progress
                value["preview"] = _scrub_host_text(str(value.get("preview") or "")[:160])
                for field in ("title", "project_name"):
                    if field in value:
                        value[field] = _scrub_host_text(str(value[field] or "")[:160])
                value["current_step"] = next((step["label"] for step in reversed(progress)
                                               if step["state"] == "running"), "")
                awaiting = detail.get("awaiting")
                if isinstance(awaiting, dict):
                    options = awaiting.get("options")
                    value["awaiting"] = {
                        "id": str(awaiting.get("id") or "")[:128],
                        "kind": str(awaiting.get("kind") or "")[:32],
                        "text": _scrub_host_text(str(awaiting.get("text") or "")[:2000]),
                        "options": [_scrub_host_text(str(option)[:300]) for option in options[:20]]
                                    if isinstance(options, list) else [],
                    }
                else:
                    value["awaiting"] = None
                queued = detail.get("queued")
                value["queued"] = [{"text": _scrub_host_text(str(item.get("content") or "")[:2000]),
                                     "created_at": str(item.get("at") or "")[:64]}
                                    for item in queued[:20] if isinstance(item, dict)] if isinstance(queued, list) else []
                value["messages"] = messages
                value["subagents"] = [{key: (_scrub_host_text(str(child.get(key) or "")[:160])
                                             if key in {"preview", "name"} else child.get(key))
                                        for key in ("id", "name", "status", "updated_at", "preview") if key in child}
                                      for child in detail.get("subagents", [])[:50]]
            elif name == "send_host_session_message":
                if len(message) > 8000:
                    raise ValueError("message must be at most 8000 characters")
                if not message.strip():
                    raise ValueError("message is required")
                wait_seconds = min(50, max(0, float(arguments.get("wait_seconds", 0))))
                if not session_id or not hs.get_host_session(session_id):
                    raise KeyError(f"Host session not found: {session_id}")
                if hs.is_subagent_session(session_id):
                    raise ValueError("Cannot resume a subagent session")
                candidates = []
                child_paths = {str(path) for path, _, _ in hs._child_files()}
                for path, backend in hs._session_files():
                    summary = hs._summary(path, backend)
                    if summary and summary.get("session_id") == session_id and str(path) not in child_paths:
                        candidates.append((path, backend, summary))
                if len(candidates) != 1:
                    raise ValueError("Session transcript is ambiguous; remote resume is unavailable")
                chosen = candidates[0][2]
                if not chosen.get("available"):
                    raise ValueError("Session project folder is unavailable")
                queue = arguments.get("queue_if_busy") is True
                current = hs.host_session_resume_status(session_id)
                if current.get("status") == "running" and not queue and not (request_id and current.get("request_id") == request_id):
                    raise RuntimeError(f"A resume is already running (request_id={current.get('request_id', '')})")
                _reserve_host_send()
                try:
                    extra = {"model": model} if model else {}
                    if queue:
                        extra["queue_if_busy"] = True
                        request_id = request_id or uuid.uuid4().hex
                    result = hs.start_host_session_resume(session_id, message, request_id=request_id or None,
                                                          source=source, **extra)
                except ValueError as exc:
                    current = hs.host_session_resume_status(session_id)
                    if current.get("status") == "running":
                        raise RuntimeError(f"A resume is already running (request_id={current.get('request_id', '')})") from exc
                    raise
                value = {"status": result.get("status"), "session_id": result.get("session_id"),
                         "request_id": result.get("request_id")}
                if wait_seconds:
                    deadline = time.monotonic() + wait_seconds
                    while value["status"] in ("running", "queued") and time.monotonic() < deadline:
                        time.sleep(min(0.2, max(0, deadline - time.monotonic())))
                        state = hs.host_session_resume_status(session_id, -1, request_id)
                        value.update({key: state.get(key) for key in ("status", "session_id", "request_id") if key in state})
                        for key, cap in (("reply", 8000), ("error", 500)):
                            if key in state:
                                value[key] = _scrub_host_text(str(state.get(key) or "")[-cap:])
            elif name == "get_host_session_resume_status":
                after = max(-1, int(arguments.get("after", -1)))
                state = hs.host_session_resume_status(session_id, after, request_id)
                events = [{"i": int(event.get("i", 0)), "type": str(event.get("type") or "")[:32],
                           "text": _scrub_host_text(str(event.get("text") or "")[:1000])} for event in state.get("events", [])[:100]]
                value = {"status": state.get("status", "unknown"), "session_id": state.get("session_id", session_id),
                         "request_id": state.get("request_id", ""), "source": state.get("source", ""), "events": events, "model": state.get("model", ""),
                         "partial_text": _scrub_host_text(str(state.get("partial_text") or "")[-8000:]),
                         "reply": _scrub_host_text(str(state.get("reply") or "")[-8000:]), "error": _scrub_host_text(str(state.get("error") or "")[:500]),
                         "next": state.get("next", 0), "stage": state.get("stage", "")}
            else:
                value = hs.cancel_host_session_resume(session_id)
            ok = True
            return value
        finally:
            _audit_host_call(self.manager, name, session_id, request_id, ok, message)

    TOOLS: dict[str, Callable[..., Any]] = {
        "get_project_status": get_project_status,
        "get_agent_status": get_agent_status,
        "search_memory": search_memory,
        "get_project_memory": get_project_memory,
        "append_project_decision": append_project_decision,
        "append_project_insight": append_project_insight,
        "update_project_summary": update_project_summary,
        "list_project_files": list_project_files,
        "search_project_files": search_project_files,
        "read_project_file": read_project_file,
        "list_tasks": list_tasks,
        "get_task": get_task,
        "create_task": create_task,
        "cancel_task": cancel_task,
        "list_task_artifacts": list_task_artifacts,
        "get_task_artifact": get_task_artifact,
        "download_task_artifact": download_task_artifact,
        "list_project_skills": list_project_skills,
        "run_project_skill": run_project_skill,
        "get_host_session_options": _remote_host_call,
        "start_host_session": _remote_host_call,
        "list_host_sessions": _remote_host_call,
        "get_host_session": _remote_host_call,
        "send_host_session_message": _remote_host_call,
        "get_host_session_resume_status": _remote_host_call,
        "cancel_host_session_resume": _remote_host_call,
    }

    def call(self, name: str, arguments: dict[str, Any], meta: dict[str, Any] | None = None) -> Any:
        method = self.TOOLS.get(name)
        if method is None:
            raise KeyError(f"Unknown MCP tool: {name}")
        if name in _HOST_REMOTE_TOOLS:
            self._call_context.meta = meta or {}
            try:
                return method(self, name, **arguments)
            finally:
                self._call_context.meta = {}
        if name in {"create_task", "run_project_skill"}:
            self._call_context.meta = meta or {}
            try:
                return method(self, **arguments)
            finally:
                self._call_context.meta = {}
        arguments = dict(arguments)
        if name not in _HOST_REMOTE_TOOLS:
            arguments.pop("session_id", None)
        return method(self, **arguments)


def _tool_definitions(include_host_sessions: bool = False) -> list[dict[str, Any]]:
    fields = {
        "get_project_status": {},
        "get_agent_status": {"agent_id": {"type": "string"}},
        "search_memory": {"query": {"type": "string"}, "sources": {"type": "array", "items": {"type": "string"}}, "limit": {"type": "integer"}},
        "get_project_memory": {},
        "append_project_decision": {"content": {"type": "string"}, "rationale": {"type": "string"}, "source": {"type": "string"}},
        "append_project_insight": {"content": {"type": "string"}, "insight_type": {"type": "string"}, "source": {"type": "string"}},
        "update_project_summary": {"section": {"type": "string"}, "content": {"type": "string"}, "source": {"type": "string"}},
        "list_project_files": {},
        "search_project_files": {"query": {"type": "string"}},
        "read_project_file": {"path": {"type": "string"}},
        "list_tasks": {},
        "get_task": {"task_id": {"type": "string"}},
        "create_task": {"agent_id": {"type": "string"}, "instruction": {"type": "string"}, "session_id": {"type": "string", "maxLength": 128, "pattern": "^[A-Za-z0-9._:-]+$", "description": "Pass the session_id returned by earlier calls in this conversation to continue the same Agent Slack session."}},
        "cancel_task": {"task_id": {"type": "string"}},
        "list_task_artifacts": {"task_id": {"type": "string"}},
        "get_task_artifact": {"task_id": {"type": "string"}, "artifact_id": {"type": "string"}},
        "download_task_artifact": {"task_id": {"type": "string"}, "artifact_id": {"type": "string"}},
        "list_project_skills": {},
        "run_project_skill": {"agent_id": {"type": "string"}, "skill_name": {"type": "string"}, "instruction": {"type": "string"}, "session_id": {"type": "string", "maxLength": 128, "pattern": "^[A-Za-z0-9._:-]+$", "description": "Pass the session_id returned by earlier calls in this conversation to continue the same Agent Slack session."}},
        "get_host_session_options": {"query": {"type": "string", "maxLength": 256}},
        "start_host_session": {"directory": {"type": "string", "description": "Unique folder name or exact directory token from get_host_session_options"}, "provider": {"type": "string", "enum": ["codex", "claude"]}, "model": {"type": "string"}, "message": {"type": "string", "maxLength": 8000}, "request_id": {"type": "string", "maxLength": 128}},
        "list_host_sessions": {"scope": {"type": "string", "enum": ["active", "all"], "default": "active"}, "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20}, "project": {"type": "string", "maxLength": 256}, "query": {"type": "string", "maxLength": 256}},
        "get_host_session": {"session_id": {"type": "string"}, "message_limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20}},
        "send_host_session_message": {"model": {"type": "string", "description": "Optional model ID for this turn from the session provider"}, "queue_if_busy": {"type": "boolean"}, "session_id": {"type": "string"}, "message": {"type": "string", "maxLength": 8000}, "request_id": {"type": "string", "maxLength": 128}, "wait_seconds": {"type": "number", "minimum": 0, "maximum": 50}},
        "get_host_session_resume_status": {"request_id": {"type": "string"}, "session_id": {"type": "string"}, "after": {"type": "integer", "minimum": -1}},
        "cancel_host_session_resume": {"session_id": {"type": "string"}},
    }
    required = {
        "get_agent_status": [], "search_memory": ["query"],
        "append_project_decision": ["content"], "append_project_insight": ["content"],
        "update_project_summary": ["section", "content"], "search_project_files": ["query"],
        "read_project_file": ["path"], "get_task": ["task_id"],
        "create_task": ["agent_id", "instruction"], "cancel_task": ["task_id"],
        "list_task_artifacts": ["task_id"], "get_task_artifact": ["task_id", "artifact_id"],
        "download_task_artifact": ["task_id", "artifact_id"],
        "run_project_skill": ["agent_id", "skill_name", "instruction"],
        "start_host_session": ["directory", "provider", "message"],
        "get_host_session": ["session_id"], "send_host_session_message": ["session_id", "message"],
        "get_host_session_resume_status": ["session_id"], "cancel_host_session_resume": ["session_id"],
    }
    names = [name for name in AgentSlackMCP.TOOLS if include_host_sessions or name not in _HOST_REMOTE_TOOLS]
    return [{"name": name, "description": (
                f"AgentSlack project-scoped {name}. Pass the session_id returned by earlier calls in this conversation to continue the same Agent Slack session."
                if name in {"create_task", "run_project_skill"} else
                "Suggest known directory names by prefix or substring and list native provider/model IDs." if name == "get_host_session_options" else
                "Start a new native session with its first message. Poll get_host_session_resume_status using poll_session_id, then use the completed session_id for follow-ups." if name == "start_host_session" else
                f"Owner-enabled remote native host-session tool: {name}. No transcript paths are returned."
                if name in _HOST_REMOTE_TOOLS else f"AgentSlack project-scoped {name}"),
             "inputSchema": {"type": "object", "required": (["workspace_key", *required.get(name, [])]
                                                               if name not in _HOST_REMOTE_TOOLS else required.get(name, [])),
                              "properties": ({"workspace_key": {"type": "string"}, **fields[name]}
                                             if name not in _HOST_REMOTE_TOOLS else fields[name])}}
            for name in names]


def serve_stdio(adapter: AgentSlackMCP) -> None:
    for line in sys.stdin:
        try:
            request = json.loads(line)
            response = handle_jsonrpc(adapter, request)
        except Exception as exc:
            response = {"jsonrpc": "2.0", "id": request.get("id") if isinstance(request, dict) else None,
                        "error": {"code": -32000, "message": str(exc)}}
        if response is not None:
            sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
            sys.stdout.flush()


def handle_jsonrpc(adapter: AgentSlackMCP, request: dict[str, Any]) -> dict[str, Any] | None:
    method = request.get("method")
    # MCP notifications, including initialized, never receive a JSON-RPC reply.
    if method == "notifications/initialized" or "id" not in request:
        return None
    if method == "initialize":
        requested_version = str((request.get("params") or {}).get("protocolVersion") or "")
        supported_versions = {"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"}
        protocol_version = requested_version if requested_version in supported_versions else "2024-11-05"
        result = {"protocolVersion": protocol_version, "capabilities": {"tools": {}, "resources": {}},
                  "serverInfo": {"name": "agent-slack", "version": "1"}}
    elif method == "server/discover":
        # MCP 2026-07-28 uses a stateless discovery exchange instead of the
        # legacy initialize handshake. OpenAI Secure MCP Tunnel/ChatGPT sends
        # this probe before tools/list, so return the complete DiscoverResult
        # shape required by that protocol revision.
        result = {
            "resultType": "complete",
            "supportedVersions": ["2026-07-28", "2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"],
            "capabilities": {"tools": {}, "resources": {}},
            "_meta": {"io.modelcontextprotocol/serverInfo": {"name": "agent-slack", "version": "1"}},
            "instructions": ("AgentSlack provides project-scoped files, memory, status, and durable tasks. "
                             "Project tools require workspace_key. Owner-enabled host-session tools do not."),
            "ttlMs": 0,
            "cacheScope": "private",
        }
    elif method == "tools/list":
        result = {"tools": _tool_definitions(adapter.remote_host_sessions_enabled()), "ttlMs": 0, "cacheScope": "private"}
    elif method == "tools/call":
        params = request.get("params") or {}
        tool_name = str(params.get("name") or "")
        arguments = dict(params.get("arguments") or {})
        if tool_name not in {"create_task", "run_project_skill", *_HOST_REMOTE_TOOLS}:
            arguments.pop("session_id", None)
        try:
            value = adapter.call(tool_name, arguments, meta=params.get("_meta") if isinstance(params.get("_meta"), dict) else None)
        except Exception as exc:
            return {"jsonrpc": "2.0", "id": request.get("id"),
                    "error": {"code": -32000, "message": str(exc)}}
        if tool_name == "get_task_artifact":
            result = {
                "content": [
                    {"type": "resource", "resource": value},
                    {"type": "resource_link", "uri": value["uri"], "name": value["name"],
                     "mimeType": value["mimeType"], "size": value["size"]},
                ],
                "structuredContent": {
                    "name": value.get("name"),
                    "size": value.get("size"),
                    "mimeType": value.get("mimeType"),
                    "uri": value.get("uri"),
                },
            }
        elif tool_name == "download_task_artifact":
            result = {
                "content": AgentSlackMCP._artifact_content(value),
                "structuredContent": {key: value[key] for key in ("file_uri", "uri", "name", "mimeType", "size")},
            }
        else:
            result = {"content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}]}
    elif method == "resources/read":
        uri = str((request.get("params") or {}).get("uri") or "")
        resource = adapter.read_resource(uri)
        result = {"contents": [{"uri": resource["uri"], "mimeType": resource["mimeType"],
                                 "blob": resource["blob"]}]}
    else:
        return {"jsonrpc": "2.0", "id": request.get("id"),
                "error": {"code": -32601, "message": f"Method not found: {method}"}}
    return {"jsonrpc": "2.0", "id": request.get("id"), "result": result}


def main() -> None:
    parser = argparse.ArgumentParser(description="AgentSlack project-scoped MCP server")
    parser.add_argument("--data-root", required=True)
    parser.add_argument("--app-root", default=str(Path(__file__).resolve().parent.parent))
    args = parser.parse_args()
    manager = AgentServerManager(Path(args.app_root), Path(args.data_root))
    serve_stdio(AgentSlackMCP(manager))


if __name__ == "__main__":
    main()
