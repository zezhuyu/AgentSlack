"""Native session destinations shared by the authenticated UI and owner-enabled MCP."""
from __future__ import annotations

import hashlib
from pathlib import Path

from . import host_sessions, runners


def _known(manager):
    rows = manager.list_servers() + host_sessions.list_host_sessions()
    return {Path(row["project_root"]) for row in rows if row.get("project_root") and row.get("available", True)}


def _key(path):
    return "dir_" + hashlib.sha256(str(path).encode()).hexdigest()[:20]


def options(manager, query="", *, remote=False):
    query = query.strip()
    if len(query) > 1024:
        raise ValueError("Directory query is too long")
    known = _known(manager)
    if not remote and query.startswith(("/", "~/")):
        parent = Path(query).expanduser()
        if not query.endswith("/"):
            parent = parent.parent
        try:
            known.update(p for p in parent.iterdir() if not p.name.startswith(".") and p.is_dir())
        except OSError:
            pass
        query = str(Path(query).expanduser())
    matches = [p for p in known if query.casefold() in (p.name if remote else str(p)).casefold()]
    matches.sort(key=lambda p: (not p.name.casefold().startswith(query.casefold()), p.name.casefold(), str(p)))
    return {
        "directories": [{"name": p.name or "/", "directory": _key(p) if remote else str(p)} for p in matches[:30]],
        "providers": runners.list_runners()["runners"],
    }


def start(manager, directory, provider, model, body, request_id, *, remote=False, source="local"):
    directory = directory.strip()
    if not directory or len(directory) > 1024:
        raise ValueError("Choose an existing directory")
    if not remote and directory.startswith(("/", "~/")):
        path = Path(directory).expanduser()
    else:
        matches = [p for p in _known(manager) if directory == _key(p) or p.name.casefold() == directory.casefold()]
        if len(matches) != 1:
            raise ValueError("Directory unknown or ambiguous. Choose a directory from the suggestions.")
        path = matches[0]
    if not path.is_absolute() or not path.is_dir():
        raise ValueError("Directory is unavailable")
    if provider not in ("codex", "claude"):
        raise ValueError("Choose codex or claude")
    runners.validate_choice(provider, model)
    return host_sessions.start_native_session(str(path.resolve()), provider, body, model=model,
                                              request_id=request_id, source=source)
