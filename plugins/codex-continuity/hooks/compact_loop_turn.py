#!/usr/bin/env python3
"""Compact after an explicit loop handoff event."""
import argparse
import hashlib
import importlib.util
import json
import re
import sys
from pathlib import Path


SPEC = importlib.util.spec_from_file_location("compact_after_loop", Path(__file__).with_name("compact_after_loop.py"))
COMPACT = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(COMPACT)
MARKERS = COMPACT.ROOT / "turns"
ROLES = ("agent-loop", "dev-loop")
EXCLUSIONS = {"polling", "blocked", "manual_stop"}
OUTCOMES = {"agent-loop": {"dispatched", "rerouted", "closed", "reconciled"}, "dev-loop": {"handed_off"}}
STATE_FILE = Path("docs/.loop-state.json")
SIGNAL_FILES = ("docs/.pending-task.json", "docs/.agent-done.json", "docs/.loop-state.json", "docs/work-state.md")
MISSING = "missing"


def prompt_role(event):
    prompt = event.get("prompt") or ""
    skill = re.search(r"\[\$(agent-loop|dev-loop)\]\(", prompt)
    if skill:
        return skill.group(1)
    if "<heartbeat" in prompt:
        automation = re.search(r"<automation_id>[^<]*\b(agent-loop|dev-loop)\b[^<]*</automation_id>", prompt, re.IGNORECASE)
        if automation:
            return automation.group(1).lower()
        declared = re.search(r"(?:你是|you are)[^\n<]{0,200}\b(agent-loop|dev-loop)\b", prompt, re.IGNORECASE)
        if declared:
            return declared.group(1).lower()
    return None


def heartbeat_prompt(prompt):
    return bool(
        re.match(r"^\s*<heartbeat\b", prompt or "", re.IGNORECASE)
        and re.search(r"<automation_id>[^<]+</automation_id>", prompt or "", re.IGNORECASE)
    )


def marker_path(thread_id, turn_id):
    if not COMPACT.valid_thread_id(thread_id) or not COMPACT.valid_thread_id(turn_id):
        raise ValueError("invalid thread or turn id")
    return MARKERS / thread_id / (turn_id + ".json")


def state_fingerprint(cwd):
    path = Path(cwd).resolve() / STATE_FILE
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else MISSING


def signal_fingerprint(cwd):
    root = Path(cwd).resolve()
    digest = hashlib.sha256()
    for relative in SIGNAL_FILES:
        path = root / relative
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        if path.is_file():
            digest.update(path.read_bytes())
        else:
            digest.update(MISSING.encode("ascii"))
        digest.update(b"\0")
    return digest.hexdigest()


def read_checkpoint(thread_id):
    path = Path.home() / ".codex" / "recovery" / thread_id / "checkpoint.json"
    if not path.is_file():
        path = Path(__import__("tempfile").gettempdir()) / ("codex-recovery-{}".format(__import__("os").getuid())) / thread_id / "checkpoint.json"
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError):
        return None
    if not isinstance(value, dict) or value.get("session_id") not in (None, thread_id):
        return None
    return value


def foreground_checkpoint(cwd, thread_id):
    """Return an unfinished checkpoint for this thread, if one exists."""
    value = read_checkpoint(thread_id)
    return value if value and value.get("status") in {"active", "waiting_user", "blocked"} else None


def read_signal(cwd, relative):
    try:
        value = COMPACT.read_json(Path(cwd) / relative)
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, json.JSONDecodeError):
        return {}


def handoff_identity(value):
    if not isinstance(value, dict) or not isinstance(value.get("handoff_id"), str) or not value["handoff_id"]:
        return None
    generation = value.get("generation")
    tasks = value.get("tasks") or [value]
    if type(generation) is not int or generation < 0 or not isinstance(tasks, list):
        return None
    normalized = []
    for task in tasks:
        if (not isinstance(task, dict) or not all(isinstance(task.get(k), str) and task[k] for k in ("task", "path"))
                or type(task.get("revision")) is not int or task["revision"] < 0):
            return None
        normalized.append({k: task[k] for k in ("task", "path", "revision")})
    claim = value.get("claim_token")
    if claim is not None and not isinstance(claim, str):
        return None
    return {"handoff_id": value["handoff_id"], "generation": generation,
            "tasks": sorted(normalized, key=lambda t: (t["task"], t["path"], t["revision"])),
            "claim_hash": hashlib.sha256(claim.encode()).hexdigest() if claim else None}


