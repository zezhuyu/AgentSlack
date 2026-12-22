from __future__ import annotations

import subprocess
import io
import json
import signal
import sys
from pathlib import Path

from agent_slack.orchestrator import CliOrchestrator


def _reply(orchestrator: CliOrchestrator) -> str:
    return orchestrator.generate_agent_reply(
        agent={
            "name": "coordinator",
            "title": "System Coordinator",
            "summary": "Leads decisions.",
            "source_path": ".claude/agents/coordinator.md",
            "system_prompt": "Coordinate the specialist team.",
        },
        chat={"title": "Coordinator DM", "kind": "direct", "member_ids": ["coordinator"]},
        transcript=[{"author_type": "user", "author_label": "You", "body": "Hi"}],
        memory={"summary": "No prior work."},
        objective="Hi",
    )


def test_auto_prefers_codex_cli(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_SLACK_CLI", "auto")
    monkeypatch.setattr("agent_slack.orchestrator.shutil.which", lambda name: f"/bin/{name}")
    calls = []

    def fake_run(command, **kwargs):
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0, stdout="Hello from coordinator\n", stderr="")

    monkeypatch.setattr("agent_slack.orchestrator.subprocess.run", fake_run)
    orchestrator = CliOrchestrator("SampleProject", tmp_path)

    assert _reply(orchestrator) == "Hello from coordinator"
    command, kwargs = calls[0]
    assert command[:2] == ["/bin/codex", "exec"]
    assert "--dangerously-bypass-approvals-and-sandbox" in command
    assert "--sandbox" not in command
    assert kwargs["cwd"] == tmp_path
    assert "Return only the message" in kwargs["input"]
    assert "Do not return JSON" in kwargs["input"]
    assert "Slack-ready Markdown" in kwargs["input"]
    assert ".agents/skills" in kwargs["input"]
    assert ".claude/skills" in kwargs["input"]
    assert ".codex/skills" in kwargs["input"]
    assert ".claude/agents/*.md" in kwargs["input"]
    assert "create the requested Markdown file" in kwargs["input"]


def test_can_select_claude_cli(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_SLACK_CLI", "claude")
    monkeypatch.setattr("agent_slack.orchestrator.shutil.which", lambda name: f"/bin/{name}")
    commands = []

    def fake_run(command, **kwargs):
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, stdout="Claude reply", stderr="")

    monkeypatch.setattr("agent_slack.orchestrator.subprocess.run", fake_run)
    orchestrator = CliOrchestrator("SampleProject", tmp_path)

    assert _reply(orchestrator) == "Claude reply"
    assert commands[0][0] == "/bin/claude"
    assert "--print" in commands[0]
    assert "--dangerously-skip-permissions" in commands[0]
    assert "dontAsk" not in commands[0]
    assert "--tools" not in commands[0]


