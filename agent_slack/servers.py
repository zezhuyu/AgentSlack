from __future__ import annotations

import json
import shutil
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from .app import AgentSlackApp
from .architecture import AgentSystemArchitecture
from .storage import utc_now


class AgentServerManager:
    SCHEMA_VERSION = 1

    def __init__(
        self,
        app_root: Path,
        data_root: Path,
        initial_project_root: Path | None = None,
        static_root: Path | None = None,
    ):
        self.app_root = app_root.resolve()
        self.data_root = data_root.expanduser().resolve()
        self.static_root = static_root.resolve() if static_root else self.app_root / "static"
        self.registry_file = self.data_root / "servers.json"
        self._lock = threading.RLock()
        # Registry writes may hold _lock during disk I/O. Sidebar probes never use it.
        self._probe_lock = threading.Lock()
        self._probe_cache: dict[str, tuple[float, bool, str]] = {}
        self._probing: dict[str, float] = {}
        self._apps: dict[str, AgentSlackApp] = {}
        self.data_root.mkdir(parents=True, exist_ok=True)
        self._registry = self._load_registry()
        if initial_project_root is not None:
            self._ensure_initial_server(initial_project_root)

    @property
    def active_server_id(self) -> str | None:
        value = self._registry.get("active_server_id")
        return str(value) if value else None

    def _probe_project(self, item: dict[str, Any]) -> None:
        root = item["project_root"]
        started = time.monotonic()
        available, key = False, ""
        try:
            available = Path(root).is_dir()
            key = self._workspace_key(item) if available else ""
        except (OSError, ValueError):
            available, key = False, ""
        finally:
            with self._probe_lock:
                self._probing.pop(root, None)
                self._probe_cache[root] = (time.monotonic(), available, key)
        elapsed = time.monotonic() - started
        if elapsed >= 1 or not available:
            print(f"{utc_now()} [drive] server={item['server_id']} elapsed={elapsed:.2f}s available={available}",
                  file=sys.stderr, flush=True)

    def _cached_project(self, item: dict[str, Any]) -> dict[str, Any]:
        root = item["project_root"]
        now = time.monotonic()
        with self._probe_lock:
            checked, available, key = self._probe_cache.get(root, (0, True, ""))
            pending = not checked or now - checked >= 15
            if pending and root not in self._probing and len(self._probing) < 4:
                self._probing[root] = now
                threading.Thread(target=self._probe_project, args=(item.copy(),),
                                 daemon=True, name="project-drive-probe").start()
            elif root in self._probing and now - self._probing[root] >= 5:
                print(f"{utc_now()} [drive] server={item['server_id']} check still pending",
                      file=sys.stderr, flush=True)
                self._probing[root] = now
        return {"available": available, "availability_pending": pending,
                "workspace_key": str(item.get("workspace_key") or "").strip() or key}

    def list_servers(self, *, background: bool = False) -> list[dict[str, Any]]:
        active_id = self.active_server_id
        return [
            {
                "server_id": item["server_id"],
                **(self._cached_project(item) if background else {
                    "workspace_key": self._workspace_key(item),
                    "available": Path(item["project_root"]).is_dir(),
                }),
                "name": item["name"],
                "project_root": item["project_root"],
                "project_name": Path(item["project_root"]).name or item["name"],
                "runner": item.get("runner") or "claude",
                "model": item.get("model") or "",
                "active": item["server_id"] == active_id,
                "logo_url": (
                    f"/api/servers/{item['server_id']}/logo" if item.get("logo_file") else None
                ),
                "logo_revision": item.get("logo_revision"),
            }
            for item in self._registry["servers"]
        ]

    def add_server(
        self,
        project_root: Path,
        name: str | None = None,
        logo_path: Path | None = None,
        runner: str | None = None,
        model: str | None = None,
    ) -> dict[str, Any]:
        root = project_root.expanduser().resolve()
        if not root.is_dir():
            raise ValueError(f"Agent system folder does not exist: {root}")
        selected_runner = self._validate_runner(runner) if runner is not None else None
        workspace_key = AgentSystemArchitecture.load(root).workspace_key or root.name
        with self._lock:
            workspace_conflict = next(
                (item for item in self._registry["servers"]
                 if Path(item["project_root"]).resolve() != root and self._workspace_key(item) == workspace_key),
                None,
            )
            if workspace_conflict is not None:
                raise ValueError(f"Workspace key is already assigned: {workspace_key}")
            existing = next(
                (item for item in self._registry["servers"] if Path(item["project_root"]) == root),
                None,
            )
            if existing is None:
                server_id = uuid.uuid4().hex[:12]
                existing = {
                    "server_id": server_id,
                    "workspace_key": workspace_key,
                    "name": (name or root.name or "Agent System").strip(),
                    "project_root": str(root),
                    "storage_key": server_id,
                    "created_at": utc_now(),
                    "runner": selected_runner or "claude",
                    "model": str(model or "").strip(),
                }
                self._registry["servers"].append(existing)
            elif name and name.strip():
                existing["name"] = name.strip()
            existing["workspace_key"] = workspace_key
            if selected_runner is not None:
                existing["runner"] = selected_runner
            else:
                existing.setdefault("runner", "claude")
            if model is not None:
                existing["model"] = str(model).strip()
            else:
                existing.setdefault("model", "")
            self._registry["active_server_id"] = existing["server_id"]
            if logo_path is not None:
                self._store_logo(existing, logo_path)
            self._save_registry()
            self._app_for(existing["server_id"], refresh=True)
            return next(item for item in self.list_servers() if item["server_id"] == existing["server_id"])

    def update_server(
        self,
        server_id: str,
        name: str | None = None,
        logo_path: Path | None = None,
        runner: str | None = None,
        model: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            item = self._find(server_id)
            if item is None:
                raise KeyError(f"Server not found: {server_id}")
            if name is not None and name.strip():
                item["name"] = name.strip()
            if logo_path is not None:
                self._store_logo(item, logo_path)
            if runner is not None:
                item["runner"] = self._validate_runner(runner)
            if model is not None:
                item["model"] = str(model).strip()
            self._save_registry()
            app = self._apps.get(server_id)
            if app is not None:
                app.configure_runtime(item.get("runner"), item.get("model"))
            return next(server for server in self.list_servers() if server["server_id"] == server_id)

    def logo_path(self, server_id: str) -> Path | None:
        item = self._find(server_id)
        if item is None:
            raise KeyError(f"Server not found: {server_id}")
        logo_file = item.get("logo_file")
        if not logo_file:
            return None
        path = (self.data_root / logo_file).resolve()
        if not path.is_relative_to(self.data_root) or not path.is_file():
            return None
        return path

    def activate(self, server_id: str) -> dict[str, Any]:
        with self._lock:
            item = self._find(server_id)
            if item is None:
                raise KeyError(f"Server not found: {server_id}")
            if not Path(item["project_root"]).is_dir():
                raise ValueError(f"Agent system folder is unavailable: {item['project_root']}")
            self._registry["active_server_id"] = server_id
            self._save_registry()
            self._app_for(server_id)
            return next(server for server in self.list_servers() if server["server_id"] == server_id)

    def active_app(self) -> AgentSlackApp:
        server_id = self.active_server_id
        if server_id is None:
            raise LookupError("No agent server is configured")
        return self._app_for(server_id)

    def app_for(self, server_id: str) -> AgentSlackApp:
        return self._app_for(server_id)

    def app_for_workspace(self, workspace_key: str) -> AgentSlackApp:
        key = str(workspace_key or "").strip()
        item = next((item for item in self._registry["servers"] if self._workspace_key(item) == key), None)
        if item is None:
            raise KeyError(f"Workspace not found: {key}")
        return self._app_for(item["server_id"])

    def app_for_slack_channel(self, channel_id: str) -> AgentSlackApp:
        channel = str(channel_id or "").strip()
        matches = []
        for item in self._registry["servers"]:
            architecture = AgentSystemArchitecture.load(Path(item["project_root"]))
            slack = architecture.connectors.get("slack", {})
            if bool(slack.get("enabled", True)) and str(slack.get("channel_id") or "").strip() == channel:
                matches.append(item)
        if len(matches) == 1:
            return self._app_for(matches[0]["server_id"])
        if len(matches) > 1:
            raise ValueError(f"Slack channel is assigned to multiple workspaces: {channel}")
        raise KeyError(f"No workspace is configured for Slack channel: {channel}")

    def active_summary(self) -> dict[str, Any] | None:
        server_id = self.active_server_id
        if server_id is None:
            return None
        item = self._find(server_id)
        if item is None:
            return None
        return next((server for server in self.list_servers() if server["server_id"] == server_id), None)

    def summary_for(self, server_id: str) -> dict[str, Any]:
        summary = next((server for server in self.list_servers() if server["server_id"] == server_id), None)
        if summary is None:
            raise KeyError(f"Server not found: {server_id}")
        return summary

    def _ensure_initial_server(self, project_root: Path) -> None:
        root = project_root.expanduser().resolve()
        if not root.is_dir():
            return
        existing = next(
            (item for item in self._registry["servers"] if Path(item["project_root"]) == root),
            None,
        )
        if existing is None:
            server_id = uuid.uuid4().hex[:12]
            storage_key = "legacy" if self._has_legacy_data() and not self._registry["servers"] else server_id
            existing = {
                "server_id": server_id,
                "workspace_key": AgentSystemArchitecture.load(root).workspace_key or root.name,
                "name": root.name or "Agent System",
                "project_root": str(root),
                "storage_key": storage_key,
                "created_at": utc_now(),
            }
            self._registry["servers"].append(existing)
        if self.active_server_id is None:
            self._registry["active_server_id"] = existing["server_id"]
        self._save_registry()

    def _app_for(self, server_id: str, refresh: bool = False) -> AgentSlackApp:
        item = self._find(server_id)
        if item is None:
            raise KeyError(f"Server not found: {server_id}")
        root = Path(item["project_root"])
        if not root.is_dir():
            raise ValueError(f"Agent system folder is unavailable: {root}")
        if server_id not in self._apps:
            storage_key = item.get("storage_key") or server_id
            server_data_root = self.data_root if storage_key == "legacy" else self.data_root / "servers" / storage_key
            self._apps[server_id] = AgentSlackApp(
                project_root=root,
                app_root=self.app_root,
                data_root=server_data_root,
                push_root=self.data_root,
                runner_override=item.get("runner"),
                model_override=item.get("model"),
            )
        elif refresh:
            self._apps[server_id].reload_host_configuration()
            self._apps[server_id].refresh_agents()
        return self._apps[server_id]

    @staticmethod
    def _workspace_key(item: dict[str, Any]) -> str:
        configured = str(item.get("workspace_key") or "").strip()
        if configured:
            return configured
        manifest = AgentSystemArchitecture.load(Path(item["project_root"]))
        return manifest.workspace_key or Path(item["project_root"]).name

    def _find(self, server_id: str) -> dict[str, Any] | None:
        return next((item for item in self._registry["servers"] if item["server_id"] == server_id), None)

    @staticmethod
    def _validate_runner(value: str) -> str:
        runner = str(value or "").strip().casefold()
        if runner not in {"claude", "codex"}:
            raise ValueError("Runner must be 'claude' or 'codex'")
        return runner

    def _has_legacy_data(self) -> bool:
        return (self.data_root / "agents.json").exists() or (self.data_root / "chats").is_dir()

    def _store_logo(self, item: dict[str, Any], source_path: Path) -> None:
        source = source_path.expanduser().resolve()
        if not source.is_file():
            raise ValueError(f"Server logo does not exist: {source}")
        suffix = source.suffix.casefold()
        if suffix not in {".png", ".jpg", ".jpeg", ".webp", ".gif"}:
            raise ValueError("Server logo must be PNG, JPEG, WebP, or GIF")
        asset_dir = self.data_root / "server-assets" / item["server_id"]
        asset_dir.mkdir(parents=True, exist_ok=True)
        target = asset_dir / f"logo{suffix}"
        for old_logo in asset_dir.glob("logo.*"):
            if old_logo != target:
                old_logo.unlink()
        shutil.copy2(source, target)
        item["logo_file"] = target.relative_to(self.data_root).as_posix()
        item["logo_revision"] = utc_now()

    def _load_registry(self) -> dict[str, Any]:
        default = {"schema_version": self.SCHEMA_VERSION, "active_server_id": None, "servers": []}
        if not self.registry_file.exists():
            return default
        try:
            payload = json.loads(self.registry_file.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return default
        servers = [item for item in payload.get("servers") or [] if isinstance(item, dict)]
        return {
            "schema_version": self.SCHEMA_VERSION,
            "active_server_id": payload.get("active_server_id"),
            "servers": servers,
        }

    def _save_registry(self) -> None:
        self.registry_file.write_text(json.dumps(self._registry, ensure_ascii=False, indent=2), encoding="utf-8")