def concurrent_reconciliation(marker):
    """A matched delivery advanced elsewhere while this turn safely settled."""
    source = marker.get("acceptance_source")
    if marker.get("role") != "agent-loop" or not source:
        return False
    checkpoint = read_checkpoint(marker["thread_id"])
    if (not checkpoint or checkpoint.get("status") != "complete" or not checkpoint.get("completed_steps")
            or checkpoint.get("updated_at", "") <= marker["registered_at"]):
        return False
    current = read_signal(marker["cwd"], STATE_FILE).get("current_handoff") or {}
    successor = handoff_identity(current)
    pending = handoff_identity(read_signal(marker["cwd"], "docs/.pending-task.json"))
    done = read_signal(marker["cwd"], "docs/.agent-done.json")
    return bool(
        successor and successor == pending and current.get("status") in {"pending", "running"}
        and (current["status"] != "running" or successor["claim_hash"])
        and successor["generation"] > source["generation"]
        and current.get("source_handoff_id") == source["handoff_id"]
        and current.get("source_generation") == source["generation"]
        and done.get("status") == "consumed" and handoff_identity(done) == source
    )


def terminal_workflow_state(cwd):
    root = Path(cwd).resolve()
    state = root / STATE_FILE
    if state.is_file():
        try:
            value = json.loads(state.read_text(encoding="utf-8"))
            text = json.dumps(value, ensure_ascii=False).lower()
            if any(token in text for token in ('"status": "closed"', '"status": "completed"', '"status": "done"', '"development_status": "completed"', '"development_status": "done"')):
                return True
        except (OSError, ValueError, json.JSONDecodeError):
            return False
    work_state = root / "docs" / "work-state.md"
    if work_state.is_file():
        try:
            return bool(re.search(r"(?im)\b(workflow|version)\b[^\n]*(?:complete|completed|done|closed|passed)\b", work_state.read_text(encoding="utf-8")))
        except OSError:
            return False
    return False


def blocked_acceptance_revision(cwd):
    """Return true only for a recorded same-task acceptance revision blocker."""
    root = Path(cwd).resolve()
    state = root / STATE_FILE
    if not state.is_file():
        return False
    try:
        value = json.loads(state.read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError):
        return False
    handoff = value.get("current_handoff") or {}
    tasks = handoff.get("tasks") or []
    if not any(isinstance(item, dict) and isinstance(item.get("revision"), int) and item["revision"] > 0 for item in tasks):
        return False
    loop = value.get("agent_loop") or {}
    if loop.get("status") != "blocked" or not loop.get("blocker"):
        return False
    acceptance = root / "docs" / "acceptance"
    if not acceptance.is_dir():
        return False
    for path in acceptance.glob("*.md"):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        if re.search(r"(?:验收|acceptance).*(?:revision|修复)|(?:revision|修复).*(?:验收|acceptance)", text, re.IGNORECASE):
            return True
    return False


def register(event):
    if heartbeat_prompt(event.get("prompt")) and COMPACT.active_compaction(event["session_id"]):
        return {"decision": "block", "reason": "Heartbeat skipped while automatic compaction is active."}
    if heartbeat_prompt(event.get("prompt")):
        checkpoint = foreground_checkpoint(event["cwd"], event["session_id"])
        if checkpoint:
            return {"decision": "block", "reason": "Heartbeat skipped while foreground checkpoint is unfinished.",
                    "checkpoint_status": checkpoint.get("status"), "next_action": checkpoint.get("next_action")}
    marker = {
        "schema_version": 1,
        "thread_id": event["session_id"],
        "turn_id": event["turn_id"],
        "cwd": str(Path(event["cwd"]).resolve()),
        "loop_state_before": state_fingerprint(event["cwd"]),
        "signal_fingerprint_before": signal_fingerprint(event["cwd"]),
        "registered_at": COMPACT.now(),
    }
    role = prompt_role(event)
    marker["heartbeat"] = heartbeat_prompt(event.get("prompt"))
    if role:
        marker["role"] = role
    if role == "agent-loop":
        handoff = read_signal(event["cwd"], STATE_FILE).get("current_handoff") or {}
        done = read_signal(event["cwd"], "docs/.agent-done.json")
        identity = handoff_identity(handoff)
        if (identity and identity["claim_hash"] and handoff.get("status") == "awaiting_acceptance"
                and done.get("status") not in (None, "stale", "consumed") and handoff_identity(done) == identity):
            marker["acceptance_source"] = identity
    COMPACT.atomic_json(marker_path(marker["thread_id"], marker["turn_id"]), marker)
    return {"continue": True}


