from __future__ import annotations

import re
import threading
import time
import uuid
from typing import Any


PLAN_MODES = {"auto", "default", "acceptEdits"}
INTERACTIVE_TOOLS = {"AskUserQuestion", "ExitPlanMode"}


class PermissionStore:
    def __init__(self):
        self.lock = threading.RLock()
        self.records: dict[str, dict[str, Any]] = {}
        self.events: dict[str, threading.Event] = {}

    @staticmethod
    def _safe_input(value: Any, key: str = "") -> Any:
        if re.search(r"token|password|secret|api[_-]?key|credential", key, re.I):
            return "[REDACTED]"
        if isinstance(value, dict):
            return {str(k)[:100]: PermissionStore._safe_input(v, str(k)) for k, v in value.items()}
        if isinstance(value, list):
            return [PermissionStore._safe_input(v) for v in value[:100]]
        if isinstance(value, str):
            return value[:4096]
        if value is None or isinstance(value, (bool, int, float)):
            return value
        return str(value)[:4096]

    def create(self, event: dict, source: str) -> dict:
        now = time.time()
        with self.lock:
            self._prune(now)
            pending = [r for r in self.records.values() if r["status"] == "pending"]
            for record in sorted(pending, key=lambda r: r["created"])[:max(0, len(pending) - 49)]:
                record["status"] = "expired"
                self.events[record["request_id"]].set()
            rid = str(uuid.uuid4())
            hook = event.get("tool_name") or event.get("toolName") or event.get("tool") or "Tool"
            data = event.get("tool_input") or event.get("toolInput") or event.get("tool_input_json") or {}
            record = {"request_id": rid, "source": source, "session_id": str(event.get("session_id") or event.get("sessionId") or event.get("thread_id") or "")[:200], "cwd": str(event.get("cwd") or event.get("working_directory") or "")[:1000], "tool_name": str(hook)[:120], "tool_input": self._safe_input(data), "created": now, "expires": now + (550 if str(hook) in INTERACTIVE_TOOLS else 110), "status": "pending"}
            # Review the complete plan that the hook will return. Ingress already caps the request at 64 KiB.
            if hook == "ExitPlanMode" and isinstance(data, dict) and isinstance(data.get("plan"), str):
                record["tool_input"]["plan"] = data["plan"]
            if hook == "ExitPlanMode" and source == "claude":
                options = event.get("plan_options")
                record["plan_options"] = [
                    {"label": opt["label"][:160], "mode": opt.get("mode") if opt.get("mode") in PLAN_MODES else None}
                    for opt in (options[:10] if isinstance(options, list) else [])
                    if isinstance(opt, dict) and isinstance(opt.get("label"), str) and opt["label"].strip()
                    and isinstance(opt.get("mode"), (str, type(None)))
                ]
            if hook == "Bash" and source == "claude":
                options = event.get("bash_options")
                record["bash_options"] = [
                    {"label": opt["label"], "action": opt.get("action")}
                    for opt in (options[:10] if isinstance(options, list) else [])
                    if isinstance(opt, dict) and isinstance(opt.get("label"), str) and 0 < len(opt["label"]) <= 2048
                    and opt.get("action") in ("once", "deny", "auto", "remember", None)
                ]
                if record["bash_options"] and isinstance(data, dict) and isinstance(data.get("command"), str):
                    record["tool_input"]["command"] = data["command"]
            self.records[rid] = record
            self.events[rid] = threading.Event()
            return dict(record)

    def _prune(self, now):
        for rid, record in list(self.records.items()):
            if record["status"] == "pending" and record["expires"] <= now:
                record["status"] = "expired"
                self.events[rid].set()
            elif record["status"] != "pending" and now - record.get("resolved_at", record["expires"]) > 600:
                self.records.pop(rid, None)
                self.events.pop(rid, None)

    def wait(self, rid: str, seconds: float) -> dict:
        with self.lock:
            event = self.events.get(rid)
        if event:
            event.wait(max(0, seconds))
        with self.lock:
            record = self.records.get(rid)
            if not record or record["status"] != "resolved":
                return {"decision": "none"}
            result = {"decision": record["decision"], "reason": record.get("reason", "")}
            if record.get("mode"): result["mode"] = record["mode"]
            if record.get("answers"): result["answers"] = record["answers"]
            return result

    @staticmethod
    def _clean_answers(answers: Any) -> dict[str, str]:
        if not isinstance(answers, dict):
            return {}
        return {str(k)[:1000]: str(v)[:4096] for k, v in list(answers.items())[:20] if str(v).strip()}

    def is_pending(self, rid: str) -> bool:
        with self.lock:
            record = self.records.get(rid)
            return bool(record and record["status"] == "pending")

    def finish(self, event: dict) -> int:
        """The agent ran this tool, so a still-pending request for it was answered somewhere else (the terminal)."""
        tool = str(event.get("tool_name") or event.get("toolName") or "")[:120]
        session = str(event.get("session_id") or event.get("sessionId") or "")[:200]
        closed = 0
        with self.lock:
            for record in self.records.values():
                if record["status"] != "pending" or record["tool_name"] != tool:
                    continue
                if session and record["session_id"] and record["session_id"] != session:
                    continue
                record.update(status="expired", resolved_at=time.time())
                self.events[record["request_id"]].set()
                closed += 1
        return closed

    def cancel(self, rid: str) -> None:
        """The hook process went away (the prompt was answered in the terminal or the agent moved on)."""
        with self.lock:
            record = self.records.get(rid)
            if record and record["status"] == "pending":
                record.update(status="expired", resolved_at=time.time())
                self.events[rid].set()

    def decide(self, rid: str, decision: str, reason: str = "", answers: Any = None, mode: str = "") -> tuple[int, dict]:
        with self.lock:
            self._prune(time.time())
            record = self.records.get(rid)
            if not record: return 404, {"error": "Permission request not found"}
            if record["status"] != "pending": return 409, {"error": "Permission request is already resolved or expired"}
            cleaned = self._clean_answers(answers)
            if decision == "allow" and record["tool_name"] == "AskUserQuestion":
                data = record["tool_input"]
                questions = data.get("questions") if isinstance(data, dict) else None
                if not isinstance(questions, list) or not questions:
                    return 400, {"error": "Question details are missing"}
                titles = [q.get("question") for q in questions if isinstance(q, dict)]
                if (len(cleaned) != len(questions) or len(titles) != len(questions)
                        or any(not isinstance(t, str) or t not in cleaned for t in titles)
                        or len(set(titles)) != len(questions)):
                    return 400, {"error": "An answer is required for each question"}
            if decision == "allow" and "plan_options" in record:
                options = record["plan_options"]
                if (options or mode) and not any(mode and opt["mode"] == mode for opt in options):
                    return 400, {"error": "This option is unavailable for this plan. Refresh the request."}
            if decision == "allow" and "bash_options" in record and mode:
                if mode not in ("auto", "remember") or not any(opt["action"] == mode for opt in record["bash_options"]):
                    return 400, {"error": "This option is unavailable for this command."}
                record["mode"] = mode
            record.update(status="resolved", decision=decision, reason=str(reason)[:1000], resolved_at=time.time())
            # ExitPlanMode: keep the selected session mode separate from the plan input.
            if decision == "allow" and record["tool_name"] == "ExitPlanMode" and mode in PLAN_MODES: record["mode"] = mode
            if cleaned: record["answers"] = cleaned
            self.events[rid].set()
            return 200, {"ok": True, "request_id": rid}

    def list(self) -> list[dict]:
        with self.lock:
            self._prune(time.time())
            records = sorted(self.records.values(), key=lambda r: r["created"], reverse=True)
            return [{k: v for k, v in record.items() if k != "decision" or record["status"] == "resolved"} for record in records[:20]]


store = PermissionStore()
