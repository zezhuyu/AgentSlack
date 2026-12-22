from threading import Event
from time import monotonic, sleep
from pathlib import Path

from agent_slack.servers import AgentServerManager


def test_sidebar_probes_are_bounded_and_keep_all_projects(tmp_path, monkeypatch):
    manager = AgentServerManager(tmp_path, tmp_path / "data")
    manager._registry["servers"] = [
        {"project_root": str(tmp_path / str(i)), "name": str(i), "server_id": str(i)}
        for i in range(9)
    ]
    release = Event()
    entered = []

    def blocked(path):
        entered.append(path)
        release.wait(3)
        return path.name != "2"

    monkeypatch.setattr(Path, "is_dir", blocked)
    monkeypatch.setattr(manager, "_workspace_key", lambda item: "key-" + item["name"])
    try:
        start = monotonic()
        for _ in range(10):
            rows = manager.list_servers(background=True)
            assert len(rows) == 9
            assert all(item["availability_pending"] for item in rows)
        assert monotonic() - start < 1
        assert len(entered) <= 4
    finally:
        release.set()
    deadline = monotonic() + 2
    while monotonic() < deadline:
        rows = manager.list_servers(background=True)
        if not any(item["availability_pending"] for item in rows):
            break
        sleep(0.01)
    assert len(entered) == 9
    assert rows[2]["available"] is False
    assert rows[3]["available"] is True
    assert rows[3]["workspace_key"] == "key-3"


def test_stale_sidebar_keeps_last_result_until_probe_finishes(tmp_path, monkeypatch):
    manager = AgentServerManager(tmp_path, tmp_path / "data")
    root = str(tmp_path / "offline")
    manager._registry["servers"] = [{"project_root": root, "name": "project", "server_id": "s"}]
    manager._probe_cache[root] = (monotonic() - 20, True, "legacy")
    release = Event()

    def blocked(path):
        release.wait(2)
        return False

    monkeypatch.setattr(Path, "is_dir", blocked)
    try:
        row, = manager.list_servers(background=True)
        assert row["available"] and row["availability_pending"]
        assert row["workspace_key"] == "legacy"
    finally:
        release.set()
    deadline = monotonic() + 2
    while monotonic() < deadline and manager._probing:
        sleep(0.01)
    row, = manager.list_servers(background=True)
    assert not row["available"]
    assert not row["availability_pending"]
