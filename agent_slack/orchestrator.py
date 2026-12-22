from __future__ import annotations

import os
import json
import base64
import re
import signal
import shutil
import subprocess
import urllib.request
import urllib.error
import threading
import time
from html import unescape
from collections.abc import Iterator
from pathlib import Path
from typing import Any


def _send_vibebridge_audio(text: str) -> None:
    """Best-effort local TTS handoff; never delays or breaks an agent run."""
    text = " ".join(text.split())[:4000]
    if not text:
        return
    payload = json.dumps({"text": text}).encode("utf-8")
    request = urllib.request.Request(
        "http://127.0.0.1:8875/integrations/agent-slack/result",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=2):
            pass
    except (OSError, urllib.error.URLError):
        pass
from uuid import uuid4


class CliOrchestrator:
    SUPPORTED_BACKENDS = ("codex", "claude")

    def __init__(
        self,
        workspace_name: str,
        project_root: Path,
        backend_preference: str = "auto",
        model: str | None = None,
        ignore_env_override: bool = False,
        uploads_root: Path | None = None,
    ):
        self.workspace_name = workspace_name
        self.project_root = project_root
        self.uploads_root = Path(uploads_root or (project_root / "uploads")).resolve()
        self.model = str(model or "").strip() or None
        # Long-running project operations (renders, media generation, model
        # exports) routinely need more than the old three-minute ceiling.
        self.timeout_seconds = max(1, int(os.environ.get("AGENT_SLACK_CLI_TIMEOUT", "600")))
        self.retry_count = max(0, int(os.environ.get("AGENT_SLACK_CLI_RETRIES", "2")))
        self._run_lock = threading.RLock()
        self._active_runs: dict[str, dict[str, Any]] = {}
        configured_backend = backend_preference if ignore_env_override else os.environ.get("AGENT_SLACK_CLI", backend_preference)
        self.backend, self.executable = self._resolve_backend(configured_backend.strip().lower())

    @property
    def available(self) -> bool:
        return self.executable is not None

    @property
    def has_active_runs(self) -> bool:
        with self._run_lock:
            return bool(self._active_runs)

    def prepare_run(self, run_id: str) -> None:
        """Reserve a cancellable run before its first streaming event reaches the UI."""
        with self._run_lock:
            self._active_runs.setdefault(
                run_id,
                {
                    "process": None,
                    "stdin": None,
                    "tasks": {},
                    "cancel_requested": False,
                },
            )

    def steer_run(self, run_id: str, message: dict[str, Any]) -> bool:
        """False guarantees nothing was sent, so a queue fallback is safe."""
        if self.backend != "claude":
            return False
        uid = str(uuid4())
        frame = json.dumps({
            "type": "user", "uuid": uid, "parent_tool_use_id": None, "session_id": "",
            "message": self._claude_user_message([message], self._format_transcript_item(message)),
        }) + "\n"
        with self._run_lock:
            active = self._active_runs.get(run_id)
            if not active or active["cancel_requested"]:
                return False
            stdin = active["stdin"]
            if stdin is None or stdin.closed:
                return False
            pending = active.setdefault("pending_input", set())
            pending.add(uid)
            try:
                stdin.write(frame)
                stdin.flush()
            except (OSError, ValueError) as exc:
                pending.discard(uid)
                raise ValueError("Delivery uncertain. Check the chat before retrying.") from exc
            return True

    def cancel_run(self, run_id: str) -> dict[str, Any]:
        with self._run_lock:
            active = self._active_runs.get(run_id)
            if not active:
                raise KeyError(f"Active run not found: {run_id}")
            if active.get("cancel_requested"):
                return {"accepted": True, "run_id": run_id, "status": "stopping"}
            active["cancel_requested"] = True
            for task in active["tasks"].values():
                task["cancel_requested"] = True
            process = active.get("process")
        if process is not None:
            self._terminate_process_tree(process)
        return {"accepted": True, "run_id": run_id, "status": "stopping"}

    def cancel_task(self, run_id: str, task_id: str) -> dict[str, Any]:
        with self._run_lock:
            active = self._active_runs.get(run_id)
            if not active:
                raise KeyError(f"Active run not found: {run_id}")
            task = active["tasks"].get(task_id)
            if not task:
                raise KeyError(f"Active task not found: {task_id}")
            if task.get("is_lead"):
                return self.cancel_run(run_id)
            task["cancel_requested"] = True
            sent = self._send_task_stop(active, task)
        return {
            "accepted": True,
            "run_id": run_id,
            "task_id": task_id,
            "status": "stopping" if sent else "queued",
        }

    def generate_agent_reply(
        self,
        agent: dict[str, Any],
        chat: dict[str, Any],
        transcript: list[dict[str, Any]],
        memory: dict[str, Any],
        objective: str | None = None,
    ) -> str:
        if self.executable is None:
            return self._offline_reply(agent, transcript, objective)

        base_prompt = self._compose_prompt(agent, chat, transcript, memory, objective)
        attempts = self.retry_count + 1
        last_detail = "no response"
        for attempt in range(attempts):
            prompt = base_prompt
            if attempt:
                prompt += (
                    "\n\nThis is retry {attempt} of {attempts}. A previous CLI attempt timed out or failed. "
                    "Inspect any work already produced in the project root, preserve valid outputs, and "
                    "continue or finish the requested task instead of starting over unnecessarily."
                ).format(attempt=attempt + 1, attempts=attempts)
            try:
                result = subprocess.run(
                    self._command(transcript),
                    input=prompt,
                    text=True,
                    capture_output=True,
                    cwd=self.project_root,
                    timeout=self.timeout_seconds,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                last_detail = f"timed out after {self.timeout_seconds} seconds"
                continue
            except OSError as exc:
                last_detail = str(exc)
                break

            reply = result.stdout.strip()
            if result.returncode == 0 and reply:
                return reply
            last_detail = result.stderr.strip() or reply or f"exited with status {result.returncode}"
            # Authentication and command errors are deterministic; do not
            # repeatedly rerun them and make the user wait for no benefit.
            break
        if attempts > 1 and last_detail.startswith("timed out after"):
            last_detail = f"{last_detail} (after {attempts} attempts)"
        return self._error_reply(agent, last_detail)

    def stream_agent_reply(
        self,
        agent: dict[str, Any],
        chat: dict[str, Any],
        transcript: list[dict[str, Any]],
        memory: dict[str, Any],
        objective: str | None = None,
        run_id: str | None = None,
    ) -> Iterator[dict[str, Any]]:
        """Relay one native CLI session; the connected agent system owns delegation."""
        if self.backend != "claude" or self.executable is None:
            reply = self.generate_agent_reply(
                agent=agent,
                chat=chat,
                transcript=transcript,
                memory=memory,
                objective=objective,
            )
            yield {
                "type": "agent_started",
                "agent_id": agent["agent_id"],
                "agent_label": agent["title"],
            }
            yield {"type": "delta", "agent_id": agent["agent_id"], "text": reply}
            event_type = "agent_failed" if reply.startswith("[CLI error]") else "agent_completed"
            yield {"type": event_type, "agent_id": agent["agent_id"], "message": reply}
            if run_id:
                with self._run_lock:
                    self._active_runs.pop(run_id, None)
            return

        spawn_error = ""
        if run_id:
            self.prepare_run(run_id)
        command = self._claude_stream_command(agent)
        prompt = self._compose_native_prompt(agent, chat, transcript, objective)
        initial_frame = json.dumps({
            "type": "user",
            "message": self._claude_user_message(transcript, prompt),
            "parent_tool_use_id": None,
            "session_id": "",
        }) + "\n"
        if run_id:
            with self._run_lock:
                active_run = self._active_runs.get(run_id)
                if active_run and active_run.get("cancel_requested"):
                    self._active_runs.pop(run_id, None)
                else:
                    try:
                        process = self._start_claude_process(command)
                        assert process.stdin is not None
                        process.stdin.write(initial_frame)
                        process.stdin.flush()
                        active_run["process"] = process
                        active_run["stdin"] = process.stdin
                    except (OSError, BrokenPipeError, ValueError) as exc:
                        self._active_runs.pop(run_id, None)
                        spawn_error = str(exc)
            if active_run and active_run.get("cancel_requested"):
                yield {"type": "session_cancelled", "run_id": run_id}
                return
            if spawn_error:
                yield self._stream_failure(agent, spawn_error)
                return
        else:
            try:
                process = self._start_claude_process(command)
                assert process.stdin is not None
                process.stdin.write(initial_frame)
                process.stdin.flush()
            except (OSError, BrokenPipeError, ValueError) as exc:
                yield self._stream_failure(agent, str(exc))
                return
            active_run = {
                "process": process,
                "stdin": process.stdin,
                "tasks": {},
                "cancel_requested": False,
            }
        assert process.stdout is not None

        tasks: dict[str, dict[str, Any]] = {}
        native_task_tools: dict[str, str] = {}
        output_tools: dict[str, str] = {}
        completed: set[str] = set()
        progress_steps: dict[str, dict[str, Any]] = {}
        progress_last_at: float | None = None
        lead_started = False
        lead_text = ""
        final_result = ""
        result_seen = False
        result_is_error = False
        diagnostics: list[str] = []
        lead_task_id = f"lead-{agent['agent_id']}"
        lead_task = {
            "agent_id": agent["agent_id"],
            "agent_label": agent["title"],
            "task_id": lead_task_id,
            "is_lead": True,
        }
        active_run["tasks"][lead_task_id] = lead_task

        def progress_label(kind: str, name: str = "", value: Any = None) -> str:
            if kind == "thinking":
                return "Thinking…"
            tool = name or "tool"
            args = value if isinstance(value, dict) else {}
            if tool in {"Read", "Edit", "Write"}:
                path = str(args.get("file_path") or args.get("path") or "file")
                action = {"Read": "Reading", "Edit": "Editing", "Write": "Writing"}[tool]
                return f"{action} {Path(path).name}"
            if tool == "Bash":
                command_text = " ".join(str(args.get("command") or "").split())[:60]
                return f"Running: {command_text}" if command_text else "Running command"
            if tool in {"Grep", "Glob"}:
                pattern = " ".join(str(args.get("pattern") or args.get("glob") or "").split())[:50]
                return f"Searching: {pattern}" if pattern else "Searching files"
            if tool in {"WebFetch", "WebSearch"}:
                return "Searching the web"
            if tool in {"Task", "Agent"}:
                description = " ".join(str(args.get("description") or args.get("prompt") or "").split())[:70]
                return f"Subagent: {description}" if description else "Starting subagent"
            if tool.startswith("mcp__"):
                parts = tool.split("__")
                return f"Using {parts[-1]}"
            return f"Using {tool[:90]}"

        def progress_event(
            step_id: str, kind: str, label: str, state: str, task_id: str,
        ) -> dict[str, Any] | None:
            nonlocal progress_last_at
            if step_id not in progress_steps and len(progress_steps) >= 200:
                return None
            now = time.monotonic()
            progress_steps[step_id] = {"kind": kind, "label": label[:120], "state": state}
            # Pace progress events instead of dropping fast consecutive steps.
            if progress_last_at is not None and now - progress_last_at < 0.1:
                time.sleep(0.1 - (now - progress_last_at))
                now = time.monotonic()
            progress_last_at = now
            return {
                "type": "agent_progress",
                "run_id": run_id or "",
                "agent_id": (tasks.get(task_id) or lead_task).get("agent_id", agent["agent_id"]),
                "task_id": task_id,
                "step_id": step_id,
                "kind": kind,
                "label": label[:120],
                "state": state,
                "at": int(time.time() * 1000),
            }

        progress_tool_tasks: dict[str, str] = {}

        def finish_task(source_tool_id: str, raw_result: str, is_error: bool = False) -> list[dict[str, Any]]:
            task = tasks.get(source_tool_id)
            if not task or source_tool_id in completed:
                return []
            result = self._clean_agent_result(raw_result)
            _send_vibebridge_audio(result)
            if is_error:
                completed.add(source_tool_id)
                return [{
                    "type": "agent_failed",
                    "agent_id": task["agent_id"],
                    "agent_label": task["agent_label"],
                    "task_id": task["task_id"],
                    "message": result or "The native subagent failed.",
                }]
            if not result:
                return []
            completed.add(source_tool_id)
            return [
                {
                    "type": "delta",
                    "agent_id": task["agent_id"],
                    "task_id": task["task_id"],
                    "text": result,
                },
                {
                    "type": "agent_completed",
                    "agent_id": task["agent_id"],
                    "task_id": task["task_id"],
                },
            ]

        def cancel_task_events(source_tool_id: str) -> list[dict[str, Any]]:
            task = tasks.get(source_tool_id)
            if not task or source_tool_id in completed:
                return []
            completed.add(source_tool_id)
            return [{
                "type": "agent_cancelled",
                "agent_id": task["agent_id"],
                "agent_label": task["agent_label"],
                "task_id": task["task_id"],
                "message": "Stopped by user.",
            }]

        def notification_events(value: Any) -> list[dict[str, Any]]:
            notification = self._task_notification(value)
            if not notification:
                return []
            native_task_id = notification.get("task_id", "")
            notification_tool_id = notification.get("tool_use_id", "")
            source_tool_id = (
                native_task_tools.get(native_task_id)
                or (notification_tool_id if notification_tool_id in tasks else "")
                or native_task_tools.get(notification_tool_id, "")
            )
            if not source_tool_id:
                return []
            status = notification.get("status", "").lower()
            task = tasks.get(source_tool_id)
            if task and status in {"stopped", "cancelled", "canceled"}:
                return cancel_task_events(source_tool_id)
            if status in {"failed", "error"}:
                return finish_task(
                    source_tool_id,
                    notification.get("result") or notification.get("summary") or "The native subagent failed.",
                    is_error=True,
                )
            if status == "completed" and notification.get("result"):
                return finish_task(source_tool_id, notification["result"])
            return []

        for raw_line in process.stdout:
            try:
                event = json.loads(raw_line)
            except json.JSONDecodeError:
                if raw_line.strip():
                    diagnostics.append(raw_line.strip())
                continue

            event_type = event.get("type")
            if event_type == "user" or (event_type == "command_lifecycle" and event.get("state") in ("started", "completed")):
                with self._run_lock:
                    if pending := active_run.get("pending_input"):
                        pending.discard(event.get("command_uuid") if event_type == "command_lifecycle" else event.get("uuid"))
            if event_type == "assistant":
                message = event.get("message") or {}
                parent_id = event.get("parent_tool_use_id") or message.get("parent_tool_use_id")
                for block in message.get("content") or []:
                    block_type = block.get("type")
                    block_name = block.get("name")
                    progress_task_id = str(parent_id) if parent_id in tasks else lead_task_id
                    if block_type == "thinking":
                        if progress_task_id == lead_task_id and not lead_started:
                            lead_started = True
                            yield {
                                "type": "agent_started", "agent_id": agent["agent_id"],
                                "agent_label": agent["title"], "task_id": lead_task_id,
                            }
                        step_id = f"thinking-{event.get('uuid') or len(progress_steps)}"
                        emitted = progress_event(step_id, "thinking", "Thinking…", "done", progress_task_id)
                        if emitted:
                            yield emitted
                    elif block_type == "tool_use":
                        step_id = str(block.get("id") or "")
                        if step_id:
                            if block_name in {"Task", "Agent"} and step_id not in tasks:
                                task = self._task_identity(step_id, block.get("input") or {})
                                tasks[step_id] = task
                                active_run["tasks"][task["task_id"]] = task
                                progress_task_id = task["task_id"]
                                yield {
                                    "type": "agent_started", "agent_id": task["agent_id"],
                                    "agent_label": task["agent_label"], "task_id": task["task_id"],
                                }
                            elif block_name in {"Task", "Agent"} and step_id in tasks:
                                progress_task_id = tasks[step_id]["task_id"]
                            elif progress_task_id == lead_task_id and not lead_started:
                                lead_started = True
                                yield {
                                    "type": "agent_started", "agent_id": agent["agent_id"],
                                    "agent_label": agent["title"], "task_id": lead_task_id,
                                }
                            progress_tool_tasks[step_id] = progress_task_id
                            emitted = progress_event(
                                step_id, "subagent" if block_name in {"Task", "Agent"} else "tool",
                                progress_label("tool", str(block_name or "tool"), block.get("input")),
                                "running", progress_task_id,
                            )
                            if emitted:
                                yield emitted
                    if block_type == "tool_use" and block_name in {"Task", "Agent"}:
                        task_id = str(block.get("id") or "")
                        if task_id and task_id not in tasks:
                            task = self._task_identity(task_id, block.get("input") or {})
                            tasks[task_id] = task
                            active_run["tasks"][task["task_id"]] = task
                            yield {
                                "type": "agent_started",
                                "agent_id": task["agent_id"],
                                "agent_label": task["agent_label"],
                                "task_id": task["task_id"],
                            }
                    elif block_type == "tool_use" and block_name == "TaskOutput":
                        output_id = str(block.get("id") or "")
                        native_task_id = str((block.get("input") or {}).get("task_id") or "")
                        source_tool_id = native_task_tools.get(native_task_id)
                        if output_id and source_tool_id:
                            output_tools[output_id] = source_tool_id
                    elif parent_id and block.get("type") == "text":
                        task = tasks.get(str(parent_id))
                        text = str(block.get("text") or "")
                        if task and text:
                            task["result"] = text

            elif event_type == "user":
                message = event.get("message") or {}
                message_content = message.get("content")
                for emitted in notification_events(message_content):
                    yield emitted
                blocks = message_content if isinstance(message_content, list) else []
                for block in blocks:
                    if block.get("type") == "tool_result":
                        result_tool_id = str(block.get("tool_use_id") or "")
                        progress_task_id = progress_tool_tasks.get(result_tool_id)
                        step = progress_steps.get(result_tool_id)
                        if progress_task_id and step:
                            emitted = progress_event(
                                result_tool_id, step["kind"], step["label"], "done", progress_task_id,
                            )
                            if emitted:
                                yield emitted
                    if block.get("type") != "tool_result":
                        continue
                    result_tool_id = str(block.get("tool_use_id") or "")
                    task_id = output_tools.get(result_tool_id, result_tool_id)
                    task = tasks.get(task_id)
                    if not task or task_id in completed:
                        continue
                    raw_result = self._content_text(block.get("content")) or task.get("result", "")
                    if (
                        result_tool_id == task_id
                        and not block.get("is_error")
                        and (task.get("background") or self._is_background_launch_receipt(raw_result))
                    ):
                        task["background"] = True
                        tool_result = event.get("toolUseResult") or event.get("tool_use_result") or {}
                        native_task_id = str(tool_result.get("agentId") or tool_result.get("taskId") or "")
                        if native_task_id:
                            native_task_tools[native_task_id] = task_id
                            task["native_task_id"] = native_task_id
                            if task.get("cancel_requested"):
                                self._send_task_stop(active_run, task)
                        continue
                    emitted_events = finish_task(task_id, raw_result, bool(block.get("is_error")))
                    for emitted in emitted_events:
                        yield emitted

            elif event_type == "queue-operation" and event.get("operation") == "enqueue":
                for emitted in notification_events(event.get("content")):
                    yield emitted

            elif event_type == "system" and event.get("subtype") == "task_started":
                native_task_id = str(event.get("task_id") or "")
                source_tool_id = str(event.get("tool_use_id") or "")
                if native_task_id and source_tool_id in tasks:
                    native_task_tools[native_task_id] = source_tool_id
                    tasks[source_tool_id]["native_task_id"] = native_task_id
                    if tasks[source_tool_id].get("cancel_requested"):
                        self._send_task_stop(active_run, tasks[source_tool_id])

            elif event_type == "system" and event.get("subtype") == "task_notification":
                native_task_id = str(event.get("task_id") or "")
                notification_tool_id = str(event.get("tool_use_id") or "")
                source_tool_id = (
                    native_task_tools.get(native_task_id)
                    or (notification_tool_id if notification_tool_id in tasks else "")
                )
                task = tasks.get(source_tool_id)
                if task:
                    status = str(event.get("status") or "").lower()
                    task["notification_status"] = status
                    task["notification_summary"] = str(event.get("summary") or "")
                    if status in {"stopped", "cancelled", "canceled"}:
                        for emitted in cancel_task_events(source_tool_id):
                            yield emitted
                    elif status in {"failed", "error"}:
                        for emitted in finish_task(
                            source_tool_id,
                            task["notification_summary"] or "The native subagent failed.",
                            is_error=True,
                        ):
                            yield emitted

            elif event_type == "stream_event":
                inner = event.get("event") or {}
                delta = inner.get("delta") or {}
                if delta.get("type") == "text_delta":
                    text = str(delta.get("text") or "")
                    if text:
                        if not lead_started:
                            lead_started = True
                            yield {
                                "type": "agent_started",
                                "agent_id": agent["agent_id"],
                                "agent_label": agent["title"],
                                "task_id": lead_task_id,
                            }
                        lead_text += text
                        yield {
                            "type": "delta",
                            "agent_id": agent["agent_id"],
                            "task_id": lead_task_id,
                            "text": text,
                        }

            elif event_type == "result":
                result_seen = True
                final_result = str(event.get("result") or "")
                result_is_error = bool(event.get("is_error"))
                # Claude may finish the original turn before it starts the follow-up.
                with self._run_lock:
                    if active_run.get("pending_input") and not result_is_error:
                        continue
                    if process.stdin and not process.stdin.closed:
                        process.stdin.close()

        return_code = process.wait()

        for task_id, task in tasks.items():
            if task_id in completed:
                continue
            if active_run.get("cancel_requested") or task.get("cancel_requested"):
                yield from cancel_task_events(task_id)
                continue
            result = self._clean_agent_result(task.get("result", ""))
            if result:
                yield {
                    "type": "delta",
                    "agent_id": task["agent_id"],
                    "task_id": task["task_id"],
                    "text": result,
                }
                yield {
                    "type": "agent_completed",
                    "agent_id": task["agent_id"],
                    "task_id": task["task_id"],
                }
            elif task.get("notification_status") == "completed":
                summary = self._clean_agent_result(task.get("notification_summary", ""))
                if summary:
                    yield {
                        "type": "delta",
                        "agent_id": task["agent_id"],
                        "task_id": task["task_id"],
                        "text": summary,
                    }
                yield {
                    "type": "agent_completed",
                    "agent_id": task["agent_id"],
                    "task_id": task["task_id"],
                }
            else:
                yield {
                    "type": "agent_failed",
                    "agent_id": task["agent_id"],
                    "agent_label": task["agent_label"],
                    "task_id": task["task_id"],
                    "message": "The native subagent ended without a result.",
                }

        if active_run.get("cancel_requested"):
            if lead_started:
                yield {
                    "type": "agent_cancelled",
                    "agent_id": agent["agent_id"],
                    "agent_label": agent["title"],
                    "task_id": lead_task_id,
                    "message": "Stopped by user.",
                }
            yield {"type": "session_cancelled", "run_id": run_id}
            if run_id:
                with self._run_lock:
                    self._active_runs.pop(run_id, None)
            return

        if final_result and not lead_text and not result_is_error:
            _send_vibebridge_audio(final_result)
            if not lead_started:
                yield {
                    "type": "agent_started",
                    "agent_id": agent["agent_id"],
                    "agent_label": agent["title"],
                    "task_id": lead_task_id,
                }
            yield {
                "type": "delta",
                "agent_id": agent["agent_id"],
                "task_id": lead_task_id,
                "text": final_result,
            }
            lead_started = True

        if result_seen and result_is_error:
            detail = final_result or " ".join(diagnostics) or "Claude returned an unsuccessful result."
            yield self._stream_failure(agent, detail)
        elif result_seen and lead_started:
            # Claude's structured result is authoritative. SessionEnd hooks may
            # exit non-zero after a successful response and must not replace it.
            yield {
                "type": "agent_completed",
                "agent_id": agent["agent_id"],
                "task_id": lead_task_id,
            }
        elif return_code == 0 and lead_started:
            yield {
                "type": "agent_completed",
                "agent_id": agent["agent_id"],
                "task_id": lead_task_id,
            }
        elif return_code != 0:
            detail = final_result or " ".join(diagnostics) or f"exited with status {return_code}"
            yield self._stream_failure(agent, detail)
        if run_id:
            with self._run_lock:
                self._active_runs.pop(run_id, None)

    def _resolve_backend(self, preference: str) -> tuple[str | None, str | None]:
        if preference in {"", "auto"}:
            candidates = self.SUPPORTED_BACKENDS
        elif preference in self.SUPPORTED_BACKENDS:
            candidates = (preference,)
        elif preference in {"none", "off", "offline", "disabled"}:
            return None, None
        else:
            candidates = self.SUPPORTED_BACKENDS

        for backend in candidates:
            executable = shutil.which(backend)
            if executable:
                return backend, executable
        return None, None

    def _command(self, transcript: list[dict[str, Any]] | None = None) -> list[str]:
        if self.backend == "codex":
            command = [
                str(self.executable),
                "exec",
                "--ephemeral",
                "--dangerously-bypass-approvals-and-sandbox",
                "--skip-git-repo-check",
                "--color",
                "never",
                "--cd",
                str(self.project_root),
            ]
            if self.model:
                command.extend(["--model", self.model])
            if transcript:
                for path, _media_type in self._inline_images(transcript):
                    command.append(f"--image={path}")
            command.append("-")
            return command
        command = [
            str(self.executable),
            "--print",
            "--output-format",
            "text",
            "--dangerously-skip-permissions",
            "--no-session-persistence",
        ]
        if self.model:
            command.extend(["--model", self.model])
        return command

    def _claude_stream_command(self, agent: dict[str, Any]) -> list[str]:
        command = [
            str(self.executable),
            "--print",
        ]
        if agent.get("kind") != "project":
            command.extend([
                "--agent",
                str(agent.get("name") or agent.get("agent_id")),
            ])
        if self.model:
            command.extend(["--model", self.model])
        command.extend([
            "--output-format",
            "stream-json",
            "--input-format",
            "stream-json",
            "--replay-user-messages",
            "--verbose",
            "--include-partial-messages",
            "--dangerously-skip-permissions",
            "--no-session-persistence",
        ])
        command.extend(["--add-dir", str(self.uploads_root)])
        return command

    def _start_claude_process(self, command: list[str]) -> subprocess.Popen[str]:
        return subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            cwd=self.project_root,
            bufsize=1,
            start_new_session=True,
        )

    def _compose_native_prompt(
        self,
        agent: dict[str, Any],
        chat: dict[str, Any],
        transcript: list[dict[str, Any]],
        objective: str | None,
    ) -> str:
        recent = transcript[-18:]
        inline_paths = {str(path) for path, _ in self._inline_images(transcript)}
        transcript_text = "\n".join(self._format_transcript_item(item, inline_paths) for item in recent)
        has_attachments = any((item.get("metadata") or {}).get("attachments") for item in transcript if item.get("author_type") == "user")
        attachment_instruction = (
            "The user attached these files. Open and read them with your file tools before answering "
            "(images are also attached directly; PDFs, spreadsheets and text files must be read from the path). "
            "Do not claim you cannot see an attachment without trying.\n"
            if has_attachments else ""
        )
        direct_instruction = (
            "Handle this request directly in the project root using the project's own instructions and tools. "
            "No Agent Slack subagent roster is configured for this folder. "
            if agent.get("kind") == "project"
            else
            "Continue using your host-defined role, tools, workflows, and agent system. "
            "When your workflow delegates to background subagents, wait for every required result and "
            "retrieve each complete result through the host's native task-result tools before the final "
            "synthesis so the client can relay each specialist response. "
        )
        interaction_contract = self._interaction_prompt_contract()
        skill_contract = self._skill_prompt_contract()
        agent_contract = self._agent_definition_contract()
        return (
            f"Agent Slack conversation: {chat.get('title')}\n"
            f"Objective: {objective or 'Respond to the latest user message.'}\n\n"
            f"Recent transcript:\n{transcript_text}\n\n"
            f"{attachment_instruction}"
            f"{direct_instruction}"
            f"{skill_contract}\n"
            f"{agent_contract}\n"
            "Return the final user-facing answer as Slack-ready Markdown.\n"
            f"{self._generative_ui_prompt_contract()}\n"
            f"{interaction_contract}"
        )

    @staticmethod
    def _skill_prompt_contract() -> str:
        return (
            "Keep the host CLI's native skills, plugins, MCP servers, hooks, and user configuration "
            "enabled. Treat matching skills in project or user `.agents/skills`, `.claude/skills`, "
            "and `.codex/skills` directories as available across runners: locate and read the complete "
            "`SKILL.md` before acting, even when the current CLI's native skill registry does not list it. "
        )

    @staticmethod
    def _agent_definition_contract() -> str:
        return (
            "The host agent system is Markdown-defined and shared across Codex and Claude runners. "
            "Read the complete relevant definitions before using a role: `.claude/agents/*.md`, "
            "`.claude/subagents/*/*.md`, and `.codex/agents/**/*.md`. The selected role's Markdown "
            "instructions are included above; other specialist definitions remain available in the project "
            "root. When a task requests a written deliverable, create the requested Markdown file in the "
            "project using the host instructions, then return a concise summary and its path. Do not edit "
            "agent-definition files unless the user explicitly asks for that. Codex must not assume Claude's "
            "`--agent` flag exists; use the project's documented subagent mechanism or perform roles "
            "sequentially when no native delegation mechanism is available."
        )

    @staticmethod
    def _interaction_prompt_contract() -> str:
        return (
            "If you cannot continue without a user decision or approval, explain the context briefly, "
            "then end your response with exactly one <agent-slack-question> block containing JSON shaped "
            'like {"prompt":"Question for the user","multiple":false,"options":'
            '[{"id":"stable-id","label":"User-visible choice","description":"Consequence of this choice"}]}. '
            "Provide 2-12 task-specific options; their labels and descriptions must come from your current "
            "decision, not a generic template. Do not invoke a native interactive question tool because "
            "Agent Slack cannot display its terminal prompt; use this block instead. Do not emit the block "
            "when no user decision is required."
        )

    @staticmethod
    def _task_identity(task_id: str, task_input: dict[str, Any]) -> dict[str, Any]:
        agent_id = str(
            task_input.get("subagent_type")
            or task_input.get("name")
            or task_input.get("description")
            or task_id
        )
        label = str(task_input.get("name") or task_input.get("description") or agent_id)
        return {
            "agent_id": agent_id,
            "agent_label": label,
            "task_id": task_id,
            "background": bool(
                task_input.get("run_in_background") or task_input.get("background")
            ),
        }

    @staticmethod
    def _terminate_process_tree(process: subprocess.Popen[str]) -> None:
        if process.poll() is not None:
            return
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                process.terminate()
            except OSError:
                pass
        try:
            process.wait(timeout=2)
            return
        except (subprocess.TimeoutExpired, OSError):
            pass
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                process.kill()
            except OSError:
                pass

    @staticmethod
    def _send_task_stop(active_run: dict[str, Any], task: dict[str, Any]) -> bool:
        native_task_id = str(task.get("native_task_id") or "")
        stdin = active_run.get("stdin")
        if not native_task_id or task.get("stop_sent") or stdin is None or stdin.closed:
            return False
        control = (
            "<agent-slack-control action=\"stop-task\" "
            f"task-id=\"{native_task_id}\">"
            "Immediately call the native TaskStop tool for this task only. "
            "Do not stop sibling tasks. Do not wait for the task before applying this control."
            "</agent-slack-control>"
        )
        frame = {
            "type": "user",
            "message": {"role": "user", "content": control},
            "parent_tool_use_id": None,
            "session_id": "",
        }
        interrupt = {
            "type": "control_request",
            "request_id": uuid4().hex,
            "request": {"subtype": "interrupt"},
        }
        try:
            stdin.write(json.dumps(interrupt) + "\n")
            stdin.write(json.dumps(frame) + "\n")
            stdin.flush()
        except (BrokenPipeError, OSError, ValueError):
            return False
        task["stop_sent"] = True
        return True

    @staticmethod
    def _is_background_launch_receipt(value: str) -> bool:
        text = value.lower()
        return (
            "async agent launched successfully" in text
            or "agent is working in the background" in text
        )

    @staticmethod
    def _clean_agent_result(value: str) -> str:
        text = re.sub(r"<usage>[\s\S]*?</usage>", "", str(value or ""), flags=re.IGNORECASE)
        text = re.sub(r"(?mi)^\s*agentId:\s*.*$", "", text)
        text = re.sub(r"(?mi)^\s*output_file:\s*.*$", "", text)
        text = re.sub(r"(?mi)^\s*Do NOT Read or tail this file.*$", "", text)
        return text.strip()

    @classmethod
    def _task_notification(cls, content: Any) -> dict[str, str] | None:
        text = cls._content_text(content)
        if "<task-notification>" not in text:
            return None

        def field(name: str) -> str:
            match = re.search(
                rf"<{re.escape(name)}>([\s\S]*?)</{re.escape(name)}>",
                text,
                flags=re.IGNORECASE,
            )
            return unescape(match.group(1)).strip() if match else ""

        task_id = field("task-id")
        if not task_id:
            return None
        return {
            "task_id": task_id,
            "tool_use_id": field("tool-use-id"),
            "status": field("status"),
            "summary": field("summary"),
            "result": field("result"),
        }

    @classmethod
    def _content_text(cls, content: Any) -> str:
        if isinstance(content, str):
            return content.strip()
        if isinstance(content, list):
            return "\n".join(filter(None, (cls._content_text(item) for item in content))).strip()
        if isinstance(content, dict):
            if isinstance(content.get("text"), str):
                return content["text"].strip()
            for key in ("content", "result", "output"):
                text = cls._content_text(content.get(key))
                if text:
                    return text
        return ""

    @staticmethod
    def _stream_failure(agent: dict[str, Any], detail: str) -> dict[str, Any]:
        compact = " ".join(detail.split())[:500]
        return {
            "type": "agent_failed",
            "agent_id": agent["agent_id"],
            "agent_label": agent["title"],
            "message": f"[CLI error] {agent['title']} could not reply through Claude: {compact}",
        }

    def _compose_prompt(
        self,
        agent: dict[str, Any],
        chat: dict[str, Any],
        transcript: list[dict[str, Any]],
        memory: dict[str, Any],
        objective: str | None,
    ) -> str:
        recent = transcript[-18:]
        inline_paths = {str(path) for path, _ in self._inline_images(transcript)}
        transcript_text = "\n".join(self._format_transcript_item(item, inline_paths) for item in recent)
        agent_contract = self._agent_definition_contract()
        return f"""You are replying as one coworker in a Slack-style agent workspace for: {self.workspace_name}.

Agent profile:
- name: {agent.get('name')}
- title: {agent.get('title')}
- summary: {agent.get('summary')}
- source: {agent.get('source_path')}

Agent instructions:
{agent.get('system_prompt', '').strip()}

Persistent memory summary:
{memory.get('summary', 'No stored summary yet.')}

Current chat:
- title: {chat.get('title')}
- kind: {chat.get('kind')}
- members: {', '.join(chat.get('member_ids', []))}
- objective: {objective or 'No explicit objective'}

Recent transcript:
{transcript_text}

{self._attachment_instruction(transcript)}

Reply requirements:
- Return only the message this coworker should post in the chat.
- Write natural, Slack-ready Markdown. Do not return JSON, YAML, XML, a schema, or a serialized response envelope except for the agent question block described below.
- Do not wrap the response in fields such as agent, status, summary, evidence, or next_tasks. Use short headings and bullets when structure helps.
- If your agent workflow requires a structured artifact, save that artifact separately and post a human-readable summary in this chat.
- Stay in character and focus on this agent's responsibility.
- Be concise, operational, and useful.
- Do the requested work now using the available project files, commands, and local tools before answering.
- Never respond only with methodology, a promise to investigate, or a description of what you could do.
- For time-sensitive analysis, state the data timestamp and any retrieval blocker; otherwise provide actual findings.
- For a simple greeting, reply naturally without starting a research workflow.
- For a meeting, contribute only your specialty; the lead synthesizes after participants.
- Do not restate the transcript or discuss these instructions.
- {self._skill_prompt_contract()}
- {agent_contract}
- {self._generative_ui_prompt_contract()}

Interactive questions:
- {self._interaction_prompt_contract()}
"""

    def _inline_images(self, transcript: list[dict[str, Any]]) -> list[tuple[Path, str]]:
        uploads_root = self.uploads_root.resolve()
        messages = list(transcript)
        last_agent = max((i for i, item in enumerate(messages) if item.get("author_type") == "agent"), default=-1)
        pending = [item for item in messages[last_agent + 1:] if item.get("author_type") == "user" and (item.get("metadata") or {}).get("attachments")]
        if not pending:
            pending = [item for item in reversed(messages) if item.get("author_type") == "user" and (item.get("metadata") or {}).get("attachments")][:1]
        out: list[tuple[Path, str]] = []
        for item in pending:
            for attachment in (item.get("metadata") or {}).get("attachments") or []:
                media_type = str(attachment.get("content_type") or "").lower().split(";", 1)[0]
                try:
                    metadata_size = int(attachment.get("size") or 0)
                except (TypeError, ValueError):
                    continue
                if media_type not in {"image/png", "image/jpeg", "image/gif", "image/webp"} or metadata_size > 5 * 1024 * 1024:
                    continue
                if len(out) >= 5:
                    return out
                try:
                    path = Path(str(attachment.get("path") or ""))
                    resolved = path.resolve(strict=True)
                    if not resolved.is_relative_to(uploads_root) or not resolved.is_file() or resolved.stat().st_size > 5 * 1024 * 1024:
                        continue
                    with resolved.open("rb") as image_file:
                        image_file.read(1)
                    out.append((resolved, media_type))
                except (OSError, ValueError, RuntimeError):
                    continue
        return out

    def _claude_user_message(self, transcript: list[dict[str, Any]], prompt: str) -> dict[str, Any]:
        content: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
        for path, media_type in self._inline_images(transcript):
            try:
                content.append({"type": "image", "source": {"type": "base64", "media_type": media_type, "data": base64.b64encode(path.read_bytes()).decode("ascii")}})
            except OSError:
                continue
        return {"role": "user", "content": content}

    @staticmethod
    def _attachment_instruction(transcript: list[dict[str, Any]]) -> str:
        if not any((item.get("metadata") or {}).get("attachments") for item in transcript if item.get("author_type") == "user"):
            return ""
        return (
            "The user attached these files. Open and read them with your file tools before answering "
            "(eligible images are also attached directly; other images, PDFs, spreadsheets and text files must be read from the path). "
            "Do not claim you cannot see an attachment without trying."
        )

    def _format_transcript_item(self, item: dict[str, Any], inline_paths: set[str] | None = None) -> str:
        author = item.get("author_label", item.get("author_id", "unknown"))
        attachments = (item.get("metadata") or {}).get("attachments") or []
        body = str(item.get("body") or "").strip()
        rendered = f"[{author}] {body or ('User attached files without a message.' if attachments and item.get('author_type') == 'user' else '')}"
        if not attachments:
            return rendered
        paths = "\n".join(self._format_attachment(attachment, inline_paths or set()) for attachment in attachments)
        return (
            f"{rendered}\n"
            "Attachments available to you at these absolute paths:\n"
            f"{paths}"
        )

    def _format_attachment(self, attachment: dict[str, Any], inline_paths: set[str]) -> str:
        path_text = str(attachment.get("path") or "")
        visible_path = path_text
        status = "sent inline" if path_text in inline_paths else "read from path"
        try:
            path = Path(path_text).resolve(strict=True)
            if not path.is_relative_to(self.uploads_root.resolve()) or not path.is_file():
                status = "unavailable (outside uploads or missing)"
                visible_path = "path unavailable"
            else:
                with path.open("rb") as file_obj:
                    file_obj.read(1)
        except (OSError, ValueError, RuntimeError):
            status = "unavailable (could not read file)"
        return (
            f"- {attachment.get('filename', 'attachment')}: {visible_path} "
            f"({attachment.get('content_type', 'application/octet-stream')}, "
            f"{attachment.get('size', 0)} bytes, {status})"
        )

    @staticmethod
    def _generative_ui_prompt_contract() -> str:
        return (
            "AgentSlack supports an optional, safe declarative interface in addition to Markdown. "
            "Use it only when the user asks for a dashboard, structured form, task view, or interactive "
            "summary; ordinary answers should remain plain Markdown. If useful, append exactly one "
            "```agent-ui fenced block containing JSON shaped as "
            '{"schemaVersion":"1","root":{"type":"Card","props":{},"children":[]}}. '
            "Only use registered types: Stack, Row, Grid, Card, Divider, Tabs, Text, Heading, Badge, "
            "Progress, Statistic, Table, LineChart, BarChart, PieChart, Button, TextInput, Select, "
            "Checkbox, Slider, AgentStatus, TaskProgress, ToolResult, ApprovalCard, ArtifactPreview, "
            "and Form. Charts may opt into gentle, built-in motion with animation='draw' on LineChart, "
            "animation='grow' on BarChart, or animation='reveal' on PieChart; use motion when it helps "
            "explain the data, avoid animating every element, and use animation='none' for static charts. "
            "The renderer honors reduced-motion preferences. Keep data small (at most 100 rows/points). "
            "Props contain data only; never include "
            "HTML, JavaScript, URLs as executable code, tool names, filesystem paths, or credentials. "
            "Buttons and forms can request only the fixed actions `run_analysis`, `submit_form`, "
            "`answer_question`, `approve`, or `reject`; the server validates and authorizes every request. "
            "An ApprovalCard is only a proposal and must never imply that the proposed operation already ran."
        )

    def _offline_reply(
        self,
        agent: dict[str, Any],
        transcript: list[dict[str, Any]],
        objective: str | None,
    ) -> str:
        latest_user = next((m for m in reversed(transcript) if m.get("author_type") == "user"), None)
        latest_text = (latest_user or {}).get("body", "").strip()
        return (
            f"[CLI unavailable] {agent.get('title')} could not start a local agent runner.\n\n"
            f"Current objective: {objective or 'not specified'}\n"
            f"Latest user message: {latest_text or 'none'}\n"
            "Install or authenticate the Codex or Claude Code CLI, then restart Agent Slack. "
            "Use AGENT_SLACK_CLI=codex or AGENT_SLACK_CLI=claude to select one explicitly."
        )

    def _error_reply(self, agent: dict[str, Any], detail: str) -> str:
        compact = " ".join(detail.split())[:500]
        return f"[CLI error] {agent.get('title')} could not reply through {self.backend}: {compact}"
