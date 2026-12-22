from __future__ import annotations

import json
import mimetypes
import os
import re
import secrets
import select
import socket
import sys
import time
import threading
from concurrent.futures import Future
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse
from uuid import uuid4

from .realtime.protocol import ConnectionClosed, WebSocketConnection, handshake_response
from .realtime.session import VoiceSession
from .mcp_server import AgentSlackMCP, handle_jsonrpc, get_host_remote_setting, set_host_remote_setting
from .auth import AuthStore, REMEMBER_SECONDS
from .app import UploadStore, SteerUnavailable
from .servers import AgentServerManager
from .host_sessions import (
    _final_fingerprint, _session_files, _summary, get_host_session, get_host_subagent, is_subagent_session, host_session_resume_status,
    list_host_sessions, start_host_session_resume, cancel_host_session_resume,
)
from . import push as web_push
from . import permissions
from .host_sessions import HostSessionWatcher, claim_host_session_notification
from .titles import TitleStore, clean_user_title


API_VERSION = "1"
# A JSON-RPC request for the MCP endpoint is a few kilobytes; a memory write is at most 200 KB plus overhead.
MAX_MCP_BODY_BYTES = 5_000_000

# mimetypes.guess_type() doesn't know these on many platforms (notably .glb/.gltf,
# never registered in the stdlib db) - without this fallback, _serve_file() sends
# them as "text/html", which breaks <model-viewer>/<audio> entirely.
EXTENSION_CONTENT_TYPES = {
    ".glb": "model/gltf-binary", ".gltf": "model/gltf+json",
    ".obj": "model/obj", ".blend": "model/blender",
    ".mp3": "audio/mpeg", ".wav": "audio/wav", ".m4a": "audio/mp4", ".ogg": "audio/ogg",
    ".mid": "audio/midi", ".midi": "audio/midi",
    ".webm": "video/webm", ".mov": "video/quicktime",
    ".md": "text/markdown", ".markdown": "text/markdown", ".json": "application/json",
    ".yml": "text/yaml", ".yaml": "text/yaml", ".tex": "text/x-tex", ".latex": "text/x-tex",
    ".pdf": "application/pdf", ".stl": "model/stl", ".usdz": "model/vnd.usdz+zip",
    ".dae": "model/vnd.collada+xml", ".ply": "model/ply", ".scn": "model/x-scenekit",
}


def _guess_content_type(file_path: Path) -> str | None:
    mime, _enc = mimetypes.guess_type(str(file_path))
    return mime or EXTENSION_CONTENT_TYPES.get(file_path.suffix.lower())


def _no_server_payload() -> dict:
    return {
        "error": "No agent server is configured",
        "code": "server_not_configured",
        "setup": {
            "method": "POST",
            "endpoint": "/api/v1/servers",
            "required_fields": ["project_root"],
        },
    }


def _api_document() -> dict:
    return {
        "service": "agent-slack",
        "api_version": API_VERSION,
        "status": "ready",
        "base_path": "/api/v1",
        "openapi_url": "/api/v1/openapi.json",
        "server_selection": {
            "header": "X-Agent-Slack-Server",
            "description": "Optional server ID; otherwise the active server is used.",
        },
        "streaming": {
            "content_type": "application/x-ndjson",
            "endpoint": "/api/v1/chats/{chat_id}/run-stream",
        },
    }


def _openapi_document() -> dict:
    paths = {
        "/auth/status": {"get": {"summary": "Return whether the account password has been configured"}},
        "/auth/login": {"post": {"summary": "Sign in to the web UI or enroll an iOS device"}},
        "/auth/verify": {"get": {"summary": "Validate the current browser or device credential"}},
        "/auth/password": {"post": {"summary": "Change the account password"}},
        "/auth/revoke-devices": {"post": {"summary": "Sign out browsers and iOS devices"}},
        "/health": {"get": {"summary": "Service health and active agent system"}},
        "/servers": {
            "get": {"summary": "List registered agent systems"},
            "post": {"summary": "Register an agent-system folder"},
        },
        "/servers/{server_id}/activate": {"post": {"summary": "Activate an agent system"}},
        "/agents": {"get": {"summary": "List agents in the selected system"}},
        "/agents/discover": {"post": {"summary": "Refresh agent discovery"}},
        "/chats": {
            "get": {"summary": "List chats"},
            "post": {"summary": "Create a direct or group chat"},
        },
        "/chats/{chat_id}": {
            "get": {"summary": "Get a chat and its messages"},
            "delete": {"summary": "Delete a chat and its stored messages"},
        },
        "/chats/{chat_id}/messages": {"post": {"summary": "Post a user message"}},
        "/uploads": {
            "post": {
                "summary": "Upload one file for a later chat message",
                "description": "Raw request body with a percent-encoded X-Agent-Slack-Filename header.",
            }
        },
        "/uploads/{attachment_id}": {"get": {"summary": "Preview or download an uploaded file"}},
        "/voice/capabilities": {"get": {"summary": "Return local voice channel capabilities"}},
        "/voice/utterances": {"post": {"summary": "Submit a committed utterance through the shared agent"}},
        "/voice/transcribe": {"post": {"summary": "Transcribe audio using backend-local whisper.cpp"}},
        "/voice/synthesize": {"post": {"summary": "Synthesize speech using backend-local TTS"}},
        "/voice/sessions": {"post": {"summary": "Create an isolated voice conversation session"}},
        "/voice/turns": {"post": {"summary": "Process one conversational voice turn with backend ASR/TTS"}},
        "/chats/{chat_id}/questions/{question_id}/answer": {
            "post": {"summary": "Answer an agent-authored dynamic choice question"},
        },
        "/chats/{chat_id}/ui-actions": {
            "post": {"summary": "Request a catalog-registered, chat-scoped Agent UI action and stream its events"},
        },
        "/chats/{chat_id}/run-stream": {
            "post": {
                "summary": "Run agents and stream NDJSON events",
                "responses": {"200": {"description": "NDJSON event stream"}},
            }
        },
        "/runs/active": {
            "get": {"summary": "List active runs and tasks for reconnecting clients"},
        },
        "/runs/{run_id}/cancel": {
            "post": {"summary": "Stop an active agent-system run"},
        },
        "/runs/{run_id}/tasks/{task_id}/cancel": {
            "post": {"summary": "Stop one native task without stopping sibling tasks"},
        },
        "/chats/{chat_id}/meeting": {"post": {"summary": "Run a manual agent meeting"}},
        "/chats/{chat_id}/auto-meeting": {"post": {"summary": "Run an architecture-routed meeting"}},
        "/chat/sessions": {
            "get": {"summary": "List Chat mode sessions"},
            "post": {"summary": "Create a Chat mode session (read-only, no agent execution)"},
        },
        "/chat/sessions/{id}": {"get": {"summary": "Get a Chat mode session and its messages"}},
        "/chat/sessions/{id}/messages": {"post": {"summary": "Send a Chat mode message and stream NDJSON events"}},
        "/chat/sessions/{id}/cancel": {"post": {"summary": "Cancel a Chat mode response by response_id"}},
        "/chat/index/status": {"get": {"summary": "Local retrieval index status for the active server"}},
        "/chat/index/build": {"post": {"summary": "(Re)build the local retrieval index for the active server"}},
        "/chat/voice": {
            "get": {"summary": "Full-duplex Chat mode voice session (WebSocket upgrade)"},
        },
    }
    return {
        "openapi": "3.1.0",
        "info": {"title": "Agent Slack API", "version": API_VERSION},
        "servers": [{"url": "/api/v1"}],
        "components": {
            "parameters": {
                "AgentServer": {
                    "name": "X-Agent-Slack-Server",
                    "in": "header",
                    "required": False,
                    "schema": {"type": "string"},
                }
            }
        },
        "paths": paths,
    }