def test_reports_missing_local_cli(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_SLACK_CLI", "auto")
    monkeypatch.setattr("agent_slack.orchestrator.shutil.which", lambda _name: None)
    orchestrator = CliOrchestrator("SampleProject", tmp_path)

    reply = _reply(orchestrator)

    assert reply.startswith("[CLI unavailable]")
    assert "ANTHROPIC_API_KEY" not in reply


def test_native_prompt_includes_trusted_attachment_paths(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_SLACK_CLI", "offline")
    uploads = tmp_path / "uploads"
    uploads.mkdir()
    (uploads / "diagram.png").write_bytes(b"png")
    orchestrator = CliOrchestrator("SampleProject", tmp_path)
    attachment_path = str((uploads / "diagram.png").resolve())
    prompt = orchestrator._compose_native_prompt(
        {
            "agent_id": "project_claude",
            "title": "Project Claude",
            "kind": "project",
        },
        {"title": "Review", "kind": "direct", "member_ids": ["project_claude"]},
        [
            {
                "author_type": "user",
                "author_label": "You",
                "body": "Inspect this diagram",
                "metadata": {
                    "attachments": [
                        {
                            "filename": "diagram.png",
                            "path": attachment_path,
                            "content_type": "image/png",
                            "size": 123,
                        }
                    ]
                },
            }
        ],
        "Inspect this diagram",
    )

    assert "Inspect this diagram" in prompt
    assert f"diagram.png: {attachment_path}" in prompt
    assert "Open and read them with your file tools" in prompt
    assert "sent inline" in prompt


def test_inline_images_are_limited_to_upload_root_turn_images_and_size(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_SLACK_CLI", "codex")
    monkeypatch.setattr("agent_slack.orchestrator.shutil.which", lambda name: f"/bin/{name}")
    uploads = tmp_path / "uploads"
    uploads.mkdir()
    valid = uploads / "ok.png"
    valid.write_bytes(b"png")
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"png")
    escape = uploads / "escape.png"
    escape.symlink_to(outside)
    large = uploads / "large.png"
    large.write_bytes(b"x" * (5 * 1024 * 1024 + 1))
    attachments = [
        {"filename": path.name, "path": str(path), "content_type": "image/png", "size": path.stat().st_size}
        for path in (valid, escape, large, outside)
    ]
    transcript = [{"author_type": "user", "body": "", "metadata": {"attachments": attachments}}]
    orchestrator = CliOrchestrator("SampleProject", tmp_path, uploads_root=uploads)
    assert orchestrator._inline_images(transcript) == [(valid.resolve(), "image/png")]
    many = [{"author_type": "user", "metadata": {"attachments": [
        {"path": str(valid), "content_type": "image/png", "size": 3} for _ in range(7)
    ]}}]
    assert len(orchestrator._inline_images(many)) == 5
    command = orchestrator._command(transcript)
    assert f"--image={valid.resolve()}" in command
    assert command[-1] == "-"


def test_pending_turn_selects_latest_attachments_only_and_claude_emits_image_blocks(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_SLACK_CLI", "claude")
    monkeypatch.setattr("agent_slack.orchestrator.shutil.which", lambda name: f"/bin/{name}")
    uploads = tmp_path / "uploads"
    uploads.mkdir()
    image = uploads / "one.png"
    image.write_bytes(b"image-bytes")
    transcript = [
        {"author_type": "user", "body": "old", "metadata": {"attachments": [{"path": str(image), "content_type": "image/png", "size": 11}]}},
        {"author_type": "agent", "body": "reply"},
        {"author_type": "user", "body": "new", "metadata": {"attachments": [{"path": str(image), "content_type": "image/png", "size": 11}] }},
    ]
    orchestrator = CliOrchestrator("SampleProject", tmp_path, uploads_root=uploads)
    message = orchestrator._claude_user_message(transcript, "prompt")
    assert message["content"][0] == {"type": "text", "text": "prompt"}
    assert message["content"][1] == {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "aW1hZ2UtYnl0ZXM="}}


def test_offline_stub_clis_receive_image_and_keep_stdin_prompt_mode(tmp_path: Path, monkeypatch) -> None:
    uploads = tmp_path / "uploads"
    uploads.mkdir()
    image = uploads / "red.png"
    image.write_bytes(b"red image")
    transcript = [{"author_type": "user", "author_label": "You", "body": "What colour?", "metadata": {"attachments": [
        {"filename": "red.png", "path": str(image), "content_type": "image/png", "size": image.stat().st_size}
    ]}}]
    agent = {"agent_id": "project", "title": "Project", "kind": "project"}
    chat = {"title": "Image check", "kind": "direct", "member_ids": ["project"]}

    codex_capture = tmp_path / "codex.json"
    codex_stub = tmp_path / "codex"
    codex_stub.write_text(
        f"#!{sys.executable}\nimport json,sys,pathlib\npathlib.Path({str(codex_capture)!r}).write_text(json.dumps({{'argv':sys.argv[1:],'stdin':sys.stdin.read()}}))\nprint('Red')\n",
        encoding="utf-8",
    )
    codex_stub.chmod(0o755)
    monkeypatch.setenv("AGENT_SLACK_CLI", "codex")
    monkeypatch.setattr("agent_slack.orchestrator.shutil.which", lambda name: str(codex_stub) if name == "codex" else None)
    codex = CliOrchestrator("Project", tmp_path, uploads_root=uploads)
    assert codex.generate_agent_reply(agent, chat, transcript, {}) == "Red"
    captured = json.loads(codex_capture.read_text())
    assert f"--image={image.resolve()}" in captured["argv"]
    assert captured["argv"][-1] == "-"
    assert "What colour?" in captured["stdin"]

    claude_capture = tmp_path / "claude.json"
    claude_stub = tmp_path / "claude"
    claude_stub.write_text(
        f"#!{sys.executable}\nimport json,sys,pathlib\npayload=json.loads(sys.stdin.readline())\npathlib.Path({str(claude_capture)!r}).write_text(json.dumps(payload))\nprint(json.dumps({{'type':'result','result':'Red'}}),flush=True)\n",
        encoding="utf-8",
    )
    claude_stub.chmod(0o755)
    monkeypatch.setenv("AGENT_SLACK_CLI", "claude")
    monkeypatch.setattr("agent_slack.orchestrator.shutil.which", lambda name: str(claude_stub) if name == "claude" else None)
    claude = CliOrchestrator("Project", tmp_path, uploads_root=uploads)
    events = list(claude.stream_agent_reply(agent, chat, transcript, {}))
    captured_frame = json.loads(claude_capture.read_text())
    assert captured_frame["message"]["content"][1]["type"] == "image"
    assert events[-1]["type"] == "agent_completed"


def test_reports_cli_failure_without_offline_api_message(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_SLACK_CLI", "codex")
    monkeypatch.setattr("agent_slack.orchestrator.shutil.which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(
        "agent_slack.orchestrator.subprocess.run",
        lambda command, **kwargs: subprocess.CompletedProcess(command, 1, stdout="", stderr="login required"),
    )
    orchestrator = CliOrchestrator("SampleProject", tmp_path)

    reply = _reply(orchestrator)

    assert reply == "[CLI error] System Coordinator could not reply through codex: login required"


def test_codex_timeout_uses_longer_default_and_retries(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_SLACK_CLI", "codex")
    monkeypatch.delenv("AGENT_SLACK_CLI_TIMEOUT", raising=False)
    monkeypatch.setenv("AGENT_SLACK_CLI_RETRIES", "1")
    monkeypatch.setattr("agent_slack.orchestrator.shutil.which", lambda name: f"/bin/{name}")
    calls = []

    def fake_run(command, **kwargs):
        calls.append(kwargs)
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr("agent_slack.orchestrator.subprocess.run", fake_run)
    orchestrator = CliOrchestrator("SampleProject", tmp_path)

    reply = _reply(orchestrator)

    assert len(calls) == 2
    assert all(call["timeout"] == 600 for call in calls)
    assert "after 2 attempts" in reply


def test_codex_timeout_is_reported_as_agent_failure(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_SLACK_CLI", "codex")
    monkeypatch.setenv("AGENT_SLACK_CLI_RETRIES", "0")
    monkeypatch.setattr("agent_slack.orchestrator.shutil.which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(
        "agent_slack.orchestrator.subprocess.run",
        lambda command, **kwargs: (_ for _ in ()).throw(subprocess.TimeoutExpired(command, kwargs["timeout"])),
    )
    orchestrator = CliOrchestrator("SampleProject", tmp_path)
    events = list(orchestrator.stream_agent_reply(
        agent={"agent_id": "coordinator", "title": "Coordinator"},
        chat={"title": "Chat"}, transcript=[], memory={},
    ))

    assert events[-1]["type"] == "agent_failed"


def test_host_runner_preference_is_used_without_environment_override(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("AGENT_SLACK_CLI", raising=False)
    monkeypatch.setattr("agent_slack.orchestrator.shutil.which", lambda name: f"/bin/{name}")

    orchestrator = CliOrchestrator("ClaudeHost", tmp_path, backend_preference="claude")

    assert orchestrator.backend == "claude"
    assert orchestrator.executable == "/bin/claude"


def test_plain_project_claude_command_omits_named_agent_selection(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_SLACK_CLI", "claude")
    monkeypatch.setattr("agent_slack.orchestrator.shutil.which", lambda _name: "/bin/claude")
    orchestrator = CliOrchestrator("PlainProject", tmp_path)
    agent = {
        "agent_id": "project_claude",
        "name": "",
        "title": "PlainProject Claude",
        "kind": "project",
    }

    command = orchestrator._claude_stream_command(agent)
    prompt = orchestrator._compose_native_prompt(
        agent,
        {"title": "PlainProject", "kind": "direct"},
        [{"author_label": "You", "body": "Inspect the project"}],
        "Inspect the project",
    )

    assert "--agent" not in command
    assert "--dangerously-skip-permissions" in command
    assert "Handle this request directly in the project root" in prompt
    assert "wait for every required result" not in prompt
    assert ".agents/skills" in prompt
    assert ".claude/skills" in prompt
    assert ".codex/skills" in prompt
    assert "<agent-slack-question>" in prompt


def test_prompts_define_dynamic_user_question_contract(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_SLACK_CLI", "codex")
    monkeypatch.setattr("agent_slack.orchestrator.shutil.which", lambda name: f"/bin/{name}")
    orchestrator = CliOrchestrator("SampleProject", tmp_path)
    agent = {
        "agent_id": "coordinator",
        "name": "coordinator",
        "title": "System Coordinator",
        "summary": "Leads decisions.",
        "source_path": ".claude/agents/coordinator.md",
        "system_prompt": "Coordinate.",
    }
    chat = {"title": "Coordinator", "kind": "direct", "member_ids": ["coordinator"]}
    transcript = [{"author_type": "user", "author_label": "You", "body": "Prepare a spec"}]

    native = orchestrator._compose_native_prompt(agent, chat, transcript, "Prepare a spec")
    fallback = orchestrator._compose_prompt(agent, chat, transcript, {}, "Prepare a spec")

    for prompt in (native, fallback):
        assert "<agent-slack-question>" in prompt
        assert '"options"' in prompt
        assert "labels and descriptions" in prompt


def test_selected_models_are_forwarded_to_both_cli_providers(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("agent_slack.orchestrator.shutil.which", lambda name: f"/bin/{name}")
    agent = {"agent_id": "project_claude", "name": "", "kind": "project"}

    claude = CliOrchestrator("PlainProject", tmp_path, backend_preference="claude", model="claude-custom")
    codex = CliOrchestrator("PlainProject", tmp_path, backend_preference="codex", model="gpt-custom")

    claude_command = claude._claude_stream_command(agent)
    assert claude_command[claude_command.index("--model") + 1] == "claude-custom"
    codex_command = codex._command()
    assert codex_command[codex_command.index("--model") + 1] == "gpt-custom"


def test_codex_can_use_claude_markdown_agent_definition_without_claude_flags(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_SLACK_CLI", "codex")
    monkeypatch.setattr("agent_slack.orchestrator.shutil.which", lambda name: f"/bin/{name}")
    orchestrator = CliOrchestrator("SampleProject", tmp_path)
    agent = {
        "agent_id": "coordinator",
        "name": "coordinator",
        "title": "Coordinator",
        "summary": "Leads the work.",
        "source_path": ".claude/agents/coordinator.md",
        "system_prompt": "Read the specialist Markdown definitions and coordinate them.",
        "kind": "lead",
    }
    prompt = orchestrator._compose_prompt(
        agent,
        {"title": "Project", "kind": "direct", "member_ids": ["coordinator"]},
        [{"author_type": "user", "body": "Write the review as Markdown."}],
        {},
        "Write the review as Markdown.",
    )
    command = orchestrator._command()
    assert ".claude/agents/*.md" in prompt
    assert ".claude/subagents/*/*.md" in prompt
    assert "create the requested Markdown file" in prompt
    assert "--agent" not in command


def test_claude_stream_relays_native_task_results_and_final_answer(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_SLACK_CLI", "claude")
    monkeypatch.setattr("agent_slack.orchestrator.shutil.which", lambda _name: "/bin/claude")
    frames = [
        {
            "type": "assistant",
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "name": "Task",
                        "id": "task-1",
                        "input": {"subagent_type": "reviewer", "description": "Review Agent"},
                    }
                ]
            },
        },
        {
            "type": "user",
            "message": {
                "content": [
                    {"type": "tool_result", "tool_use_id": "task-1", "content": "Review passed."}
                ]
            },
        },
        {
            "type": "stream_event",
            "event": {"delta": {"type": "text_delta", "text": "Final synthesis."}},
        },
        {"type": "result", "result": "Final synthesis."},
    ]

    class FakeProcess:
        def __init__(self):
            self.stdin = io.StringIO()
            self.stdout = io.StringIO("".join(json.dumps(frame) + "\n" for frame in frames))
            self.stderr = io.StringIO("")

        def wait(self):
            return 0

    process = FakeProcess()
    commands = []

    def fake_popen(command, **_kwargs):
        commands.append(command)
        return process

    monkeypatch.setattr("agent_slack.orchestrator.subprocess.Popen", fake_popen)
    orchestrator = CliOrchestrator("Host", tmp_path, backend_preference="claude")
    events = list(orchestrator.stream_agent_reply(
        agent={"agent_id": "coordinator", "name": "coordinator", "title": "Coordinator"},
        chat={"title": "Chat"},
        transcript=[{"author_label": "You", "body": "Review this"}],
        memory={},
        objective="Review this",
    ))

    assert commands[0][commands[0].index("--agent") + 1] == "coordinator"
    assert "--output-format" in commands[0]
    assert commands[0][commands[0].index("--input-format") + 1] == "stream-json"
    assert "--replay-user-messages" in commands[0]
    visible_events = [event for event in events if event["type"] != "agent_progress"]
    assert [(event["type"], event["agent_id"]) for event in visible_events] == [
        ("agent_started", "reviewer"),
        ("delta", "reviewer"),
        ("agent_completed", "reviewer"),
        ("agent_started", "coordinator"),
        ("delta", "coordinator"),
        ("agent_completed", "coordinator"),
    ]
    assert visible_events[1]["text"] == "Review passed."
    assert visible_events[4]["text"] == "Final synthesis."


def test_claude_background_launch_receipt_stays_internal_until_task_output(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("AGENT_SLACK_CLI", "claude")
    monkeypatch.setattr("agent_slack.orchestrator.shutil.which", lambda _name: "/bin/claude")
    launch_receipt = (
        "Async agent launched successfully. agentId: internal-123 (internal ID - do not mention to user.) "
        "The agent is working in the background.\n"
        "output_file: /private/tmp/internal-task.output\n"
        "Do NOT Read or tail this file via the shell tool."
    )
    frames = [
        {
            "type": "assistant",
            "message": {"content": [{
                "type": "tool_use",
                "name": "Agent",
                "id": "launch-1",
                "input": {
                    "subagent_type": "stock_research",
                    "description": "Research the stock",
                    "run_in_background": True,
                },
            }]},
        },
        {
            "type": "system",
            "subtype": "task_started",
            "task_id": "native-1",
            "tool_use_id": "launch-1",
        },
        {
            "type": "user",
            "message": {"content": [{
                "type": "tool_result",
                "tool_use_id": "launch-1",
                "content": launch_receipt,
            }]},
        },
        {
            "type": "assistant",
            "message": {"content": [{
                "type": "tool_use",
                "name": "TaskOutput",
                "id": "output-1",
                "input": {"task_id": "native-1"},
            }]},
        },
        {
            "type": "user",
            "message": {"content": [{
                "type": "tool_result",
                "tool_use_id": "output-1",
                "content": (
                    "## Stock research result\n\nThe evidence is complete.\n"
                    "agentId: internal-123 (use SendMessage to continue)\n"
                    "<usage>subagent_tokens: 1200</usage>"
                ),
            }]},
        },
        {
            "type": "stream_event",
            "event": {"delta": {"type": "text_delta", "text": "Final synthesis."}},
        },
        {"type": "result", "result": "Final synthesis."},
    ]

    class FakeProcess:
        def __init__(self):
            self.stdin = io.StringIO()
            self.stdout = io.StringIO("".join(json.dumps(frame) + "\n" for frame in frames))

        @staticmethod
        def wait():
            return 0

    monkeypatch.setattr(
        "agent_slack.orchestrator.subprocess.Popen",
        lambda *_args, **_kwargs: FakeProcess(),
    )
    orchestrator = CliOrchestrator("Host", tmp_path, backend_preference="claude")

    events = list(orchestrator.stream_agent_reply(
        agent={"agent_id": "coordinator", "name": "coordinator", "title": "Coordinator"},
        chat={"title": "Chat"},
        transcript=[],
        memory={},
    ))

    visible_events = [event for event in events if event["type"] != "agent_progress"]
    lifecycle = [(event["type"], event["agent_id"]) for event in visible_events]
    assert lifecycle.count(("agent_started", "coordinator")) == 1
    assert lifecycle.index(("agent_started", "stock_research")) < lifecycle.index(("delta", "stock_research"))
    assert lifecycle.index(("delta", "stock_research")) < lifecycle.index(("agent_completed", "stock_research"))
    assert lifecycle.index(("agent_started", "coordinator")) < lifecycle.index(("delta", "coordinator"))
    assert lifecycle.index(("delta", "coordinator")) < lifecycle.index(("agent_completed", "coordinator"))
    assert next(event["text"] for event in visible_events if event["type"] == "delta" and event["agent_id"] == "stock_research") == "## Stock research result\n\nThe evidence is complete."
    assert all("internal-123" not in str(event) for event in events)
    assert all("output_file" not in str(event) for event in events)


def test_claude_background_task_notification_completes_visible_subagent(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("AGENT_SLACK_CLI", "claude")
    monkeypatch.setattr("agent_slack.orchestrator.shutil.which", lambda _name: "/bin/claude")
    launch_receipt = (
        "Async agent launched successfully.\n"
        "agentId: native-agent-123 (internal ID - do not mention to user.)\n"
        "The agent is working in the background. You will be notified automatically when it completes.\n"
        "output_file: /private/tmp/internal-task.output"
    )
    notification = (
        "<task-notification>\n"
        "<task-id>native-agent-123</task-id>\n"
        "<tool-use-id>launch-1</tool-use-id>\n"
        "<status>completed</status>\n"
        "<summary>Agent came to rest</summary>\n"
        "<result>## Specialist result\n\nEvidence &amp; verdict are complete."
        "\n<usage><subagent_tokens>1200</subagent_tokens></usage>\n</result>\n"
        "</task-notification>"
    )
    frames = [
        {
            "type": "assistant",
            "message": {"content": [{
                "type": "tool_use",
                "name": "Agent",
                "id": "launch-1",
                "input": {
                    "subagent_type": "stock_research",
                    "description": "Research the stock",
                    "run_in_background": True,
                },
            }]},
        },
        {
            "type": "user",
            "message": {"content": [{
                "type": "tool_result",
                "tool_use_id": "launch-1",
                "content": [{"type": "text", "text": launch_receipt}],
            }]},
            "toolUseResult": {
                "isAsync": True,
                "status": "async_launched",
                "agentId": "native-agent-123",
            },
        },
        {"type": "queue-operation", "operation": "enqueue", "content": notification},
        {
            "type": "user",
            "message": {"content": notification},
            "origin": {"kind": "task-notification"},
        },
        {
            "type": "stream_event",
            "event": {"delta": {"type": "text_delta", "text": "Final synthesis."}},
        },
        {"type": "result", "result": "Final synthesis."},
    ]

    class FakeProcess:
        def __init__(self):
            self.stdin = io.StringIO()
            self.stdout = io.StringIO("".join(json.dumps(frame) + "\n" for frame in frames))

        @staticmethod
        def wait():
            return 0

    monkeypatch.setattr(
        "agent_slack.orchestrator.subprocess.Popen",
        lambda *_args, **_kwargs: FakeProcess(),
    )
    orchestrator = CliOrchestrator("Host", tmp_path, backend_preference="claude")

    events = list(orchestrator.stream_agent_reply(
        agent={"agent_id": "coordinator", "name": "coordinator", "title": "Coordinator"},
        chat={"title": "Chat"},
        transcript=[],
        memory={},
    ))

    visible_events = [event for event in events if event["type"] != "agent_progress"]
    assert [(event["type"], event["agent_id"]) for event in visible_events] == [
        ("agent_started", "stock_research"),
        ("delta", "stock_research"),
        ("agent_completed", "stock_research"),
        ("agent_started", "coordinator"),
        ("delta", "coordinator"),
        ("agent_completed", "coordinator"),
    ]
    assert next(event["text"] for event in visible_events if event["type"] == "delta" and event["agent_id"] == "stock_research") == "## Specialist result\n\nEvidence & verdict are complete."
    assert all("native-agent-123" not in str(event) for event in events)
    assert all("subagent_tokens" not in str(event) for event in events)


def test_claude_system_task_notification_closes_subagent_without_false_failure(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("AGENT_SLACK_CLI", "claude")
    monkeypatch.setattr("agent_slack.orchestrator.shutil.which", lambda _name: "/bin/claude")
    frames = [
        {
            "type": "assistant",
            "message": {"content": [{
                "type": "tool_use",
                "name": "Agent",
                "id": "launch-1",
                "input": {"subagent_type": "reviewer", "run_in_background": True},
            }]},
        },
        {
            "type": "system",
            "subtype": "task_started",
            "task_id": "native-1",
            "tool_use_id": "launch-1",
        },
        {
            "type": "system",
            "subtype": "task_notification",
            "task_id": "native-1",
            "tool_use_id": "launch-1",
            "status": "completed",
            "summary": "Reviewer completed its task.",
        },
        {"type": "result", "result": "Final synthesis."},
    ]

    class FakeProcess:
        def __init__(self):
            self.stdin = io.StringIO()
            self.stdout = io.StringIO("".join(json.dumps(frame) + "\n" for frame in frames))

        @staticmethod
        def wait():
            return 0

    monkeypatch.setattr(
        "agent_slack.orchestrator.subprocess.Popen",
        lambda *_args, **_kwargs: FakeProcess(),
    )
    orchestrator = CliOrchestrator("Host", tmp_path, backend_preference="claude")

    events = list(orchestrator.stream_agent_reply(
        agent={"agent_id": "coordinator", "name": "coordinator", "title": "Coordinator"},
        chat={"title": "Chat"},
        transcript=[],
        memory={},
    ))

    visible_events = [event for event in events if event["type"] != "agent_progress"]
    assert [(event["type"], event["agent_id"]) for event in visible_events] == [
        ("agent_started", "reviewer"),
        ("delta", "reviewer"),
        ("agent_completed", "reviewer"),
        ("agent_started", "coordinator"),
        ("delta", "coordinator"),
        ("agent_completed", "coordinator"),
    ]
    assert next(event["text"] for event in visible_events if event["type"] == "delta" and event["agent_id"] == "reviewer") == "Reviewer completed its task."


def test_claude_result_outranks_session_end_hook_failure(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_SLACK_CLI", "claude")
    monkeypatch.setattr("agent_slack.orchestrator.shutil.which", lambda _name: "/bin/claude")

    class FakeProcess:
        stdin = io.StringIO()
        stdout = io.StringIO(
            json.dumps({
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "result": "Useful final answer.",
            })
            + "\nSessionEnd hook failed: Hook cancelled\n"
        )
        stderr = None

        @staticmethod
        def wait():
            return 1

    monkeypatch.setattr("agent_slack.orchestrator.subprocess.Popen", lambda *_args, **_kwargs: FakeProcess())
    orchestrator = CliOrchestrator("Host", tmp_path, backend_preference="claude")
    events = list(orchestrator.stream_agent_reply(
        agent={"agent_id": "coordinator", "name": "coordinator", "title": "Coordinator"},
        chat={"title": "Chat"},
        transcript=[],
        memory={},
    ))

    assert [event["type"] for event in events] == ["agent_started", "delta", "agent_completed"]
    assert events[1]["text"] == "Useful final answer."


def test_claude_structured_error_outranks_session_end_hook_failure(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_SLACK_CLI", "claude")
    monkeypatch.setattr("agent_slack.orchestrator.shutil.which", lambda _name: "/bin/claude")

    class FakeProcess:
        stdin = io.StringIO()
        stdout = io.StringIO(
            json.dumps({
                "type": "result",
                "is_error": True,
                "result": "You've hit your session limit.",
            })
            + "\nSessionEnd hook failed: Hook cancelled\n"
        )
        stderr = None

        @staticmethod
        def wait():
            return 1

    monkeypatch.setattr("agent_slack.orchestrator.subprocess.Popen", lambda *_args, **_kwargs: FakeProcess())
    orchestrator = CliOrchestrator("Host", tmp_path, backend_preference="claude")
    events = list(orchestrator.stream_agent_reply(
        agent={"agent_id": "coordinator", "name": "coordinator", "title": "Coordinator"},
        chat={"title": "Chat"},
        transcript=[],
        memory={},
    ))

    assert len(events) == 1
    assert events[0]["type"] == "agent_failed"
    assert "session limit" in events[0]["message"]
    assert "SessionEnd hook" not in events[0]["message"]


def test_claude_stream_emits_bounded_safe_progress_without_tool_output(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_SLACK_CLI", "claude")
    monkeypatch.setattr("agent_slack.orchestrator.shutil.which", lambda _name: "/bin/claude")
    ticks = iter(index / 5 for index in range(20))
    monkeypatch.setattr("agent_slack.orchestrator.time.monotonic", lambda: next(ticks))
    lines = [
        {"type": "assistant", "uuid": "m1", "message": {"content": [
            {"type": "thinking", "thinking": "private chain of thought"},
            {"type": "tool_use", "id": "tool-1", "name": "Read", "input": {
                "file_path": "/tmp/report.md", "secret": "must never escape",
            }},
        ]}},
        {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "tool-1", "content": "raw output must never escape"},
        ]}},
        {"type": "stream_event", "event": {"delta": {"type": "text_delta", "text": "Final answer."}}},
        {"type": "result", "is_error": False, "result": "Final answer."},
    ]

    class FakeProcess:
        stdin = io.StringIO()
        stdout = io.StringIO("".join(json.dumps(line) + "\n" for line in lines))
        stderr = None

        @staticmethod
        def wait():
            return 0

    monkeypatch.setattr("agent_slack.orchestrator.subprocess.Popen", lambda *_args, **_kwargs: FakeProcess())
    orchestrator = CliOrchestrator("Host", tmp_path, backend_preference="claude")
    events = list(orchestrator.stream_agent_reply(
        agent={"agent_id": "coordinator", "name": "coordinator", "title": "Coordinator"},
        chat={"title": "Chat"}, transcript=[], memory={}, run_id="run-1",
    ))

    progress = [event for event in events if event["type"] == "agent_progress"]
    assert [event["state"] for event in progress] == ["done", "running", "done"]
    assert [event["label"] for event in progress] == ["Thinking…", "Reading report.md", "Reading report.md"]
    assert all(event["run_id"] == "run-1" and len(event["label"]) <= 120 for event in progress)
    assert "private chain of thought" not in json.dumps(events)
    assert "raw output must never escape" not in json.dumps(events)
    assert "must never escape" not in json.dumps(events)
    assert [event["type"] for event in events if event["type"] != "agent_progress"] == [
        "agent_started", "delta", "agent_completed",
    ]


def _many_tool_progress_events(tmp_path: Path, monkeypatch, clock_step: float) -> tuple[list[dict], list[float]]:
    monkeypatch.setenv("AGENT_SLACK_CLI", "claude")
    monkeypatch.setattr("agent_slack.orchestrator.shutil.which", lambda _name: "/bin/claude")
    clock = {"now": 0.1}
    sleeps: list[float] = []

    def monotonic() -> float:
        value = clock["now"]
        clock["now"] += clock_step
        return value

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock["now"] += seconds

    monkeypatch.setattr("agent_slack.orchestrator.time.monotonic", monotonic)
    monkeypatch.setattr("agent_slack.orchestrator.time.sleep", sleep)
    frame = {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": f"tool-{index}", "name": "Grep", "input": {
            "pattern": "x" * 80 + "PRIVATE_INPUT_MARKER",
        }}
        for index in range(205)
    ]}}

    class FakeProcess:
        stdin = io.StringIO()
        stdout = io.StringIO(json.dumps(frame) + "\n" + json.dumps({"type": "result", "result": "Done"}) + "\n")

        @staticmethod
        def wait():
            return 0

    monkeypatch.setattr("agent_slack.orchestrator.subprocess.Popen", lambda *_args, **_kwargs: FakeProcess())
    orchestrator = CliOrchestrator("Host", tmp_path, backend_preference="claude")
    events = list(orchestrator.stream_agent_reply(
        agent={"agent_id": "coordinator", "name": "coordinator", "title": "Coordinator"},
        chat={"title": "Chat"}, transcript=[], memory={}, run_id="run-cap",
    ))
    return events, sleeps


def test_claude_progress_is_capped_at_200_steps(tmp_path: Path, monkeypatch) -> None:
    events, _sleeps = _many_tool_progress_events(tmp_path, monkeypatch, clock_step=0.11)
    progress = [event for event in events if event["type"] == "agent_progress"]

    assert len(progress) == 200
    assert len({event["step_id"] for event in progress}) == 200
    assert all(event["label"].startswith("Searching: ") and len(event["label"]) <= 120 for event in progress)
    assert all("PRIVATE_INPUT_MARKER" not in event["label"] for event in progress)


def test_claude_progress_events_are_throttled_to_about_ten_per_second(tmp_path: Path, monkeypatch) -> None:
    events, sleeps = _many_tool_progress_events(tmp_path, monkeypatch, clock_step=0.01)
    progress = [event for event in events if event["type"] == "agent_progress"]

    assert len(progress) == 200
    assert len(sleeps) == 199


def test_cancel_task_sends_native_task_stop_without_touching_siblings(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("AGENT_SLACK_CLI", "claude")
    monkeypatch.setattr("agent_slack.orchestrator.shutil.which", lambda _name: "/bin/claude")
    orchestrator = CliOrchestrator("Host", tmp_path, backend_preference="claude")
    stdin = io.StringIO()
    target = {
        "task_id": "tool-target",
        "agent_id": "reviewer",
        "native_task_id": "native-target",
    }
    sibling = {
        "task_id": "tool-sibling",
        "agent_id": "researcher",
        "native_task_id": "native-sibling",
    }
    orchestrator._active_runs["run-1"] = {
        "process": object(),
        "stdin": stdin,
        "tasks": {"tool-target": target, "tool-sibling": sibling},
        "cancel_requested": False,
    }

    result = orchestrator.cancel_task("run-1", "tool-target")

    assert result["status"] == "stopping"
    assert target["cancel_requested"] is True
    assert target["stop_sent"] is True
    assert sibling.get("cancel_requested") is None
    interrupt_raw, control_raw = stdin.getvalue().splitlines()
    interrupt = json.loads(interrupt_raw)
    control = json.loads(control_raw)
    assert interrupt["type"] == "control_request"
    assert interrupt["request"]["subtype"] == "interrupt"
    assert control["type"] == "user"
    assert "native-target" in control["message"]["content"]
    assert "native-sibling" not in control["message"]["content"]


def test_cancel_run_terminates_process_tree_once(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_SLACK_CLI", "claude")
    monkeypatch.setattr("agent_slack.orchestrator.shutil.which", lambda _name: "/bin/claude")
    orchestrator = CliOrchestrator("Host", tmp_path, backend_preference="claude")
    process = object()
    task = {"task_id": "tool-1", "agent_id": "reviewer"}
    orchestrator._active_runs["run-1"] = {
        "process": process,
        "stdin": io.StringIO(),
        "tasks": {"tool-1": task},
        "cancel_requested": False,
    }
    terminated = []
    monkeypatch.setattr(orchestrator, "_terminate_process_tree", terminated.append)

    first = orchestrator.cancel_run("run-1")
    second = orchestrator.cancel_run("run-1")

    assert first["accepted"] is True
    assert second["accepted"] is True
    assert terminated == [process]
    assert task["cancel_requested"] is True


def test_terminate_process_tree_escalates_to_sigkill_after_timeout(monkeypatch) -> None:
    class HungProcess:
        pid = 4321

        @staticmethod
        def poll():
            return None

        @staticmethod
        def wait(timeout=None):
            assert timeout == 2
            raise subprocess.TimeoutExpired("claude", timeout)

        @staticmethod
        def terminate():
            raise AssertionError("process-group signalling should be used")

        @staticmethod
        def kill():
            raise AssertionError("process-group signalling should be used")

    signals = []
    monkeypatch.setattr(
        "agent_slack.orchestrator.os.killpg",
        lambda pid, sent_signal: signals.append((pid, sent_signal)),
    )

    CliOrchestrator._terminate_process_tree(HungProcess())

    assert signals == [(4321, signal.SIGTERM), (4321, signal.SIGKILL)]


def test_prepared_run_can_be_cancelled_before_claude_is_spawned(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_SLACK_CLI", "claude")
    monkeypatch.setattr("agent_slack.orchestrator.shutil.which", lambda _name: "/bin/claude")
    monkeypatch.setattr(
        "agent_slack.orchestrator.subprocess.Popen",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("must not spawn")),
    )
    orchestrator = CliOrchestrator("Host", tmp_path, backend_preference="claude")
    orchestrator.prepare_run("run-1")

    assert orchestrator.cancel_run("run-1")["accepted"] is True
    events = list(orchestrator.stream_agent_reply(
        agent={"agent_id": "coordinator", "name": "coordinator", "title": "Coordinator"},
        chat={"title": "Chat"},
        transcript=[],
        memory={},
        run_id="run-1",
    ))

    assert events == [{"type": "session_cancelled", "run_id": "run-1"}]
    assert orchestrator.has_active_runs is False


def test_successful_task_result_wins_cancel_race(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_SLACK_CLI", "claude")
    monkeypatch.setattr("agent_slack.orchestrator.shutil.which", lambda _name: "/bin/claude")
    frames = [
        {
            "type": "assistant",
            "message": {"content": [{
                "type": "tool_use",
                "name": "Task",
                "id": "task-1",
                "input": {"subagent_type": "reviewer", "description": "Review Agent"},
            }]},
        },
        {
            "type": "user",
            "message": {"content": [{
                "type": "tool_result",
                "tool_use_id": "task-1",
                "content": "Completed before the stop took effect.",
            }]},
        },
        {"type": "result", "result": "Done."},
    ]

    class FakeProcess:
        pid = 1234

        def __init__(self):
            self.stdin = io.StringIO()
            self.stdout = io.StringIO("".join(json.dumps(frame) + "\n" for frame in frames))

        @staticmethod
        def wait(timeout=None):
            return 0

    monkeypatch.setattr("agent_slack.orchestrator.subprocess.Popen", lambda *_args, **_kwargs: FakeProcess())
    orchestrator = CliOrchestrator("Host", tmp_path, backend_preference="claude")
    stream = orchestrator.stream_agent_reply(
        agent={"agent_id": "coordinator", "name": "coordinator", "title": "Coordinator"},
        chat={"title": "Chat"},
        transcript=[],
        memory={},
        run_id="run-1",
    )

    assert next(stream)["type"] == "agent_started"
    orchestrator.cancel_task("run-1", "task-1")
    remaining = [event for event in stream if event["type"] != "agent_progress"]

    assert [event["type"] for event in remaining[:2]] == ["delta", "agent_completed"]
    assert remaining[0]["text"] == "Completed before the stop took effect."


def test_steered_project_stream_waits_for_pending_input_before_closing(tmp_path, monkeypatch):
    runner = CliOrchestrator("Host", tmp_path)
    runner.backend, runner.executable = "claude", "claude"

    class FakeProcess:
        stdin = io.StringIO()

        @property
        def stdout(self):
            return self.events()

        def events(self):
            assert runner.steer_run("r", {"body": "follow-up", "author_label": "You"})
            uid = json.loads(self.stdin.getvalue().splitlines()[-1])["uuid"]
            yield json.dumps({"type": "command_lifecycle", "state": "queued", "command_uuid": uid})
            yield json.dumps({"type": "result", "result": "first"})
            assert not self.stdin.closed
            yield json.dumps({"type": "command_lifecycle", "state": "started", "command_uuid": uid})
            yield json.dumps({"type": "result", "result": "second"})
            assert self.stdin.closed

        def wait(self):
            return 0

    monkeypatch.setattr(runner, "_start_claude_process", lambda command: FakeProcess())
    monkeypatch.setattr("agent_slack.orchestrator._send_vibebridge_audio", lambda text: None)
    events = list(runner.stream_agent_reply(
        agent={"agent_id": "coordinator", "name": "coordinator", "title": "Coordinator"},
        chat={"title": "Chat"}, transcript=[{"author_label": "You", "body": "Start"}],
        memory={}, run_id="r",
    ))
    assert [e["text"] for e in events if e["type"] == "delta"] == ["second"]
    assert not runner.has_active_runs
