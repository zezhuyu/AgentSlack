from agent_slack.host_sessions import _session_commands


def test_installed_commands_by_provider(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    for name in ["codex/skills/debug/SKILL.md", "claude/commands/report.md",
                 "repo/.claude/skills/test/SKILL.md", "repo/.agents/skills/build/SKILL.md",
                 "repo/.agents/skills/invalid name/SKILL.md", "repo/.claude/commands/broken.txt"]:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    cwd = str(tmp_path / "repo")
    assert _session_commands("codex", cwd) == ["build", "debug"]
    assert _session_commands("claude", cwd) == ["report", "test"]


def test_context_counts():
    from agent_slack.session_commands import context_usage
    assert context_usage([], "codex") == {}
    assert context_usage([{"type": "assistant", "message": {"usage": {
        "input_tokens": 7, "cache_read_input_tokens": 12, "cache_creation_input_tokens": 3}}}], "claude") == {"tokens": 22}
    assert context_usage([{"payload": {"type": "token_count", "info": {
        "model_context_window": 500, "last_token_usage": {"total_tokens": 80}}}}], "codex") == {"tokens": 80, "window": 500}


def test_codex_compaction_requires_matching_confirmation():
    from agent_slack.session_commands import compact_thread
    from types import SimpleNamespace
    from io import BytesIO
    import json
    import pytest
    events = [{"id": 1, "result": {}}, {"id": 2, "result": {"thread": {"id": "a"}}},
              {"id": 3, "result": {}}, {"method": "thread/compacted", "params": {"threadId": "b"}}]
    proc = SimpleNamespace(stdin=BytesIO(), stdout=[])
    proc.stdout = map(json.dumps, events)
    with pytest.raises(ValueError, match="disconnected"):
        compact_thread(proc, "a")
    assert json.loads(proc.stdin.getvalue().splitlines()[-1])["method"] == "thread/compact/start"
    events.append({"method": "item/completed", "params": {"threadId": "a", "item": {"type": "contextCompaction"}}})
    proc.stdout = map(json.dumps, events)
    assert compact_thread(proc, "a")["session_id"] == "a"