def _project_manifest_path(project_root: Path) -> Path:
    return next(
        (project_root / name for name in (".agent-slack.json", "agent-slack.json") if (project_root / name).is_file()),
        project_root / ".agent-slack.json",
    )


def _read_project_manifest(project_root: Path) -> dict:
    path = _project_manifest_path(project_root)
    if not path.exists():
        return {"schema_version": 2}
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("manifest root must be an object")
    return payload


def _write_project_manifest(project_root: Path, payload: dict) -> None:
    path = _project_manifest_path(project_root)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    temporary.replace(path)


def _versioned_path(path: str) -> str:
    if path == "/api/v1":
        return "/api"
    if path.startswith("/api/v1/"):
        return "/api/" + path.removeprefix("/api/v1/")
    return path


def _base_path() -> str:
    configured = os.getenv("AGENT_SLACK_BASE_PATH", "/agent_slack").strip()
    if not configured:
        return ""
    normalized = configured.strip("/")
    return "/" + normalized if normalized else ""


def _safe_forwarded_prefix(value: str) -> str | None:
    value = value.strip()
    if not re.fullmatch(r"/[A-Za-z0-9._~/-]*", value) or ".." in value or "//" in value:
        return None
    return value.rstrip("/") or "/"


class _Handler(BaseHTTPRequestHandler):
    manager: AgentServerManager
    auth: AuthStore
    desktop_secret: str | None = None

    def _prepare_path(self):
        parsed = urlparse(self.path)
        prefix = _base_path()
        self._request_had_base_path = bool(prefix and (parsed.path == prefix or parsed.path.startswith(prefix + "/")))
        self._cookie_path = prefix if self._request_had_base_path else (
            _safe_forwarded_prefix(self.headers.get("X-Forwarded-Prefix", "")) or "/"
        )
        if self._request_had_base_path and parsed.path == prefix:
            self.send_response(HTTPStatus.PERMANENT_REDIRECT)
            self.send_header("Location", prefix + "/" + ("?" + parsed.query if parsed.query else ""))
            self.send_header("Content-Length", "0")
            self.end_headers()
            return None, None
        path = parsed.path[len(prefix):] if self._request_had_base_path else parsed.path
        return parsed, path

    def _session_cookie(self, token: str, max_age: int) -> str:
        secure = "; Secure" if self.headers.get("X-Forwarded-Proto", "").lower() == "https" else ""
        return f"agent_slack_session={token}; HttpOnly; SameSite=Strict; Path={self._cookie_path}; Max-Age={max_age}{secure}"

    def do_GET(self) -> None:  # noqa: N802
        started = time.monotonic()
        outcome = "error"
        self._read_route = "other"
        try:
            self._serve_get()
            outcome = "complete"
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
            outcome = "disconnected"
        finally:
            elapsed = time.monotonic() - started
            if elapsed >= 1 or outcome != "complete":
                stamp = time.strftime("%Y-%m-%dT%H:%M:%S%z")
                print(f"{stamp} [performance] GET {self._read_route} {outcome} {elapsed:.3f}s",
                      file=sys.stderr, flush=True)

    def _serve_get(self):
        parsed, path = self._prepare_path()
        if parsed is None:
            return
        path = _versioned_path(path)
        if path.startswith("/api/"):
            # Never log query parameters, names, session IDs, or arbitrary paths.
            category = path.split("/")[2]
            if category in {"health", "auth", "servers", "host-sessions", "permissions", "agents", "chats", "runs"}:
                self._read_route = "/api/" + category + ("/*" if path.count("/") > 2 else "")
        if path == "/api/auth/verify":
            if not self._request_authorized():
                return self._json({"error": "Authentication required"}, status=401)
            return self._json({"ok": True})
        if path == "/api/auth/status":
            result = {**self.auth.status(), "authenticated": self._request_authorized()}
            if self._is_desktop_request() and not result["password_set"]:
                result["setup_token"] = self.auth.data.get("setup_token")
            return self._json(result)
        if path.startswith("/api/") and not path.startswith("/api/auth/") and not self._request_authorized():
            return self._json({"error": "Authentication required", "code": "authentication_required"}, status=401)
        if path == "/api/runners":
            try:
                options = self._active_app().runner_options()
            except LookupError:
                from .runners import list_runners
                options = list_runners()
            return self._json({**options, "native_session_models": True})
        if path == "/api/host-remote":
            return self._json(get_host_remote_setting(self.manager))
        if path == "/api/permissions":
            return self._json({"permissions": permissions.store.list()})
        if path == "/api/push/config":
            return self._json(web_push.config(self.manager.data_root))
        if path == "/mcp":
            # MCP is stateless Streamable HTTP here and accepts JSON-RPC over
            # POST. Do not let discovery receive the web UI with a 200 response.
            self.send_response(HTTPStatus.METHOD_NOT_ALLOWED)
            self.send_header("Allow", "POST")
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path == "/api/chat/voice" and self.headers.get("Upgrade", "").lower() == "websocket":
            return self._handle_voice_websocket()
        if path == "/api":
            return self._json(_api_document())
        if path == "/api/openapi.json":
            return self._json(_openapi_document())
        if path == "/api/health":
            requested_server_id = self.headers.get("X-Agent-Slack-Server", "").strip()
            servers = self.manager.list_servers(background=True)
            target_id = requested_server_id or self.manager.active_server_id
            active = next((item for item in servers if item["server_id"] == target_id), None)
            if requested_server_id and not active:
                return self._json({"error": "Server not found"}, status=404)
            try:
                architecture = self._active_app().architecture_summary() if active and active["available"] else None
            except (OSError, ValueError) as exc:
                architecture = None
                if active and (isinstance(exc, FileNotFoundError) or str(exc).startswith("Agent system folder is unavailable:")):
                    active.update(available=False, availability_pending=False)
            return self._json(
                {
                    "ok": True,
                    "workspace": active["name"] if active else None,
                    "active_server_id": self.manager.active_server_id,
                    "servers": servers,
                    "architecture": architecture,
                    "generative_ui": os.getenv("AGENT_SLACK_GENERATIVE_UI", "1").strip().lower() not in {"0", "false", "off"},
                }
            )
        if path == "/api/servers":
            return self._json(
                {
                    "servers": self.manager.list_servers(background=True),
                    "active_server_id": self.manager.active_server_id,
                }
            )
        match = re.fullmatch(r"/api/servers/([^/]+)/logo", path)
        if match:
            try:
                logo_path = self.manager.logo_path(match.group(1))
            except KeyError:
                return self._json({"error": "server not found"}, status=404)
            if logo_path is None:
                return self._json({"error": "server logo not found"}, status=404)
            return self._serve_file(logo_path)
        match = re.fullmatch(r"/api/uploads/([0-9a-f]{32})", path)
        if match:
            try:
                upload = self._upload_store().get_upload_path(match.group(1))
            except (LookupError, ValueError):
                upload = None
            if upload is None:
                return self._json({"error": "attachment not found"}, status=404)
            file_path, metadata = upload
            return self._serve_file(
                file_path, filename=metadata.get("filename"), inline=True,
                content_type=metadata.get("content_type"),
            )
        match = re.fullmatch(r"/api/artifacts/([0-9a-f]{32})", path)
        if match:
            artifact = self._active_app().get_artifact_path(match.group(1))
            if artifact is None:
                return self._json({"error": "artifact not found"}, status=404)
            file_path, metadata = artifact
            return self._serve_file(
                file_path, filename=metadata.get("filename"), inline=True,
                content_type=metadata.get("content_type"),
            )
        match = re.fullmatch(r"/api/voice/speech/([0-9a-f]{32})", path)
        if match:
            speech_path = self._active_app().speech_path(match.group(1))
            if speech_path is None:
                return self._json({"error": "speech not found"}, status=404)
            return self._serve_file(speech_path, filename="response.wav", inline=True)
        if path == "/api/files":
            raw_path = (parse_qs(parsed.query).get("path") or [""])[0]
            file_path = self._active_app().resolve_workspace_file(raw_path)
            if file_path is None:
                return self._json({"error": "file not found"}, status=404)
            return self._serve_file(file_path, filename=file_path.name, inline=True)
        if not path.startswith("/api/"):
            return self._serve_static(path)
        if path == "/api/host-sessions/options":
            from .session_options import options
            try:
                return self._json(options(self.manager, parse_qs(parsed.query).get("q", [""])[0]))
            except ValueError as exc:
                return self._json({"error": str(exc)}, status=400)
        if path == "/api/host-sessions":
            try:
                sessions = getattr(self.server, "host_session_snapshot", list_host_sessions)()
            except TimeoutError:
                return self._json({"error": "Session scan still running"}, status=503)
            return self._json({"sessions": TitleStore(self.manager.data_root).apply(sessions)})
        match = re.fullmatch(r"/api/host-sessions/([^/]+)/subagents/([^/]+)", path)
        if match:
            session = get_host_subagent(match.group(1), match.group(2))
            return self._json(session or {"error": "subagent not found"}, status=200 if session else 404)
        match = re.fullmatch(r"/api/host-sessions/([^/]+)/resume", path)
        if match:
            try:
                after = int((parse_qs(parsed.query).get("after") or ["-1"])[0])
            except ValueError:
                return self._json({"error": "after must be an integer"}, status=400)
            request_id = parse_qs(parsed.query).get("request_id", [""])[0]
            if request_id:
                return self._json(host_session_resume_status(match.group(1), after, request_id))
            return self._json(host_session_resume_status(match.group(1), after))
        match = re.fullmatch(r"/api/host-sessions/([^/]+)", path)
        if match:
            session = get_host_session(match.group(1))
            if session:
                TitleStore(self.manager.data_root).apply([session])
            return self._json(session or {"error": "host session not found"}, status=200 if session else 404)
        if path.startswith("/api/") and self.manager.active_server_id is None:
            if path == "/api/agents":
                return self._json({"agents": []})
            if path == "/api/chats":
                return self._json({"chats": []})
            return self._json(_no_server_payload(), status=409)
        try:
            app = self._active_app()
        except KeyError as exc:
            return self._json({"error": str(exc).strip("'")}, status=404)
        except (LookupError, ValueError) as exc:
            return self._json({"error": str(exc)}, status=409)
        if path == "/api/channel-settings":
            try:
                manifest = _read_project_manifest(app.project_root)
            except (OSError, json.JSONDecodeError, ValueError) as exc:
                return self._json({"error": f"Could not read agent system settings: {exc}"}, status=500)
            connectors = manifest.get("connectors", {})
            slack = connectors.get("slack", {}) if isinstance(connectors, dict) else {}
            return self._json({"enabled": bool(slack.get("enabled", True)), "channel_id": str(slack.get("channel_id") or "")})
        if path == "/api/agents":
            return self._json({"agents": app.list_agents()})
        if path == "/api/chats":
            return self._json({"chats": app.list_chats()})
        if path == "/api/runs/active":
            chat_id = (parse_qs(parsed.query).get("chat_id") or [None])[0]
            return self._json({"runs": app.list_active_runs(chat_id)})
        if path == "/api/voice/capabilities":
            return self._json(app.voice_capabilities())
        if path == "/api/chat/sessions":
            return self._json({"sessions": [session.to_dict() for session in app.chat_engine.list_sessions()]})
        if path == "/api/chat/index/status":
            return self._json(app.retrieval.status())
        match = re.fullmatch(r"/api/chat/sessions/([^/]+)", path)
        if match:
            session = app.chat_engine.get_session(match.group(1))
            if session is None:
                return self._json({"error": "chat session not found"}, status=404)
            return self._json(session.to_dict())
        match = re.fullmatch(r"/api/chats/([^/]+)", path)
        if match:
            chat = app.get_chat(match.group(1))
            if chat is None:
                return self._json({"error": "chat not found"}, status=404)
            return self._json(chat)
        return self._serve_static(path)

    def do_POST(self) -> None:  # noqa: N802
        parsed, path = self._prepare_path()
        if parsed is None:
            return
        path = _versioned_path(path)
        if path in {"/api/hooks/permission", "/api/hooks/permission-done"}:
            if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
                return self._json({"error": "Content-Length required for hook ingress"}, status=411)
            try:
                length = int(self.headers.get("Content-Length", "0") or 0)
            except ValueError:
                return self._json({"error": "Invalid Content-Length"}, status=400)
            if length < 0 or length > 65_536:
                self.close_connection = True
                return self._json({"error": "Hook request exceeds 64 KB"}, status=413)
            token_path = self.manager.data_root / "hook-token"
            token_path.parent.mkdir(parents=True, exist_ok=True)
            try:
                fd = os.open(token_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                fd = None
            if fd is not None:
                with os.fdopen(fd, "w") as token_file:
                    token_file.write(secrets.token_urlsafe(32))
            try:
                expected = token_path.read_text(encoding="utf-8").strip()
            except OSError:
                return self._json({"error": "Hook token unavailable"}, status=500)
            supplied = self.headers.get("X-Agent-Slack-Hook-Token", "")
            if not expected or not supplied or not secrets.compare_digest(expected, supplied):
                return self._json({"error": "Hook token required"}, status=401)
            payload = self._read_json_body()
            if path.endswith("-done"):
                # PostToolUse: the tool ran, so whatever was waiting on a person for it was answered elsewhere (the terminal).
                count = permissions.store.finish(payload if isinstance(payload, dict) else {})
                return self._json({"ok": True, "closed": count})
            source = str(payload.pop("source", "")) if isinstance(payload, dict) else ""
            if source not in {"claude", "codex"}:
                return self._json({"error": "source must be claude or codex"}, status=400)
            record = permissions.store.create(payload, source)
            summary = f"{record['tool_name']}: Permission requested"
            web_push.notify_run_finished(self.manager.data_root, title="Permission needed", body=summary, deep_link=f"#permission={record['request_id']}")
            query = parse_qs(parsed.query)
            cap = 540.0 if record["tool_name"] in permissions.INTERACTIVE_TOOLS else 110.0
            try: wait = min(cap, max(0.0, float((query.get("wait") or [100])[0])))
            except ValueError: wait = 100.0
            deadline = time.monotonic() + wait
            while time.monotonic() < deadline:
                if permissions.store.wait(record["request_id"], min(0.5, max(0.0, deadline - time.monotonic()))).get("decision") != "none":
                    break
                if not permissions.store.is_pending(record["request_id"]):
                    break  # answered in the terminal, cancelled or expired: stop holding the hook
                if self._client_disconnected():
                    permissions.store.cancel(record["request_id"])
                    return
            return self._json(permissions.store.wait(record["request_id"], 0))
        match = re.fullmatch(r"/api/permissions/([^/]+)/decision", path)
        if match:
            # Approving a tool call is security-critical: require the normal login before anything else.
            if not self._request_authorized():
                return self._json({"error": "Authentication required", "code": "authentication_required"}, status=401)
            payload = self._read_json_body()
            decision = str(payload.get("decision") or "")
            if decision not in {"allow", "deny"}:
                return self._json({"error": "decision must be allow or deny"}, status=400)
            status, result = permissions.store.decide(match.group(1), decision, str(payload.get("reason") or ""), payload.get("answers"), str(payload.get("mode") or ""))
            return self._json(result, status=status)
        if path == "/api/auth/setup":
            payload = self._read_json_body()
            if not self._is_desktop_request():
                return self._json({"error": "Set the password from the macOS app"}, status=403)
            try:
                created = self.auth.setup(str(payload.get("password") or ""), str(payload.get("setup_token") or ""))
            except ValueError as exc:
                return self._json({"error": str(exc)}, status=400)
            return self._json({"ok": created}, status=200 if created else 403)
        if path == "/api/auth/login":
            payload = self._read_json_body()
            device_name = str(payload.get("device_name") or "").strip() or None
            try:
                remember = payload.get("remember") is True
                token, is_device = self.auth.login(str(payload.get("password") or ""), device_name, remember=remember)
            except PermissionError as exc:
                return self._json({"error": str(exc)}, status=401)
            if is_device:
                return self._json({"token": token, "device": True})
            return self._json({"ok": True}, headers={"Set-Cookie": self._session_cookie(token, REMEMBER_SECONDS if remember else 1209600)})
        if path == "/api/auth/logout":
            cookie = self._cookie_token()
            self.auth.logout(cookie)
            return self._json({"ok": True}, headers={"Set-Cookie": self._session_cookie("", 0)})
        if path == "/api/auth/password":
            if not self._request_authorized():
                return self._json({"error": "Authentication required"}, status=401)
            payload = self._read_json_body()
            try:
                self.auth.change_password(str(payload.get("current_password") or ""), str(payload.get("new_password") or ""))
            except PermissionError as exc:
                return self._json({"error": str(exc)}, status=401)
            except ValueError as exc:
                return self._json({"error": str(exc)}, status=400)
            return self._json({"ok": True})
        if path == "/api/auth/revoke-devices":
            if not self._request_authorized():
                return self._json({"error": "Authentication required"}, status=401)
            return self._json({"revoked": self.auth.revoke_devices()})
        if path.startswith("/api/") and not path.startswith("/api/auth/") and not self._request_authorized():
            return self._json({"error": "Authentication required", "code": "authentication_required"}, status=401)
        if path == "/api/host-remote":
            payload = self._read_json_body()
            if not isinstance(payload, dict) or not isinstance(payload.get("enabled"), bool):
                return self._json({"error": "enabled must be a boolean"}, status=400)
            current = get_host_remote_setting(self.manager)
            if current["forced_off"] and payload["enabled"]:
                result = current
                return self._json({"error": "Remote host sessions are disabled by AGENT_SLACK_REMOTE_HOST_SESSIONS=0", **result}, status=409)
            return self._json(set_host_remote_setting(self.manager, payload["enabled"]))
        if path in {"/api/push/subscribe", "/api/push/unsubscribe", "/api/push/test"}:
            try:
                push_body_length = int(self.headers.get("Content-Length", "0") or 0)
            except ValueError:
                return self._json({"error": "Invalid Content-Length"}, status=400)
            if push_body_length > 16_384:
                self.close_connection = True
                return self._json({"error": "Push request exceeds 16 KB"}, status=413)
            payload = self._read_json_body()
            if not isinstance(payload, dict):
                return self._json({"error": "Push request must be a JSON object"}, status=400)
            try:
                if path == "/api/push/subscribe":
                    request_origin = self.headers.get("Origin", "")
                    forwarded_host = self.headers.get("X-Forwarded-Host", "").split(",", 1)[0].strip()
                    forwarded_proto = self.headers.get("X-Forwarded-Proto", "").split(",", 1)[0].strip()
                    host = forwarded_host or self.headers.get("Host", "")
                    proto = forwarded_proto or (urlparse(request_origin).scheme if request_origin else "http")
                    # Browsers always send Origin on a same-origin POST; proxies (Caddy) rewrite Host and
                    # X-Forwarded-Proto, so prefer Origin and fall back to the forwarded headers.
                    origin = request_origin or (f"{proto}://{host}" if host else "")
                    result = web_push.subscribe(
                        self.manager.data_root, payload.get("subscription"), str(payload.get("base_url") or ""),
                        origin, str(payload.get("label") or ""), self.headers.get("User-Agent", ""),
                    )
                elif path == "/api/push/unsubscribe":
                    result = web_push.unsubscribe(self.manager.data_root, str(payload.get("endpoint") or ""))
                else:
                    web_push.send_test(self.manager.data_root)
                    result = {"ok": True}
                return self._json(result)
            except ValueError as exc:
                return self._json({"error": str(exc)}, status=400)
            except RuntimeError as exc:
                return self._json({"error": str(exc)}, status=503)
        if path == "/mcp":
            try:
                declared = int(self.headers.get("Content-Length", "0") or 0)
            except ValueError:
                declared = 0
            if declared > MAX_MCP_BODY_BYTES:
                self.close_connection = True  # the oversized body is never read
                return self._json({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Request too large"}}, status=413)
            try:
                request = self._read_json_body()
                if not request and declared > 0:
                    # `_read_json_body` turns an unparseable body into {}, which would look like a notification and get a silent 202.
                    return self._json({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}, status=400)
                response = handle_jsonrpc(AgentSlackMCP(self.manager, enable_remote_host_sessions=True), request)
            except Exception as exc:
                response = {"jsonrpc": "2.0", "id": request.get("id") if isinstance(request, dict) else None,
                            "error": {"code": -32000, "message": str(exc)}}
            if response is None:
                self.send_response(HTTPStatus.ACCEPTED)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            return self._json(response)
        if path == "/api/host-sessions":
            from .session_options import start
            payload = self._read_json_body()
            try:
                return self._json(start(self.manager, str(payload.get("directory") or ""),
                                        str(payload.get("provider") or ""), str(payload.get("model") or ""),
                                        str(payload.get("body") or ""), str(payload.get("request_id") or "")))
            except (OSError, ValueError) as exc:
                return self._json({"error": str(exc)}, status=400)
        match = re.fullmatch(r"/api/host-sessions/([^/]+)/answer", path)
        if match:
            if not self._request_authorized():
                return self._json({"error": "Authentication required"}, status=401)
            from .host_answers import answer_question
            payload = self._read_json_body()
            try:
                return self._json(answer_question(match.group(1), payload.get("question_id"), payload.get("answers")))
            except ValueError as exc:
                return self._json({"error": str(exc)}, status=409)
        match = re.fullmatch(r"/api/host-sessions/([^/]+)/resume/cancel", path)
        if match:
            try:
                return self._json(cancel_host_session_resume(match.group(1)))
            except LookupError as exc:
                return self._json({"error": str(exc)}, status=404)
        match = re.fullmatch(r"/api/host-sessions/([^/]+)/(resume|steer)", path)
        if match:
            payload = self._read_json_body()
            try:
                session_id = match.group(1)
                if is_subagent_session(session_id):
                    return self._json({"error": "Sub-agent sessions are read-only"}, status=400)
                body = str(payload.get("body") or "")
                ids = payload.get("attachment_ids", [])
                if not isinstance(ids, list) or any(not isinstance(i, str) or not i.strip() for i in ids):
                    raise ValueError("attachment_ids must be a list of upload IDs")
                if ids:
                    uploads = UploadStore(self.manager.data_root / "host").resolve_uploads(ids)
                    paths = "\n".join(f"- {upload['path']}" for upload in uploads)
                    body = f"{body.strip()}\n\nAttached files:\n{paths}".strip()

                if match.group(2) == "steer":
                    from .host_sessions import steer_host_session
                    from .live_codex import Unavailable
                    if payload.get("model") or payload.get("permission_mode"):
                        raise ValueError("Model and permission changes require a separate turn")
                    try:
                        return self._json(steer_host_session(session_id, body, str(payload.get("request_id") or ""),
                                                             promote=payload.get("promote") is True))
                    except Unavailable as exc:
                        return self._json({"error": str(exc), "code": "steer_unavailable"}, status=409)

                def push_resume_finished(result):
                    from .push import notify_run_finished
                    failed = result.get("status") == "failed"
                    fingerprint = ""
                    session = {}
                    for transcript, backend in _session_files():
                        if (host := _summary(transcript, backend)) and host.get("session_id") == session_id:
                            session = host
                            fingerprint = _final_fingerprint(transcript, backend)
                            break
                    if not fingerprint or claim_host_session_notification(self.manager.data_root, session_id, fingerprint):
                        notify_run_finished(
                            self.manager.data_root,
                            title=str(session.get("title") or session.get("backend") or "Host session"),
                            body=(f"Run failed: {result.get('error') or 'Host session resume failed'}" if failed else str(result.get("reply") or "Host session resumed")),
                            failed=failed,
                            deep_link=f"#host={result.get('session_id') or session_id}",
                        )
                return self._json(start_host_session_resume(session_id, body,
                                                            push_resume_finished, str(payload.get("request_id") or "") or None,
                                                            **({"model": str(payload["model"])} if payload.get("model") else {}),
                                                            **({"permission_mode": payload["permission_mode"]} if "permission_mode" in payload else {}),
                                                            **({"defer_until_idle": True} if payload.get("defer_until_idle") is True else {}),
                                                            **({"queue_if_busy": True} if payload.get("queue_if_busy") is True else {})))
            except KeyError as exc:
                return self._json({"error": str(exc).strip("'"), "code": "host_session_not_found"}, status=404)
            except ValueError as exc:
                return self._json({"error": str(exc)}, status=400)
        if path == "/api/servers":
            payload = self._read_json_body()
            project_root = str(payload.get("project_root") or "").strip()
            if not project_root:
                return self._json({"error": "project_root is required"}, status=400)
            try:
                server = self.manager.add_server(
                Path(project_root),
                name=str(payload.get("name") or "") or None,
                logo_path=(Path(str(payload["logo_path"])) if payload.get("logo_path") else None),
                runner=(str(payload["runner"]) if "runner" in payload else None),
                model=(str(payload["model"]) if "model" in payload else None),
                )
            except ValueError as exc:
                return self._json({"error": str(exc)}, status=400)
            return self._json(server, status=201)
        match = re.fullmatch(r"/api/servers/([^/]+)/activate", path)
        if match:
            try:
                server = self.manager.activate(match.group(1))
            except KeyError as exc:
                return self._json({"error": str(exc)}, status=404)
            except ValueError as exc:
                return self._json({"error": str(exc)}, status=400)
            return self._json(server)
        if path.startswith("/api/") and path != "/api/uploads" and self.manager.active_server_id is None:
            return self._json(_no_server_payload(), status=409)
        try:
            app = self._upload_store() if path == "/api/uploads" else self._active_app()
        except KeyError as exc:
            return self._json({"error": str(exc).strip("'")}, status=404)
        except (LookupError, ValueError) as exc:
            return self._json({"error": str(exc)}, status=409)
        if path == "/api/channel-settings":
            settings = self._read_json_body()
            enabled = settings.get("enabled")
            channel_id = str(settings.get("channel_id") or "").strip()
            if not isinstance(enabled, bool):
                return self._json({"error": "enabled must be a boolean"}, status=400)
            if enabled and not re.fullmatch(r"[CG][A-Z0-9]+", channel_id):
                return self._json({"error": "Enter a valid Slack channel ID, such as C0123456789"}, status=400)
            try:
                manifest = _read_project_manifest(app.project_root)
                connectors = manifest.setdefault("connectors", {})
                if not isinstance(connectors, dict):
                    return self._json({"error": "connectors must be an object in the agent system manifest"}, status=400)
                connectors["slack"] = {"enabled": enabled, "channel_id": channel_id}
                _write_project_manifest(app.project_root, manifest)
            except (OSError, json.JSONDecodeError, ValueError) as exc:
                return self._json({"error": f"Could not save channel settings: {exc}"}, status=500)
            return self._json({"enabled": enabled, "channel_id": channel_id})
        match = re.fullmatch(r"/api/chats/([^/]+)/ui-actions", path)
        if match:
            if os.getenv("AGENT_SLACK_GENERATIVE_UI", "1").strip().lower() in {"0", "false", "off"}:
                return self._json({"error": "Generative UI is disabled"}, status=404)
            try:
                body_length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                return self._json({"error": "Invalid Content-Length"}, status=400)
            if self.headers.get("Transfer-Encoding") or body_length <= 0 or body_length > 32_768:
                return self._json({"error": "UI action payload must be between 1 and 32768 bytes"}, status=413)
            origin = self.headers.get("Origin", "")
            host = self.headers.get("Host", "")
            if self.headers.get("X-Agent-Slack-UI-Action") != "1" or not origin or urlparse(origin).netloc != host:
                return self._json({"error": "UI action request must come from the same AgentSlack origin"}, status=403)
            payload = self._read_json_body()
            try:
                events = app.stream_ui_action(
                    match.group(1),
                    str(payload.get("message_id") or ""),
                    str(payload.get("actionId") or ""),
                    str(payload.get("node_id") or ""),
                    payload.get("args") or {},
                    str(payload.get("idempotency_key") or self.headers.get("Idempotency-Key") or ""),
                )
            except (KeyError, ValueError) as exc:
                return self._json({"error": str(exc).strip("'")}, status=400)
            return self._ndjson(events)
        if path == "/api/uploads":
            filename = unquote(self.headers.get("X-Agent-Slack-Filename", "")).strip()
            if not filename:
                return self._json({"error": "X-Agent-Slack-Filename is required"}, status=400)
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                return self._json({"error": "Invalid Content-Length"}, status=400)
            if length <= 0:
                return self._json({"error": "Upload is empty"}, status=400)
            if length > app.MAX_UPLOAD_BYTES:
                return self._json({"error": "Upload exceeds the 50 MB limit"}, status=413)
            try:
                upload = app.store_upload(
                    filename,
                    self.headers.get("Content-Type", "application/octet-stream"),
                    self.rfile.read(length),
                )
            except ValueError as exc:
                return self._json({"error": str(exc)}, status=400)
            return self._json(upload, status=201)
        if path == "/api/voice/transcribe":
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                return self._json({"error": "Invalid Content-Length"}, status=400)
            if length <= 0 or length > app.MAX_UPLOAD_BYTES:
                return self._json({"error": "Audio must be between 1 byte and 50 MB"}, status=413)
            try:
                text = app.voice.transcribe(
                    self.rfile.read(length),
                    Path(self.headers.get("X-Agent-Slack-Filename", "audio.wav")).suffix,
                )
            except (OSError, ValueError) as exc:
                return self._json({"error": str(exc)}, status=400)
            except Exception as exc:
                return self._json({"error": str(exc)}, status=503)
            return self._json({"text": text, "final": True})
        if path == "/api/voice/turns":
            chat_id = str(self.headers.get("X-Agent-Slack-Voice-Chat") or "")
            request_id = str(self.headers.get("Idempotency-Key") or uuid4().hex)
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                return self._json({"error": "Invalid Content-Length"}, status=400)
            if not chat_id or length <= 0 or length > app.MAX_UPLOAD_BYTES:
                return self._json({"error": "voice chat and audio body are required"}, status=400)
            try:
                events = app.stream_voice_turn(
                    chat_id,
                    self.rfile.read(length),
                    Path(self.headers.get("X-Agent-Slack-Filename", "voice.wav")).suffix,
                    request_id,
                )
            except (KeyError, ValueError) as exc:
                return self._json({"error": str(exc)}, status=400)
            return self._ndjson(events)
        payload = self._read_json_body()
        if path == "/api/voice/sessions":
            try:
                return self._json(app.create_voice_session(str(payload.get("source_chat_id") or "")), status=201)
            except (KeyError, ValueError) as exc:
                return self._json({"error": str(exc)}, status=400)
        if path == "/api/voice/synthesize":
            try:
                audio = app.voice.synthesize(str(payload.get("text") or ""), payload.get("voice"))
            except Exception as exc:
                return self._json({"error": str(exc)}, status=503)
            return self._audio(audio, "audio/wav")
        if path == "/api/agents/discover":
            app.reload_host_configuration()
            return self._json({"agents": app.refresh_agents()})
        if path == "/api/chat/index/build":
            return self._json({"files_indexed": app.retrieval.ensure_index()})
        if path == "/api/chat/sessions":
            session = app.chat_engine.create_session(
                self.manager.active_server_id or "", title=str(payload.get("title") or "New chat"),
            )
            return self._json(session.to_dict(), status=201)
        match = re.fullmatch(r"/api/chat/sessions/([^/]+)/messages", path)
        if match:
            text = str(payload.get("text") or payload.get("body") or "").strip()
            modality = str(payload.get("modality") or "text")
            attachments = [item for item in (payload.get("attachments") or []) if isinstance(item, dict)]
            if not text:
                return self._json({"error": "text is required"}, status=400)
            try:
                events = app.chat_engine.stream_message(match.group(1), text, modality=modality, attachments=attachments)
            except KeyError as exc:
                return self._json({"error": str(exc)}, status=404)
            return self._ndjson(events)
        match = re.fullmatch(r"/api/chat/sessions/([^/]+)/cancel", path)
        if match:
            response_id = str(payload.get("response_id") or "")
            if not response_id:
                return self._json({"error": "response_id is required"}, status=400)
            app.chat_engine.cancel(response_id)
            return self._json({"accepted": True, "response_id": response_id}, status=202)
        if path == "/api/chats":
            try:
                chat = app.create_chat(
                    title=str(payload.get("title") or "Untitled chat"),
                    member_ids=list(payload.get("member_ids") or []),
                    kind=str(payload.get("kind") or "group"),
                    runner=payload.get("runner"), model=payload.get("model"),
                )
            except ValueError as exc:
                return self._json({"error": str(exc)}, status=400)
            return self._json(chat, status=201)
        match = re.fullmatch(r"/api/chats/([^/]+)/messages", path)
        if match:
            try:
                chat = app.add_user_message(
                    match.group(1),
                    str(payload.get("body") or ""),
                    attachment_ids=list(payload.get("attachment_ids") or []),
                    steer_run_id=str(payload.get("steer_run_id") or ""),
                    steer_if_busy=payload.get("steer_if_busy") is True,
                    idempotency_key=str(payload.get("idempotency_key") or self.headers.get("Idempotency-Key") or ""),
                )
            except SteerUnavailable as exc:
                return self._json({"error": str(exc), "code": "steer_unavailable"}, status=409)
            except (KeyError, ValueError) as exc:
                return self._json({"error": str(exc).strip("'")}, status=400)
            return self._json(chat, status=201)
        if path == "/api/voice/utterances":
            chat_id = str(payload.get("chat_id") or "")
            text = str(payload.get("text") or payload.get("body") or "").strip()
            request_id = str(payload.get("request_id") or self.headers.get("Idempotency-Key") or "").strip()
            if not chat_id or not text:
                return self._json({"error": "chat_id and text are required"}, status=400)
            try:
                chat, is_new = app.submit_voice_utterance(chat_id, text, request_id)
                if not is_new:
                    existing = app.find_message_by_idempotency(chat_id, request_id)
                    return self._json({"accepted": True, "duplicate": True, "message_id": existing.get("message_id") if existing else None})
                events = app.stream_run(
                    chat_id=chat_id,
                    mode="respond",
                    objective=payload.get("objective"),
                    agent_ids=list(payload.get("agent_ids") or []),
                    lead_agent_id=payload.get("lead_agent_id"),
                )
            except (KeyError, ValueError) as exc:
                return self._json({"error": str(exc)}, status=400)
            return self._ndjson(events)
        match = re.fullmatch(r"/api/chats/([^/]+)/questions/([^/]+)/answer", path)
        if match:
            try:
                chat = app.answer_question(
                    match.group(1),
                    match.group(2),
                    list(payload.get("option_ids") or []),
                )
            except KeyError as exc:
                return self._json({"error": str(exc).strip("'")}, status=404)
            except ValueError as exc:
                return self._json({"error": str(exc)}, status=400)
            return self._json(chat)
        match = re.fullmatch(r"/api/chats/([^/]+)/run-stream", path)
        if match:
            try:
                events = app.stream_run(
                    chat_id=match.group(1),
                    mode=str(payload.get("mode") or "respond"),
                    objective=payload.get("objective"),
                    agent_ids=list(payload.get("agent_ids") or []),
                    lead_agent_id=payload.get("lead_agent_id"),
                    participant_ids=list(payload.get("participant_ids") or []),
                )
            except (KeyError, ValueError) as exc:
                return self._json({"error": str(exc)}, status=400)
            return self._ndjson(events)
        match = re.fullmatch(r"/api/runs/([^/]+)/cancel", path)
        if match:
            try:
                result = app.cancel_run(match.group(1))
            except KeyError as exc:
                return self._json({"error": str(exc).strip("'")}, status=404)
            return self._json(result, status=202)
        match = re.fullmatch(r"/api/runs/([^/]+)/tasks/([^/]+)/cancel", path)
        if match:
            try:
                result = app.cancel_task(match.group(1), match.group(2))
            except KeyError as exc:
                return self._json({"error": str(exc).strip("'")}, status=404)
            return self._json(result, status=202)
        match = re.fullmatch(r"/api/chats/([^/]+)/respond", path)
        if match:
            chat = app.run_agents(
                match.group(1),
                agent_ids=list(payload.get("agent_ids") or []),
                objective=payload.get("objective"),
            )
            return self._json(chat)
        match = re.fullmatch(r"/api/chats/([^/]+)/meeting", path)
        if match:
            lead_agent_id = str(payload.get("lead_agent_id") or "")
            objective = str(payload.get("objective") or "")
            if not lead_agent_id or not objective:
                return self._json({"error": "lead_agent_id and objective are required"}, status=400)
            chat = app.create_meeting(
                chat_id=match.group(1),
                lead_agent_id=lead_agent_id,
                participant_ids=list(payload.get("participant_ids") or []),
                objective=objective,
                auto_run=bool(payload.get("auto_run", True)),
            )
            return self._json(chat)
        match = re.fullmatch(r"/api/chats/([^/]+)/auto-meeting", path)
        if match:
            lead_agent_id = str(payload.get("lead_agent_id") or "")
            objective = str(payload.get("objective") or "")
            if not lead_agent_id or not objective:
                return self._json({"error": "lead_agent_id and objective are required"}, status=400)
            chat = app.auto_meeting(match.group(1), lead_agent_id=lead_agent_id, objective=objective)
            return self._json(chat)
        return self._json({"error": "not found"}, status=404)

    def do_PATCH(self) -> None:  # noqa: N802
        parsed, path = self._prepare_path()
        if parsed is None:
            return
        path = _versioned_path(path)
        if path.startswith("/api/") and not path.startswith("/api/auth/") and not self._request_authorized():
            return self._json({"error": "Authentication required", "code": "authentication_required"}, status=401)
        payload = self._read_json_body()
        match = re.fullmatch(r"/api/host-sessions/([^/]+)/title", path)
        if match:
            session_id = match.group(1)
            if not isinstance(payload, dict) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,80}", session_id) or get_host_session(session_id) is None:
                return self._json({"error": "host session not found"}, status=404)
            store = TitleStore(self.manager.data_root)
            store.set(session_id, str(payload.get("title") or ""))  # empty clears the custom name
            session = store.apply([get_host_session(session_id) or {}])[0]
            return self._json({"session_id": session_id, "title": session.get("title"), "title_source": session.get("title_source")})
        match = re.fullmatch(r"/api/chats/([^/]+)", path)
        if match:
            if self.manager.active_server_id is None:
                return self._json(_no_server_payload(), status=409)
            if not isinstance(payload, dict):
                return self._json({"error": "Invalid request"}, status=400)
            if "runner" in payload or "model" in payload:
                try:
                    chat = self._active_app().update_chat_settings(match.group(1), payload)
                except KeyError as exc:
                    return self._json({"error": str(exc)}, status=404)
                except PermissionError as exc:
                    return self._json({"error": str(exc), "code": "settings_locked"}, status=409)
                except ValueError as exc:
                    return self._json({"error": str(exc)}, status=400)
                if "title" not in payload:
                    return self._json(chat)
            if "title" not in payload:
                return self._json({"error": "A name is required"}, status=400)
            title = clean_user_title(payload.get("title"))
            if not title:
                return self._json({"error": "A name is required"}, status=400)
            try:
                chat = self._active_app().rename_chat(match.group(1), title)
            except KeyError as exc:
                return self._json({"error": str(exc)}, status=404)
            return self._json({"chat_id": chat["chat_id"], "title": chat["title"]})
        match = re.fullmatch(r"/api/servers/([^/]+)", path)
        if not match:
            return self._json({"error": "not found"}, status=404)
        try:
            server = self.manager.update_server(
                match.group(1),
                name=(str(payload["name"]) if "name" in payload else None),
                logo_path=(Path(str(payload["logo_path"])) if payload.get("logo_path") else None),
                runner=(str(payload["runner"]) if "runner" in payload else None),
                model=(str(payload["model"]) if "model" in payload else None),
            )
        except KeyError as exc:
            return self._json({"error": str(exc)}, status=404)
        except ValueError as exc:
            return self._json({"error": str(exc)}, status=400)
        return self._json(server)

    def do_DELETE(self) -> None:  # noqa: N802
        parsed, path = self._prepare_path()
        if parsed is None:
            return
        path = _versioned_path(path)
        if path.startswith("/api/") and not path.startswith("/api/auth/") and not self._request_authorized():
            return self._json({"error": "Authentication required", "code": "authentication_required"}, status=401)
        if path.startswith("/api/") and self.manager.active_server_id is None:
            return self._json(_no_server_payload(), status=409)
        match = re.fullmatch(r"/api/chats/([^/]+)", path)
        if not match:
            return self._json({"error": "not found"}, status=404)
        try:
            result = self._active_app().delete_chat(match.group(1))
        except KeyError as exc:
            return self._json({"error": str(exc).strip("'")}, status=404)
        except (LookupError, ValueError) as exc:
            return self._json({"error": str(exc)}, status=409)
        return self._json(result)

    def do_OPTIONS(self) -> None:  # noqa: N802
        _parsed, path = self._prepare_path()
        if path is None:
            return
        self.send_response(HTTPStatus.NO_CONTENT)
        self.send_header("Allow", "GET, POST, PATCH, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PATCH, DELETE, OPTIONS")
        self.send_header(
            "Access-Control-Allow-Headers",
            "Content-Type, X-Agent-Slack-Server, X-Agent-Slack-Filename",
        )
        self.send_header("X-Agent-Slack-Api-Version", API_VERSION)
        self.end_headers()

    def log_message(self, format: str, *args) -> None:  # noqa: A003
        return

    def _upload_store(self) -> UploadStore:
        server_id = self.headers.get("X-Agent-Slack-Server", "").strip()
        if server_id == "host" or (not server_id and self.manager.active_server_id is None):
            return UploadStore(self.manager.data_root / "host")
        return self._active_app()

    def _active_app(self):
        requested_server_id = self.headers.get("X-Agent-Slack-Server", "").strip()
        if requested_server_id:
            return self.manager.app_for(requested_server_id)
        return self.manager.active_app()

    def _handle_voice_websocket(self) -> None:
        client_key = self.headers.get("Sec-WebSocket-Key", "").strip()
        if not client_key:
            self.send_response(HTTPStatus.BAD_REQUEST)
            self.end_headers()
            return
        try:
            app = self._active_app()
        except (KeyError, LookupError, ValueError):
            self.send_response(HTTPStatus.CONFLICT)
            self.end_headers()
            return
        self.connection.sendall(handshake_response(client_key))
        self.close_connection = True
        connection = WebSocketConnection(self.connection)
        session = VoiceSession(connection, app.chat_engine, app.voice, self.manager.active_server_id or "")
        try:
            while True:
                frame = connection.recv_message()
                if frame.opcode == 0x1:  # text
                    try:
                        event = json.loads(frame.payload.decode("utf-8"))
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        continue
                    if not session.handle_control(event):
                        break
                elif frame.opcode == 0x2:  # binary audio chunk
                    session.handle_audio_chunk(frame.payload)
        except ConnectionClosed:
            pass
        finally:
            connection.close()

    def _read_json_body(self) -> dict:
        if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
            chunks = bytearray()
            while True:
                line = self.rfile.readline(65536)
                if not line:
                    break
                try:
                    size = int(line.split(b";", 1)[0].strip(), 16)
                except ValueError:
                    return {}
                if size == 0:
                    # Consume the trailing headers, if any.
                    while self.rfile.readline(65536).strip():
                        pass
                    break
                chunks.extend(self.rfile.read(size))
                self.rfile.readline(2)  # CRLF after the chunk body.
            body = bytes(chunks)
        else:
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                return {}
            if length <= 0:
                return {}
            body = self.rfile.read(length)
        try:
            return json.loads(body.decode("utf-8"))
        except json.JSONDecodeError:
            return {}

    def _json(self, payload: dict, status: int = 200, headers: dict[str, str] | None = None) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("X-Agent-Slack-Api-Version", API_VERSION)
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(raw)

    def _is_desktop_request(self) -> bool:
        secret = self.desktop_secret
        supplied = self.headers.get("X-Agent-Slack-Desktop", "")
        return bool(secret and supplied and secrets.compare_digest(secret, supplied))

    def _cookie_token(self) -> str | None:
        for item in self.headers.get("Cookie", "").split(";"):
            key, _, value = item.strip().partition("=")
            if key == "agent_slack_session":
                return value
        return None

    def _client_disconnected(self) -> bool:
        """True when the caller closed its connection while we were holding the response (hook was killed)."""
        try:
            readable, _, _ = select.select([self.connection], [], [], 0)
            return bool(readable) and self.connection.recv(1, socket.MSG_PEEK) == b""
        except (OSError, ValueError):
            return True

    def _request_authorized(self) -> bool:
        authorization = self.headers.get("Authorization", "")
        bearer = authorization[7:].strip() if authorization.lower().startswith("bearer ") else None
        return self.auth.authorized(bearer, self._cookie_token(), self.headers.get("X-Agent-Slack-Desktop"), self.desktop_secret)

    def _audio(self, content: bytes, content_type: str) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Agent-Slack-Api-Version", API_VERSION)
        self.end_headers()
        self.wfile.write(content)

    def _ndjson(self, events) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.send_header("X-Agent-Slack-Api-Version", API_VERSION)
        self.end_headers()
        connected = True
        try:
            for event in events:
                if not connected:
                    continue
                raw = (json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8")
                try:
                    self.wfile.write(raw)
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    # Agent runs are backend jobs. Finish consuming the generator so
                    # replies persist even when the initiating client disconnects.
                    connected = False
        except Exception as exc:
            error = {"type": "error", "message": str(exc)}
            if connected:
                try:
                    self.wfile.write((json.dumps(error) + "\n").encode("utf-8"))
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    pass
        finally:
            self.close_connection = True

    def _serve_static(self, path: str) -> None:
        rel = "index.html" if path in {"/", ""} else path.lstrip("/")
        file_path = (self.manager.static_root / rel).resolve()
        if not str(file_path).startswith(str(self.manager.static_root.resolve())) or not file_path.exists():
            # Discovery clients interpret a 200 here as actual OAuth metadata.
            if rel.startswith(".well-known/"):
                return self._json({"error": "not found"}, status=404)
            file_path = self.manager.static_root / "index.html"
        return self._serve_file(file_path)

    def _serve_file(
        self,
        file_path: Path,
        filename: str | None = None,
        inline: bool = False,
        content_type: str | None = None,
    ) -> None:
        content = file_path.read_bytes()
        total = len(content)
        mime = content_type or _guess_content_type(file_path) or "text/html; charset=utf-8"
        if file_path.name == "sw.js":
            mime = "application/javascript; charset=utf-8"

        # Safari refuses to play <audio>/<video> (and model-viewer can stall) unless
        # the server honors Range requests, so parse a single "bytes=start-end" spec.
        start, end, status = 0, total - 1, HTTPStatus.OK
        range_header = self.headers.get("Range", "")
        if range_header.startswith("bytes="):
            spec = range_header[len("bytes="):].split(",")[0]
            range_start, _, range_end = spec.partition("-")
            try:
                start = int(range_start) if range_start else 0
                end = int(range_end) if range_end else total - 1
            except ValueError:
                start, end = 0, total - 1
            if total and 0 <= start <= end < total:
                status = HTTPStatus.PARTIAL_CONTENT
            else:
                start, end = 0, total - 1

        body = content[start : end + 1] if total else b""
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Accept-Ranges", "bytes")
        if file_path.name == "sw.js":
            self.send_header("Cache-Control", "no-cache")
        if status == HTTPStatus.PARTIAL_CONTENT:
            self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
        if filename:
            disposition = "inline" if inline else "attachment"
            self.send_header("Content-Disposition", f'{disposition}; filename="{str(filename).replace(chr(34), chr(39))}"')
        self.send_header("X-Agent-Slack-Api-Version", API_VERSION)
        self.end_headers()
        self.wfile.write(body)


class AgentSlackHTTPServer(ThreadingHTTPServer):
    # A proxy can open a connection per script, icon and API call at startup.
    # The default five pending connections cause resets during these bursts.
    request_queue_size = 128
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._scan_lock = threading.Lock()
        self._scan = None

    def host_session_snapshot(self):
        # Concurrent tabs share an in-flight scan. The next poll reads fresh data.
        with self._scan_lock:
            owner = self._scan is None or self._scan.done()
            if owner:
                self._scan = Future()
            scan = self._scan
        if owner:
            try:
                scan.set_result(list_host_sessions())
            except Exception as exc:
                scan.set_exception(exc)
        return scan.result(timeout=10)


def run_server(
    project_root: Path | None,
    host: str,
    port: int,
    data_root: Path | None = None,
    static_root: Path | None = None,
) -> None:
    # PyInstaller extracts bundled static assets beside the frozen executable
    # under _MEIPASS; source runs keep the repository root as before.
    app_root = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
    manager = AgentServerManager(
        app_root=app_root,
        data_root=data_root or app_root / "data",
        initial_project_root=project_root,
        static_root=static_root,
    )
    if not (manager.static_root / "index.html").is_file():
        raise FileNotFoundError(f"Static web entry point not found: {manager.static_root / 'index.html'}")
    _Handler.manager = manager
    _Handler.auth = AuthStore(manager.data_root)
    _Handler.desktop_secret = os.getenv("AGENT_SLACK_DESKTOP_SECRET") or None
    server = AgentSlackHTTPServer((host, port), _Handler)
    watcher = HostSessionWatcher(manager.data_root)
    watcher.start()
    print(f"Agent Slack running at http://{host}:{port}")
    if not _Handler.auth.status()["password_set"]:
        print("Remote access requires a password set in the Agent Slack macOS app.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        watcher.stop()
        server.server_close()