def exclude(role, reason, event):
    if reason not in EXCLUSIONS:
        raise ValueError("unsupported exclusion")
    path = marker_path(event["session_id"], event["turn_id"])
    marker = COMPACT.read_json(path) if path.is_file() else {
        "schema_version": 1,
        "thread_id": event["session_id"],
        "turn_id": event["turn_id"],
        "role": role,
        "cwd": str(Path(event["cwd"]).resolve()),
        "registered_at": COMPACT.now(),
    }
    if marker.get("role") not in (None, role):
        raise ValueError("loop role does not match registered turn")
    if role == "agent-loop" and reason == "blocked" and blocked_acceptance_revision(event["cwd"]):
        marker.update(role=role, completion="rerouted", completion_source="blocked_acceptance_revision", completed_at=COMPACT.now())
        COMPACT.atomic_json(path, marker)
        return {"completed": True, "outcome": "rerouted"}
    marker.update(role=role, exclusion=reason, excluded_at=COMPACT.now())
    COMPACT.atomic_json(path, marker)
    return {"excluded": True, "reason": reason}


def complete(role, outcome, event):
    if outcome not in OUTCOMES[role]:
        raise ValueError("unsupported completion outcome")
    path = marker_path(event["session_id"], event["turn_id"])
    marker = COMPACT.read_json(path) if path.is_file() else {
        "schema_version": 1,
        "thread_id": event["session_id"],
        "turn_id": event["turn_id"],
        "role": role,
        "cwd": str(Path(event["cwd"]).resolve()),
        "registered_at": COMPACT.now(),
    }
    if marker.get("role") not in (None, role):
        raise ValueError("loop role does not match registered turn")
    if outcome == "reconciled" and not concurrent_reconciliation(marker):
        raise ValueError("reconciled outcome requires verified concurrent handoff")
    marker.update(role=role, completion=outcome, completed_at=COMPACT.now())
    marker.pop("exclusion", None)
    COMPACT.atomic_json(path, marker)
    return {"completed": True, "outcome": outcome}


def record_from_tool(event):
    tool_input = event.get("tool_input")
    command = (tool_input.get("command") or tool_input.get("cmd") or "") if isinstance(tool_input, dict) else (tool_input if isinstance(tool_input, str) else "")
    excluded = re.search(
        r"compact_loop_turn\.py\s+exclude\s+--role\s+(agent-loop|dev-loop)\s+--reason\s+(polling|blocked|manual_stop)(?=\s|['\"]|$)",
        command,
    )
    if excluded:
        return exclude(excluded.group(1), excluded.group(2), event)
    completed = re.search(
        r"compact_loop_turn\.py\s+complete\s+--role\s+(agent-loop|dev-loop)\s+--outcome\s+(dispatched|rerouted|closed|reconciled|handed_off)(?=\s|['\"]|$)",
        command,
    )
    return complete(completed.group(1), completed.group(2), event) if completed else {"continue": True}


exclude_from_tool = record_from_tool


def _last_assistant_message(event):
    for key in ("last_assistant_message", "last_agent_message"):
        value = event.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _auto_completion(marker, event):
    """Infer a stable loop handoff when the agent omitted the CLI marker.

    This is deliberately narrow: require either a changed registered snapshot
    or, when heartbeat registration was skipped, a stable handoff signal.
    Polling, ordinary replies, and unfinished recovery turns stay excluded.
    """
    role = marker.get("role")
    if role not in ROLES or not marker.get("heartbeat"):
        return None
    message = _last_assistant_message(event)
    if not re.match(r"^\s*<heartbeat\b", message, re.IGNORECASE):
        return None
    if not re.search(r"</heartbeat>\s*$", message, re.IGNORECASE):
        return None
    if re.search(r"<decision>\s*DONT_NOTIFY\s*</decision>", message, re.IGNORECASE):
        return None
    if not re.search(r"<decision>\s*NOTIFY\s*</decision>", message, re.IGNORECASE):
        return None
    if re.search(
        r"(?:resume_required\s*[=:>]\s*true|operation_state\s*[=:>]\s*in_progress)",
        message,
        re.IGNORECASE,
    ):
        return None

    if not marker.get("registration_missing"):
        before = marker.get("signal_fingerprint_before")
        after = signal_fingerprint(marker["cwd"]) if before else state_fingerprint(marker["cwd"])
        if before is None:
            before = marker.get("loop_state_before", MISSING)
        if before == after:
            return None

    root = Path(marker["cwd"])
    pending = (root / "docs" / ".pending-task.json").is_file()
    done = (root / "docs" / ".agent-done.json").is_file()
    if role == "dev-loop" and not (done and not pending):
        return None
    if role == "agent-loop":
        if pending:
            outcome = "rerouted" if re.search(r"rerout|revision|修复|重开|失败", message, re.IGNORECASE) else "dispatched"
        else:
            if blocked_acceptance_revision(marker["cwd"]):
                return "rerouted"
            if not terminal_workflow_state(marker["cwd"]):
                return None
            outcome = "closed"
    else:
        outcome = "handed_off"
    return outcome


def stop(event):
    path = marker_path(event["session_id"], event["turn_id"])
    if not path.is_file():
        message = _last_assistant_message(event)
        role = prompt_role({"prompt": message})
        marker = {
            "schema_version": 1,
            "thread_id": event["session_id"],
            "turn_id": event["turn_id"],
            "role": role,
            "cwd": str(Path(event["cwd"]).resolve()),
            "heartbeat": True,
            "registration_missing": True,
            "registered_at": COMPACT.now(),
        }
        inferred = _auto_completion(marker, event)
        if not inferred:
            return {"continue": True}
        marker.update(completion=inferred, completion_source="stop_unregistered_fallback", completed_at=COMPACT.now())
        COMPACT.atomic_json(path, marker)
    else:
        marker = COMPACT.read_json(path)
    if marker.get("exclusion") in (None, "polling") and concurrent_reconciliation(marker):
        if marker.get("exclusion"):
            marker["recovered_exclusion"] = marker.pop("exclusion")
        marker.update(completion="reconciled", completion_source="concurrent_handoff", completed_at=COMPACT.now())
    elif marker.get("completion") == "reconciled":
        marker.update(status="excluded", exclusion="polling", stopped_at=COMPACT.now())
        COMPACT.atomic_json(path, marker)
        return {"continue": True}
    if marker.get("exclusion") in EXCLUSIONS:
        marker.update(status="excluded", stopped_at=COMPACT.now())
        COMPACT.atomic_json(path, marker)
        return {"continue": True}
    if marker.get("completion") not in OUTCOMES.get(marker.get("role"), set()):
        inferred = _auto_completion(marker, event)
        if inferred:
            marker.update(completion=inferred, completion_source="stop_fallback", completed_at=COMPACT.now())
        else:
            path.unlink()
            return {"continue": True}
    after = state_fingerprint(marker["cwd"])
    marker["loop_state_after"] = after
    try:
        result = COMPACT.submit_turn_from_cli("loop-state", marker["thread_id"], marker["turn_id"], marker["cwd"])
        marker.update(status="submitted", request_id=result["request_id"], stopped_at=COMPACT.now())
        COMPACT.atomic_json(path, marker)
    except Exception as error:
        marker.update(status="submit_failed", error=str(error)[:1000], stopped_at=COMPACT.now())
        COMPACT.atomic_json(path, marker)
    return {"continue": True}


def read_event():
    value = json.load(sys.stdin)
    if not isinstance(value, dict) or not all(value.get(key) for key in ("session_id", "turn_id", "cwd")):
        raise ValueError("hook event requires session_id, turn_id and cwd")
    return value


def main(argv=None):
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="action", required=True)
    subparsers.add_parser("register")
    subparsers.add_parser("stop")
    subparsers.add_parser("tool-exclusion")
    exclusion = subparsers.add_parser("exclude")
    exclusion.add_argument("--role", required=True, choices=ROLES)
    exclusion.add_argument("--reason", required=True, choices=sorted(EXCLUSIONS))
    completion = subparsers.add_parser("complete")
    completion.add_argument("--role", required=True, choices=ROLES)
    completion.add_argument("--outcome", required=True, choices=sorted(set().union(*OUTCOMES.values())))
    args = parser.parse_args(argv)
    if args.action == "exclude":
        result = {"requested": True, "role": args.role, "reason": args.reason}
    elif args.action == "complete":
        if args.outcome not in OUTCOMES[args.role]:
            parser.error("outcome is not valid for role")
        result = {"requested": True, "role": args.role, "outcome": args.outcome}
    else:
        event = read_event()
        result = register(event) if args.action == "register" else (stop(event) if args.action == "stop" else record_from_tool(event))
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
