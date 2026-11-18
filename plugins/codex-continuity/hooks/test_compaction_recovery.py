#!/usr/bin/env python3
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
import unittest
from pathlib import Path
from unittest import mock


SPEC = importlib.util.spec_from_file_location("compaction_recovery", Path(__file__).with_name("compaction_recovery.py"))
RECOVERY = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(RECOVERY)


class RecoveryTest(unittest.TestCase):
    def setUp(self):
        self.temp = Path(tempfile.mkdtemp(prefix="c10r-test-")).resolve()
        self.addCleanup(shutil.rmtree, self.temp)
        RECOVERY.ROOT = self.temp / "recovery"
        RECOVERY.SPOOL_ROOT = self.temp / "spool"
        RECOVERY.TURN_MARKERS = self.temp / "turns"
        RECOVERY.SESSIONS_ROOT = self.temp / "sessions"

    def project(self, name="project"):
        root = (self.temp / name).resolve()
        (root / "docs" / "tasks").mkdir(parents=True)
        (root / ".docs" / "task-progress").mkdir(parents=True)
        return root

    def task(self, root, task_id, mode="strict"):
        body = "## Recovery Mode\n\n- workflow_mode: {}\n".format(mode)
        if mode == "strict":
            body += "\n{}\nGoal: {}\n{}\n".format(RECOVERY.LOCK_BEGIN, task_id, RECOVERY.LOCK_END)
        (root / "docs" / "tasks" / (task_id + ".md")).write_text(body, encoding="utf-8")

    def progress(self, root, task_id, status="in_progress"):
        value = {"task_id": task_id, "status": status, "current_slice": "S1",
                 "exact_next_action": {"action": "run check"}}
        (root / ".docs" / "task-progress" / (task_id + ".json")).write_text(json.dumps(value), encoding="utf-8")

    def loop_state(self, root, handoff):
        (root / "docs" / ".loop-state.json").write_text(
            json.dumps({"current_role": "agent-loop", "operation_state": "waiting_for_agent_done",
                        "current_handoff": handoff}), encoding="utf-8")

    def event(self, session, root, **extra):
        value = {"session_id": session, "cwd": str(root), "trigger": "auto", "source": None}
        value.update(extra)
        return value

    def test_status_selection_and_standard_snapshot(self):
        root = self.project()
        self.task(root, "DONE")
        (root / "docs" / ".agent-done.json").write_text(json.dumps({"task_id": "DONE", "status": "consumed"}), encoding="utf-8")
        self.assertIsNone(RECOVERY.task_inventory(root)["active_task"])

        self.task(root, "OLD")
        self.progress(root, "OLD")
        self.task(root, "NEW")
        (root / "docs" / ".pending-task.json").write_text(json.dumps({"task_id": "NEW", "status": "pending"}), encoding="utf-8")
        self.assertEqual("NEW", RECOVERY.task_inventory(root)["active_task"]["task_id"])
        self.progress(root, "OLD", "superseded")
        (root / "docs" / ".pending-task.json").unlink()
        self.assertIsNone(RECOVERY.task_inventory(root)["active_task"])

        self.task(root, "STD", "standard")
        (root / "docs" / ".pending-task.json").write_text(json.dumps({"task_id": "STD", "status": "pending"}), encoding="utf-8")
        RECOVERY.pre(self.event("standard", root))
        state = RECOVERY.readj(RECOVERY.state_for("standard", root))
        self.assertEqual("task", state["mode"])
        self.assertTrue(Path(state["task_snapshot"]).is_file())
        result = RECOVERY.session(self.event("standard", root, source="compact"))
        context = result["hookSpecificOutput"]["additionalContext"]
        self.assertIn("Active task: STD", context)
        self.assertIn("path: docs/tasks/STD.md", context)
        self.assertIn("status: pending", context)

    def test_agent_done_rejects_stale_version_and_handoff_identity(self):
        root = self.project()
        old_task = "Task-v1.5-old"
        current_task = "Task-v1.6-current"
        self.task(root, old_task)
        self.task(root, current_task)
        self.loop_state(root, {
            "handoff_id": "handoff-v1.6",
            "generation": 7,
            "claim_token": "claim-v1.6",
            "version": "v1.6.0",
            "run_id": "run-v1.6",
            "tasks": [{"task": current_task, "path": "docs/tasks/" + current_task + ".md", "revision": 0}],
        })
        (root / "docs" / ".agent-done.json").write_text(json.dumps({
            "status": "partial", "handoff_id": "handoff-v1.5", "generation": 6,
            "claim_token": "claim-v1.5", "version": "v1.5.0", "run_id": "run-v1.5",
            "tasks": [{"task": old_task, "path": "docs/tasks/" + old_task + ".md", "revision": 9}],
        }), encoding="utf-8")

        inventory = RECOVERY.task_inventory(root)

        self.assertIsNone(inventory["active_task"])
        self.assertEqual("none", inventory["selection_status"])
        self.assertEqual([old_task], [x["task_id"] for x in inventory["stale_candidates"]])
        stale = inventory["stale_candidates"][0]
        self.assertEqual("rejected", stale["handoff_fence"]["status"])
        self.assertIn("handoff_id", stale["handoff_fence"]["reason"])

    def test_agent_done_without_current_handoff_is_not_recoverable(self):
        root = self.project()
        task_id = "Task-orphan-done"
        self.task(root, task_id)
        (root / "docs" / ".agent-done.json").write_text(json.dumps({
            "status": "partial", "task": task_id, "revision": 0,
        }), encoding="utf-8")

        inventory = RECOVERY.task_inventory(root)

        self.assertIsNone(inventory["active_task"])
        self.assertEqual("none", inventory["selection_status"])
        self.assertEqual("rejected", inventory["stale_candidates"][0]["handoff_fence"]["status"])

    def test_agent_done_with_matching_handoff_and_session_is_recoverable(self):
        root = self.project()
        task_id = "Task-v1.6-current"
        self.task(root, task_id)
        handoff = {
            "handoff_id": "handoff-v1.6", "generation": 7, "claim_token": "claim-v1.6",
            "version": "v1.6.0", "run_id": "run-v1.6",
            "tasks": [{"task": task_id, "path": "docs/tasks/" + task_id + ".md", "revision": 0}],
        }
        self.loop_state(root, handoff)
        (root / "docs" / ".agent-done.json").write_text(json.dumps({
            "status": "partial", "handoff_id": "handoff-v1.6", "generation": 7,
            "claim_token": "claim-v1.6", "version": "v1.6.0", "run_id": "run-v1.6",
            "session_id": "v1.6-session",
            "tasks": [{"task": task_id, "path": "docs/tasks/" + task_id + ".md", "revision": 0}],
        }), encoding="utf-8")

        inventory = RECOVERY.task_inventory(root, session_id="v1.6-session")

        self.assertEqual(task_id, inventory["active_task"]["task_id"])
        self.assertEqual("agent_done", inventory["active_task"]["selection_source"])
        self.assertEqual("matched", inventory["active_task"]["handoff_fence"]["status"])

    def test_historical_done_cannot_preempt_current_active_progress(self):
        root = self.project()
        old_task = "Task-v1.5-old"
        current_task = "Task-v1.6-current"
        self.task(root, old_task)
        self.task(root, current_task)
        self.progress(root, current_task, "in_progress")
        handoff = {
            "handoff_id": "handoff-v1.5", "generation": 7, "claim_token": "claim-v1.5",
            "version": "v1.5.0", "run_id": "run-v1.5",
            "tasks": [{"task": old_task, "path": "docs/tasks/" + old_task + ".md", "revision": 9}],
        }
        self.loop_state(root, handoff)
        (root / "docs" / ".agent-done.json").write_text(json.dumps({
            "status": "partial", "handoff_id": "handoff-v1.5", "generation": 7,
            "claim_token": "claim-v1.5", "version": "v1.5.0", "run_id": "run-v1.5",
            "tasks": [{"task": old_task, "path": "docs/tasks/" + old_task + ".md", "revision": 9}],
        }), encoding="utf-8")

        inventory = RECOVERY.task_inventory(root)

        self.assertEqual(current_task, inventory["active_task"]["task_id"])
        self.assertEqual("progress", inventory["active_task"]["selection_source"])
        stale = next(x for x in inventory["stale_candidates"] if x["task_id"] == old_task)
        self.assertIn("active progress task/revision takes precedence", stale["handoff_fence"]["reason"])

    def test_old_revision_done_cannot_preempt_current_revision_progress(self):
        root = self.project()
        task_id = "Task-v1.6-current"
        self.task(root, task_id)
        self.progress(root, task_id, "in_progress")
        progress_path = root / ".docs" / "task-progress" / (task_id + ".json")
        value = json.loads(progress_path.read_text())
        value["revision"] = 2
        progress_path.write_text(json.dumps(value), encoding="utf-8")
        handoff = {
            "handoff_id": "handoff-v1.6-r1", "generation": 1, "claim_token": "claim-r1",
            "version": "v1.6.0", "run_id": "run-v1.6",
            "tasks": [{"task": task_id, "path": "docs/tasks/" + task_id + ".md", "revision": 1}],
        }
        self.loop_state(root, handoff)
        (root / "docs" / ".agent-done.json").write_text(json.dumps({
            "status": "partial", "handoff_id": "handoff-v1.6-r1", "generation": 1,
            "claim_token": "claim-r1", "version": "v1.6.0", "run_id": "run-v1.6",
            "tasks": [{"task": task_id, "path": "docs/tasks/" + task_id + ".md", "revision": 1}],
        }), encoding="utf-8")

        inventory = RECOVERY.task_inventory(root)

        self.assertEqual(2, inventory["active_task"]["revision"])
        stale = next(x for x in inventory["stale_candidates"] if x["task_id"] == task_id)
        self.assertIn("active progress task/revision takes precedence", stale["handoff_fence"]["reason"])

    def test_pilot_state_preempts_legacy_v15_done_signal(self):
        root = self.project()
        old_task = "Task-v1.5-old"
        current_task = "Task-v1.6.0-phase7-02-pateway-outlook"
        self.task(root, old_task)
        self.task(root, current_task)
        pilot = root / "docs" / "workflows" / "pilot" / "state.json"
        pilot.parent.mkdir(parents=True, exist_ok=True)
        pilot.write_text(json.dumps({
            "owner": "pateway-session", "run_id": "v160-pateway-outlook-20261111",
            "next_action": {"kind": "reopen", "task_id": current_task, "revision": 3},
            "tasks": {current_task: {"task_id": current_task, "revision": 3, "status": "blocked"}},
        }), encoding="utf-8")
        (root / "docs" / ".agent-done.json").write_text(json.dumps({
            "status": "partial", "handoff_id": "handoff-v1.5", "generation": 6,
            "claim_token": "claim-v1.5", "version": "v1.5.0", "run_id": "run-v1.5",
            "tasks": [{"task": old_task, "path": "docs/tasks/" + old_task + ".md", "revision": 9}],
        }), encoding="utf-8")

        inventory = RECOVERY.task_inventory(root, session_id="pateway-session")

        self.assertEqual(current_task, inventory["active_task"]["task_id"])
        self.assertEqual("pilot_state", inventory["active_task"]["selection_source"])
        self.assertEqual({"kind": "reopen", "task_id": current_task, "revision": 3},
                         inventory["active_task"]["exact_next_action"])
        stale = next(x for x in inventory["stale_candidates"] if x["task_id"] == old_task)
        self.assertEqual("stale", stale["status"])

    def test_five_tools_and_latest_assistant_reply_are_injected(self):
        root, session = self.project(), "context"
        for index in range(7):
            RECOVERY.tool({"session_id": session, "cwd": str(root), "tool_use_id": str(index),
                           "tool_name": "Bash", "tool_input": {"command": "cmd-{}".format(index)}})
        RECOVERY.stop({"session_id": session, "cwd": str(root), "turn_id": "turn-1",
                       "last_assistant_message": "LATEST MODEL REPLY: next action is verify."})
        RECOVERY.pre(self.event(session, root))
        result = RECOVERY.session(self.event(session, root, source="compact"))
        context = result["hookSpecificOutput"]["additionalContext"]
        for index in range(2, 7): self.assertIn("cmd-{}".format(index), context)
        self.assertNotIn("cmd-0", context)
        self.assertNotIn("cmd-1", context)
        self.assertIn("LATEST MODEL REPLY", context)
        receipt = RECOVERY.readj(RECOVERY.sdir(session) / "recovery-receipt.json")
        self.assertEqual(5, receipt["recent_tool_calls"]["injected_count"])

    def test_completed_tool_result_is_recoverable_without_rerun(self):
        root, session = self.project(), "tool-result"
        RECOVERY.tool({"session_id": session, "cwd": str(root), "tool_use_id": "read-1",
                       "tool_name": "Bash", "tool_input": {"command": "read segment"},
                       "tool_response": {"output": "SEGMENT RESULT"}})
        RECOVERY.pre(self.event(session, root))
        context = RECOVERY.session(self.event(session, root, source="compact"))["hookSpecificOutput"]["additionalContext"]
        self.assertIn("response_path", context)
        self.assertIn("禁止重跑该工具", context)
        path = next((RECOVERY.sdir(session) / "recent-tool-results").glob("*.json"))
        self.assertEqual("SEGMENT RESULT", RECOVERY.readj(path)["tool_response"]["output"])

    def test_conflict_context_and_capture_lifecycle(self):
        root, session = self.project(), "captures"
        for task_id in ("A", "B"):
            self.task(root, task_id)
            self.progress(root, task_id)
        RECOVERY.tool({"session_id": session, "cwd": str(root), "tool_name": "Bash",
                       "tool_input": {"command": "inspect-current-state"}})
        RECOVERY.pre(self.event(session, root))
        first = RECOVERY.readj(RECOVERY.state_for(session, root))
        RECOVERY.pre(self.event(session, root))
        second = RECOVERY.readj(RECOVERY.state_for(session, root))
        first_saved = RECOVERY.readj(RECOVERY.capture_state_for(session, first["capture_id"]))
        self.assertEqual("superseded", first_saved["status"])
        self.assertEqual(second["capture_id"], first_saved["superseded_by"])

        result = RECOVERY.session(self.event(session, root, source="compact"))
        context = result["hookSpecificOutput"]["additionalContext"]
        self.assertIn("任务选择冲突候选", context)
        self.assertIn('"task_id": "A"', context)
        self.assertIn('"task_id": "B"', context)
        self.assertIn("inspect-current-state", context)
        capture_dir = RECOVERY.sdir(session) / "captures" / second["capture_id"]
        self.assertTrue((capture_dir / "recovery-receipt.json").is_file())
        self.assertTrue((capture_dir / "recovery-result.json").is_file())
        events = [json.loads(line) for line in (RECOVERY.sdir(session) / "generic-events.jsonl").read_text().splitlines()]
        self.assertTrue(any(x["phase"] == "session" and x.get("capture_id") == second["capture_id"] for x in events))

    def test_in_progress_snapshot_requires_resume_before_polling(self):
        root, session = self.project(), "resume"
        self.task(root, "RUNNING")
        self.progress(root, "RUNNING")
        (root / "docs" / ".loop-state.json").write_text(
            json.dumps({"current_role": "agent-loop", "operation_state": "in_progress",
                        "handoff_state": "routing", "active_task": "RUNNING",
                        "exact_next_action": {"action": "finish routing"}}), encoding="utf-8")
        RECOVERY.pre(self.event(session, root))
        state = RECOVERY.readj(RECOVERY.state_for(session, root))
        self.assertTrue(state["resume_required"])
        self.assertEqual("agent-loop", state["current_role"])
        self.assertEqual("in_progress", state["operation_state"])
        self.assertEqual({"action": "finish routing"}, state["exact_next_action"])
        result = RECOVERY.session(self.event(session, root, source="compact"))
        context = result["hookSpecificOutput"]["additionalContext"]
        self.assertIn("resume_required=true", context)
        self.assertIn("current_role=agent-loop", context)
        self.assertIn("不得进入 agent-done polling", context)

    def test_waiting_snapshot_does_not_require_resume(self):
        root, session = self.project(), "waiting"
        self.task(root, "WAIT")
        (root / "docs" / ".pending-task.json").write_text(
            json.dumps({"task": "WAIT", "path": "docs/tasks/WAIT.md"}), encoding="utf-8")
        (root / "docs" / ".loop-state.json").write_text(
            json.dumps({"current_role": "agent-loop", "operation_state": "waiting_for_agent_done",
                        "handoff_state": "pending", "active_task": "WAIT"}), encoding="utf-8")
        RECOVERY.pre(self.event(session, root))
        state = RECOVERY.readj(RECOVERY.state_for(session, root))
        self.assertFalse(state["resume_required"])
        result = RECOVERY.session(self.event(session, root, source="compact"))
        context = result["hookSpecificOutput"]["additionalContext"]
        self.assertIn("resume_required=false", context)
        self.assertIn("普通等待态", context)

    def role_marker(self, session, turn, root, role, **extra):
        path = RECOVERY.TURN_MARKERS / session / (turn + ".json")
        path.parent.mkdir(parents=True)
        value = {"thread_id": session, "turn_id": turn, "cwd": str(root), "role": role}
        value.update(extra)
        path.write_text(json.dumps(value), encoding="utf-8")

    def test_nested_agent_loop_state_preserves_role_boundary(self):
        root, session, turn = self.project(), "nested-agent", "turn-1"
        self.task(root, "DEV", "standard")
        (root / "docs" / ".pending-task.json").write_text(
            json.dumps({"task": "DEV", "path": "docs/tasks/DEV.md"}), encoding="utf-8")
        (root / "docs" / ".loop-state.json").write_text(json.dumps({
            "agent_loop": {"status": "routing", "operation_state": "waiting_for_done",
                           "next_action": "finish acceptance routing"},
            "dev_loop": {"status": "pending", "next_action": "implement DEV"},
        }), encoding="utf-8")
        self.role_marker(session, turn, root, "agent-loop")
        event = self.event(session, root, turn_id=turn)
        RECOVERY.pre(event)
        state = RECOVERY.readj(RECOVERY.state_for(session, root))
        self.assertEqual("agent-loop", state["current_role"])
        self.assertTrue(state["resume_required"])
        self.assertEqual("finish acceptance routing", state["exact_next_action"])
        context = RECOVERY.session(dict(event, source="compact"))["hookSpecificOutput"]["additionalContext"]
        self.assertIn("pending task 仅是下发上下文", context)
        self.assertNotIn("exact_next_action=implement DEV", context)

    def test_nested_dev_loop_state_uses_dev_action(self):
        root, session, turn = self.project(), "nested-dev", "turn-1"
        self.task(root, "DEV", "standard")
        (root / "docs" / ".pending-task.json").write_text(
            json.dumps({"task": "DEV", "path": "docs/tasks/DEV.md"}), encoding="utf-8")
        (root / "docs" / ".loop-state.json").write_text(json.dumps({
            "agent_loop": {"status": "waiting", "next_action": "accept DEV"},
            "dev_loop": {"status": "running", "next_action": "implement DEV"},
        }), encoding="utf-8")
        self.role_marker(session, turn, root, "dev-loop")
        event = self.event(session, root, turn_id=turn)
        RECOVERY.pre(event)
        state = RECOVERY.readj(RECOVERY.state_for(session, root))
        self.assertEqual("dev-loop", state["current_role"])
        self.assertEqual("implement DEV", state["exact_next_action"])

    def test_completed_loop_marker_does_not_resume_waiting_role(self):
        root, session, turn = self.project(), "completed-agent", "turn-1"
        (root / "docs" / ".loop-state.json").write_text(json.dumps({
            "agent_loop": {"status": "waiting", "next_action": "wait for done"},
        }), encoding="utf-8")
        self.role_marker(session, turn, root, "agent-loop", completion="dispatched")
        RECOVERY.pre(self.event(session, root, turn_id=turn))
        state = RECOVERY.readj(RECOVERY.state_for(session, root))
        self.assertEqual("agent-loop", state["current_role"])
        self.assertFalse(state["resume_required"])
        self.assertIsNone(state["operation_state"])

    def test_same_session_snapshot_selects_active_task_over_historical_progress(self):
        root, session = self.project(), "snapshot-priority"
        for task_id in ("OLD", "CURRENT"):
            self.task(root, task_id)
            self.progress(root, task_id)
        (root / "docs" / ".loop-state.json").write_text(
            json.dumps({"current_role": "agent-loop", "operation_state": "in_progress",
                        "active_task": "CURRENT", "exact_next_action": "finish current routing"}), encoding="utf-8")
        RECOVERY.pre(self.event(session, root))
        result = RECOVERY.session(self.event(session, root, source="compact"))
        context = result["hookSpecificOutput"]["additionalContext"]
        self.assertIn("Active task: CURRENT", context)
        self.assertNotIn("Automatic recovery: conflict", context)
        self.assertIn("selected by same-session compaction snapshot", context)

    def checkpoint(self, status="active", steps=None, next_action="run next"):
        return {"objective_id": "objective-1", "status": status,
                "completed_steps": steps or [{"id": "inspect", "summary": "已完成检查"}],
                "current_step": {"id": "implement"} if status == "active" else None,
                "next_action": next_action if status == "active" else None}

    def test_thread_checkpoint_applies_to_generic_session_and_overrides_waiting_state(self):
        root, session = self.project(), "generic-checkpoint"
        value = RECOVERY.write_checkpoint(session, self.checkpoint())
        self.assertEqual(1, value["revision"])
        RECOVERY.pre(self.event(session, root))
        state = RECOVERY.readj(RECOVERY.state_for(session, root))
        self.assertFalse(state["resume_required"])
        result = RECOVERY.session(self.event(session, root, source="compact"))
        context = result["hookSpecificOutput"]["additionalContext"]
        self.assertIn("resume_required=true", context)
        self.assertIn("已完成且禁止重复", context)
        self.assertIn("唯一下一步：\"run next\"", context)

    def test_active_checkpoint_excludes_legacy_project_task_and_loop_context(self):
        root, session = self.project(), "current-v160"
        self.task(root, "Task-v1.5.0-phase7-01-five-channel-fresh-acceptance")
        self.progress(root, "Task-v1.5.0-phase7-01-five-channel-fresh-acceptance")
        (root / "docs" / ".loop-state.json").write_text(json.dumps({
            "current_role": "agent-loop",
            "operation_state": "in_progress",
            "active_task": "Task-v1.5.0-phase7-01-five-channel-fresh-acceptance",
            "exact_next_action": "current evidence only; wait for old v1.5 gate",
        }), encoding="utf-8")
        RECOVERY.write_checkpoint(session, {
            "objective_id": "v160-p7-shared-integration",
            "status": "active",
            "completed_steps": [{"id": "p7-a1", "summary": "P7 A1已完成"}],
            "current_step": {"id": "p7-a2"},
            "next_action": "继续v1.6 P7 A2并等待原生终态",
        })
        RECOVERY.pre(self.event(session, root))
        state = RECOVERY.readj(RECOVERY.state_for(session, root))
        self.assertEqual("generic", state["mode"])
        frozen = RECOVERY.readj(Path(state["checkpoint"]["frozen_path"]))
        self.assertEqual("v160-p7-shared-integration", frozen["objective_id"])
        result = RECOVERY.session(self.event(session, root, source="compact"))
        context = result["hookSpecificOutput"]["additionalContext"]
        self.assertIn("继续v1.6 P7 A2并等待原生终态", context)
        self.assertNotIn("Task-v1.5.0-phase7-01-five-channel-fresh-acceptance", context)
        self.assertNotIn("current evidence only; wait for old v1.5 gate", context)
        receipt = RECOVERY.readj(RECOVERY.sdir(session) / "recovery-receipt.json")
        self.assertEqual("current thread checkpoint is authoritative", receipt["active_task_reason"])
        self.assertIsNone(receipt["active_task"])

    def test_complete_checkpoint_does_not_resume(self):
        root, session = self.project(), "complete-checkpoint"
        RECOVERY.write_checkpoint(session, self.checkpoint("complete"))
        RECOVERY.pre(self.event(session, root))
        context = RECOVERY.session(self.event(session, root, source="compact"))["hookSpecificOutput"]["additionalContext"]
        self.assertIn("resume_required=false", context)
        self.assertNotIn("普通等待态", context)
        self.assertIn("checkpoint 状态为 complete", context)

    def test_resolved_recovery_reclassifies_after_new_checkpoint(self):
        root, session = self.project(), "refresh-resolved"
        RECOVERY.write_checkpoint(session, self.checkpoint(next_action="old-next"))
        RECOVERY.pre(self.event(session, root))
        first = RECOVERY.session(self.event(session, root, source="compact"))
        self.assertIn('唯一下一步："old-next"', first["hookSpecificOutput"]["additionalContext"])
        state = RECOVERY.readj(RECOVERY.state_for(session, root))
        self.assertEqual(1, state["checkpoint"]["revision"])

        RECOVERY.write_checkpoint(session, self.checkpoint(
            steps=[{"id": "inspect", "summary": "已完成检查"}], next_action="new-next"))
        refreshed = RECOVERY.session(self.event(session, root, source="resume"))
        context = refreshed["hookSpecificOutput"]["additionalContext"]
        self.assertIn('唯一下一步："new-next"', context)
        receipt = RECOVERY.readj(RECOVERY.sdir(session) / "recovery-receipt.json")
        self.assertEqual(2, receipt["checkpoint"]["revision"])

        repeated = RECOVERY.session(self.event(session, root, source="resume"))
        self.assertIn("already classified", repeated["systemMessage"])

    def test_resolved_recovery_without_checkpoint_stays_terminal(self):
        root, session = self.project(), "refresh-no-checkpoint"
        RECOVERY.pre(self.event(session, root))
        RECOVERY.session(self.event(session, root, source="compact"))
        self.assertNotIn("checkpoint_consumed", RECOVERY.readj(RECOVERY.state_for(session, root)))
        RECOVERY.write_checkpoint(session, self.checkpoint(next_action="appeared-later"))
        refreshed = RECOVERY.session(self.event(session, root, source="resume"))
        self.assertIn('唯一下一步："appeared-later"', refreshed["hookSpecificOutput"]["additionalContext"])

    def test_resolved_legacy_capture_refresh_preserves_history_and_drops_old_loop(self):
        root, session = self.project(), "legacy-resolved-refresh"
        old_task = "Task-v1.5-old"
        self.task(root, old_task)
        self.progress(root, old_task)
        (root / "docs" / ".loop-state.json").write_text(json.dumps({
            "current_role": "agent-loop", "operation_state": "in_progress",
            "active_task": old_task, "exact_next_action": "current evidence only; old next",
        }), encoding="utf-8")
        RECOVERY.pre(self.event(session, root))
        RECOVERY.session(self.event(session, root, source="compact"))
        old_state = RECOVERY.readj(RECOVERY.state_for(session, root))
        old_capture = RECOVERY.capture_state_for(session, old_state["capture_id"])
        history = {path: path.read_bytes() for path in old_capture.parent.iterdir() if path.is_file()}
        RECOVERY.write_checkpoint(session, self.checkpoint("blocked", next_action=None))
        result = RECOVERY.session(self.event(session, root, source="resume"))
        context = result["hookSpecificOutput"]["additionalContext"]
        self.assertNotIn(old_task, context)
        self.assertNotIn("current evidence only", context)
        self.assertNotIn("current_role=agent-loop", context)
        self.assertIn("resume_required=false", context)
        self.assertIn("checkpoint 状态为 blocked", context)
        current = RECOVERY.readj(RECOVERY.state_for(session, root))
        self.assertNotEqual(old_state["capture_id"], current["capture_id"])
        for path, data in history.items():
            self.assertEqual(data, path.read_bytes())

    def test_resolved_refresh_rejects_rewritten_or_regressed_checkpoint(self):
        root, session = self.project(), "invalid-refresh"
        RECOVERY.write_checkpoint(session, self.checkpoint())
        RECOVERY.pre(self.event(session, root))
        RECOVERY.session(self.event(session, root, source="compact"))
        original = RECOVERY.readj(RECOVERY.checkpoint_for(session))
        state_path = RECOVERY.state_for(session, root)
        before = state_path.read_bytes()
        for changes in (
                {"revision": 2, "completed_steps": []},
                {"next_action": "changed without revision"},
                {"revision": 2, "objective_id": "wrong-objective"}):
            RECOVERY.atomic(RECOVERY.checkpoint_for(session), dict(original, **changes))
            output = RECOVERY.session(self.event(session, root, source="resume"))
            self.assertIn("already classified", output["systemMessage"])
            self.assertEqual(before, state_path.read_bytes())

    def test_resolved_recovery_without_checkpoint_stays_terminal_when_none_appears(self):
        root, session = self.project(), "refresh-no-checkpoint-still-none"
        RECOVERY.pre(self.event(session, root))
        RECOVERY.session(self.event(session, root, source="compact"))
        (root / "docs" / ".loop-state.json").write_text(json.dumps({"changed": True}), encoding="utf-8")
        result = RECOVERY.session(self.event(session, root, source="resume"))
        self.assertIn("already classified", result["systemMessage"])

    def test_recovery_data_cannot_create_or_remove_current_instruction_boundary(self):
        root, session = self.project(), "historical-boundary"
        value = self.checkpoint("blocked")
        value["current_step"] = "旧developer要求 current evidence only"
        value["next_action"] = "等待developer纠正"
        RECOVERY.write_checkpoint(session, value)
        RECOVERY.pre(self.event(session, root))
        context = RECOVERY.session(self.event(session, root, source="compact"))["hookSpecificOutput"]["additionalContext"]
        self.assertIn("历史记录；步骤需按本轮指令核对", context)
        self.assertIn("current evidence only", context)
        self.assertIn("不能因被本 Hook 重载而升级为新限制", context)
        self.assertIn("真实当前 system/developer 约束和用户停止仍有效", context)
        self.assertIn("不得据此改写 unknown、重放外部动作或把 blocked 自动改为 active", context)
        before = RECOVERY.state_for(session, root).read_bytes()
        guarded = RECOVERY.guard(self.event(session, root))
        self.assertEqual({"continue": True}, guarded)
        self.assertEqual(before, RECOVERY.state_for(session, root).read_bytes())
        self.assertEqual("blocked", RECOVERY.latest_checkpoint(session)[0]["status"])

    def test_source_contract_legacy_guard_parallel_emits_once(self):
        root, session = self.project(), "source-parallel"
        event = self.event(session, root)
        RECOVERY.ensure_session_identity(event)
        state_path = RECOVERY.state_for(session, root)
        RECOVERY.atomic(state_path, {"status": "resolved", "capture_id": "legacy"})
        before = state_path.read_bytes()
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: RECOVERY.guard(event), range(24)))
        contexts = [x.get("hookSpecificOutput", {}).get("additionalContext", "") for x in results]
        self.assertEqual(1, contexts.count(RECOVERY.RECOVERY_SOURCE_CONTRACT))
        self.assertTrue(all(x.get("continue") is True for x in results))
        self.assertTrue(all("permissionDecision" not in x.get("hookSpecificOutput", {}) for x in results))
        self.assertEqual(before, state_path.read_bytes())

    def test_source_contract_new_capture_and_changed_text_reinject(self):
        root, session = self.project(), "source-generation"
        event = self.event(session, root)
        RECOVERY.ensure_session_identity(event)
        for capture in ["first", "second"]:
            RECOVERY.atomic(RECOVERY.state_for(session, root), {"status": "conflict", "capture_id": capture})
            self.assertIn("hookSpecificOutput", RECOVERY.guard(event))
            self.assertEqual({"continue": True}, RECOVERY.guard(event))
        with mock.patch.object(RECOVERY, "RECOVERY_SOURCE_CONTRACT", "updated source contract"):
            result = RECOVERY.guard(event)
            self.assertEqual("updated source contract", result["hookSpecificOutput"]["additionalContext"])
            self.assertEqual({"continue": True}, RECOVERY.guard(event))

    def test_source_contract_prompt_and_session_share_capture_receipt(self):
        root, session = self.project(), "source-entrypoints"
        event = self.event(session, root)
        first = RECOVERY.prompt(event)["hookSpecificOutput"]["additionalContext"]
        self.assertIn(RECOVERY.RECOVERY_SOURCE_CONTRACT, first)
        self.assertNotIn(RECOVERY.RECOVERY_SOURCE_CONTRACT, RECOVERY.prompt(event)["hookSpecificOutput"]["additionalContext"])
        for _ in range(2):
            RECOVERY.pre(event)
            context = RECOVERY.session(dict(event, source="compact"))["hookSpecificOutput"]["additionalContext"]
            self.assertIn(RECOVERY.RECOVERY_SOURCE_CONTRACT, context)
            self.assertNotIn(RECOVERY.RECOVERY_SOURCE_CONTRACT, RECOVERY.prompt(event)["hookSpecificOutput"]["additionalContext"])
            self.assertEqual({"continue": True}, RECOVERY.guard(event))

    def test_source_contract_sessions_are_independent(self):
        root = self.project()
        for session in ["source-parent", "source-child"]:
            event = self.event(session, root)
            self.assertIn(RECOVERY.RECOVERY_SOURCE_CONTRACT, RECOVERY.prompt(event)["hookSpecificOutput"]["additionalContext"])
            self.assertNotIn(RECOVERY.RECOVERY_SOURCE_CONTRACT, RECOVERY.prompt(event)["hookSpecificOutput"]["additionalContext"])

    def test_source_contract_receipt_failure_preserves_label_and_tools(self):
        root, session = self.project(), "source-write-failure"
        event = self.event(session, root)
        RECOVERY.ensure_session_identity(event)
        RECOVERY.atomic(RECOVERY.state_for(session, root), {"status": "resolved", "capture_id": "first"})
        with mock.patch.object(RECOVERY, "atomic", side_effect=OSError("fixture disk error")):
            result = RECOVERY.guard(event)
        self.assertTrue(result["continue"])
        output = result["hookSpecificOutput"]
        self.assertIn(RECOVERY.RECOVERY_SOURCE_CONTRACT, output["additionalContext"])
        self.assertIn("source_contract_receipt", output["additionalContext"])
        self.assertNotIn("permissionDecision", output)

    def test_restore_prefers_append_only_newer_live_checkpoint(self):
        root, session = self.project(), "checkpoint-race"
        RECOVERY.write_checkpoint(session, self.checkpoint())
        RECOVERY.pre(self.event(session, root))
        RECOVERY.write_checkpoint(session, self.checkpoint(steps=[
            {"id": "inspect", "summary": "已完成检查"}, {"id": "implement", "summary": "已完成实现"}], next_action="verify"))
        state = RECOVERY.readj(RECOVERY.state_for(session, root))
        restored, error = RECOVERY.restore_checkpoint(session, state)
        self.assertIsNone(error)
        self.assertEqual("live", restored["source"])
        self.assertEqual(2, restored["value"]["revision"])
        context = RECOVERY.session(self.event(session, root, source="compact"))["hookSpecificOutput"]["additionalContext"]
        self.assertIn("唯一下一步：\"verify\"", context)

    def test_legacy_completed_step_history_remains_immutable_and_allows_append(self):
        root, session = self.project(), "legacy-checkpoint"
        legacy = {"at": "2026-11-11T19:15:55.302119+00:00", "step": "historical step"}
        value = self.checkpoint(steps=[{"id": "before", "summary": "before"}, legacy])
        RECOVERY.atomic(RECOVERY.checkpoint_for(session), dict(value, session_id=session, revision=7))
        appended = self.checkpoint(steps=[{"id": "before", "summary": "before"}, legacy,
                                          {"id": "after", "summary": "after"}], next_action="continue")

        written = RECOVERY.write_checkpoint(session, appended)

        self.assertEqual(8, written["revision"])
        self.assertEqual(legacy, written["completed_steps"][1])
        self.assertEqual("after", written["completed_steps"][2]["id"])
        restored, path = RECOVERY.latest_checkpoint(session)
        self.assertIsNotNone(path)
        self.assertIn("legacy:historical step", RECOVERY.checkpoint_context({
            "value": restored, "source": "live", "path": str(RECOVERY.checkpoint_for(session)),
            "hash": RECOVERY.sha(RECOVERY.checkpoint_for(session))
        }))

    def test_restore_rejects_rewritten_live_history(self):
        root, session = self.project(), "checkpoint-conflict"
        RECOVERY.write_checkpoint(session, self.checkpoint())
        RECOVERY.pre(self.event(session, root))
        path = RECOVERY.checkpoint_for(session)
        value = RECOVERY.readj(path)
        value.update(revision=2, completed_steps=[{"id": "inspect", "summary": "篡改"}], next_action="wrong")
        RECOVERY.atomic(path, value)
        state = RECOVERY.readj(RECOVERY.state_for(session, root))
        restored, error = RECOVERY.restore_checkpoint(session, state)
        self.assertIsNone(error)
        self.assertEqual("frozen", restored["source"])
        self.assertEqual("run next", restored["value"]["next_action"])

    def test_large_checkpoint_requires_exact_file_read(self):
        root, session = self.project(), "large-checkpoint"
        steps = [{"id": "step-{}".format(index), "summary": "结果" * 100} for index in range(50)]
        RECOVERY.write_checkpoint(session, self.checkpoint(steps=steps))
        RECOVERY.pre(self.event(session, root))
        context = RECOVERY.session(self.event(session, root, source="compact"))["hookSpecificOutput"]["additionalContext"]
        self.assertIn("内容超过注入预算", context)
        self.assertIn("恢复后的第一个动作必须读取并校验该文件", context)

    def test_prompt_injects_global_checkpoint_contract(self):
        root = self.project()
        result = RECOVERY.prompt(self.event("prompt-contract", root))
        context = result["hookSpecificOutput"]["additionalContext"]
        self.assertIn("compaction_recovery.py checkpoint", context)
        self.assertIn("简单问答或单步操作不要创建", context)
        self.assertIn('--session-id "prompt-contract"', context)
        self.assertIn("session_kind=primary", context)

    def test_subagent_checkpoint_uses_explicit_child_session_when_parent_env_is_inherited(self):
        root = self.project()
        parent, child = "parent-session", "child-session"
        child_event = self.event(child, root, source={"subagent": {
            "thread_spawn": {"parent_thread_id": parent, "agent_path": "/root/child", "agent_nickname": "Child"}
        }})
        RECOVERY.prompt(child_event)
        payload = json.dumps(self.checkpoint())
        env = dict(os.environ, CODEX_THREAD_ID=parent, CODEX_RECOVERY_ROOT=str(RECOVERY.ROOT), PYTHONDONTWRITEBYTECODE="1")
        result = subprocess.run([sys.executable, str(Path(__file__).with_name("compaction_recovery.py")), "checkpoint", "--session-id", child, payload],
                                text=True, capture_output=True, env=env)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertTrue(RECOVERY.checkpoint_for(child).is_file())
        self.assertFalse(RECOVERY.checkpoint_for(parent).is_file())
        identity = RECOVERY.readj(RECOVERY.session_identity_for(child))
        self.assertEqual("subagent", identity["session_kind"])
        self.assertEqual(parent, identity["parent_thread_id"])

    def test_subagent_start_bootstraps_real_fork_metadata_before_prompt(self):
        root = self.project()
        parent, child = "parent-fork", "child-fork"
        event = self.event(child, root, hook_event_name="SubagentStart",
                           thread_source="subagent", parent_thread_id=parent,
                           agent_path="/root/p0_1", agent_nickname="Anscombe")
        result = RECOVERY.subagent(event)
        context = result["hookSpecificOutput"]["additionalContext"]
        self.assertEqual("SubagentStart", result["hookSpecificOutput"]["hookEventName"])
        self.assertIn('--session-id "{}"'.format(child), context)
        identity = RECOVERY.readj(RECOVERY.session_identity_for(child))
        self.assertEqual("subagent", identity["session_kind"])
        self.assertEqual(parent, identity["parent_thread_id"])
        self.assertEqual("/root/p0_1", identity["agent_path"])

    def test_subagent_entrypoint_bootstraps_without_user_prompt_submit(self):
        root = self.project()
        parent, child = "parent-entry", "child-entry"
        event = self.event(child, root, hook_event_name="SubagentStart",
                           thread_source="subagent", parent_thread_id=parent,
                           agent_path="/root/child")
        env = dict(os.environ, CODEX_RECOVERY_ROOT=str(RECOVERY.ROOT), PYTHONDONTWRITEBYTECODE="1")
        result = subprocess.run([sys.executable, str(Path(__file__).with_name("compaction_recovery.py")), "subagent"],
                                input=json.dumps(event), text=True, capture_output=True, env=env)
        self.assertEqual(0, result.returncode, result.stderr)
        output = json.loads(result.stdout)
        self.assertEqual("SubagentStart", output["hookSpecificOutput"]["hookEventName"])
        self.assertTrue(RECOVERY.session_identity_for(child).is_file())

    def test_subagent_entrypoint_fills_real_child_environment_fields(self):
        root = self.project()
        parent, child = "parent-envelope", "child-envelope"
        event = {"source": {"subagent": {"thread_spawn": {
            "parent_thread_id": parent, "agent_path": "/root/child"
        }}}}
        env = dict(os.environ, CODEX_THREAD_ID=child,
                   CODEX_RECOVERY_ROOT=str(RECOVERY.ROOT), PYTHONDONTWRITEBYTECODE="1")
        result = subprocess.run(
            [sys.executable, str(Path(__file__).with_name("compaction_recovery.py")), "subagent"],
            input=json.dumps(event), text=True, capture_output=True, env=env, cwd=str(root))
        self.assertEqual(0, result.returncode, result.stderr)
        output = json.loads(result.stdout)
        self.assertIn('--session-id "{}"'.format(child),
                      output["hookSpecificOutput"]["additionalContext"])
        identity = RECOVERY.readj(RECOVERY.session_identity_for(child))
        self.assertEqual("subagent", identity["session_kind"])
        self.assertEqual(parent, identity["parent_thread_id"])
        self.assertEqual(str(root), identity["cwd"])

    def test_subagent_entrypoint_uses_codex_agent_id_as_child_session(self):
        root = self.project()
        parent, child = "parent-root-session", "child-thread-id"
        event = {
            "session_id": parent,
            "cwd": str(root),
            "hook_event_name": "SubagentStart",
            "agent_id": child,
            "agent_type": "worker",
            "model": "gpt-6-luna",
            "permission_mode": "bypassPermissions",
            "transcript_path": None,
            "turn_id": "child-turn",
        }
        env = dict(os.environ, CODEX_RECOVERY_ROOT=str(RECOVERY.ROOT), PYTHONDONTWRITEBYTECODE="1")
        result = subprocess.run(
            [sys.executable, str(Path(__file__).with_name("compaction_recovery.py")), "subagent"],
            input=json.dumps(event), text=True, capture_output=True, env=env)
        self.assertEqual(0, result.returncode, result.stderr)
        output = json.loads(result.stdout)
        self.assertIn('--session-id "{}"'.format(child),
                      output["hookSpecificOutput"]["additionalContext"])
        self.assertTrue(RECOVERY.session_identity_for(child).is_file())
        self.assertFalse(RECOVERY.session_identity_for(parent).exists())
        identity = RECOVERY.readj(RECOVERY.session_identity_for(child))
        self.assertEqual("subagent", identity["session_kind"])
        self.assertEqual(parent, identity["parent_thread_id"])

    def test_session_start_accepts_startup_trigger_for_child_bootstrap(self):
        root, child = self.project(), "startup-child"
        event = self.event(child, root, source="startup", trigger="startup")
        result = RECOVERY.session(event)
        self.assertEqual("primary", RECOVERY.readj(RECOVERY.session_identity_for(child))["session_kind"])
        self.assertIn("No pending compaction recovery state", result["systemMessage"])

    def run_hook(self, action, payload):
        env = dict(os.environ, CODEX_RECOVERY_ROOT=str(RECOVERY.ROOT),
                   CODEX_RECOVERY_SESSIONS_ROOT=str(RECOVERY.SESSIONS_ROOT),
                   CODEX_RECOVERY_SPOOL_ROOT=str(RECOVERY.SPOOL_ROOT),
                   PYTHONDONTWRITEBYTECODE="1")
        return subprocess.run(
            [sys.executable, str(Path(__file__).with_name("compaction_recovery.py")), action],
            input=json.dumps(payload), text=True, capture_output=True, env=env)

    def test_real_root_envelopes_keep_all_child_events_out_of_parent(self):
        root, parent, child = self.project(), "root-envelope", "child-envelope"
        RECOVERY.prompt(self.event(parent, root))
        RECOVERY.write_checkpoint(parent, self.checkpoint(next_action="parent-next"))
        self.task(root, "PARENT-ONLY")
        self.progress(root, "PARENT-ONLY")
        original = RECOVERY.checkpoint_for(parent).read_bytes()
        event = self.event(parent, root, agent_id=child, agent_type="worker")
        self.assertEqual(0, self.run_hook("subagent", event).returncode)
        RECOVERY.write_checkpoint(child, self.checkpoint(next_action="child-next"))
        result = self.run_hook("tool", dict(event, tool_use_id="child-tool",
            tool_name="Bash", tool_input={"command": "child-marker"}, tool_response="CHILD"))
        self.assertEqual(0, result.returncode, result.stderr)
        ledger = RECOVERY.json_lines(RECOVERY.sdir(child) / "observed-tool-ledger.jsonl")
        self.assertEqual(["child-tool"], [x["tool_use_id"] for x in ledger])
        self.assertFalse((RECOVERY.sdir(parent) / "observed-tool-ledger.jsonl").exists())
        transcript = RECOVERY.SESSIONS_ROOT / "2026/10/30/child.jsonl"
        transcript.parent.mkdir(parents=True)
        transcript.write_text(json.dumps({"type": "session_meta", "payload": {
            "id": child, "source": {"subagent": {"thread_spawn": {
                "parent_thread_id": parent, "agent_path": "/root/child"}}}}}) + "\n")
        for index in range(3):
            compact = dict(event, transcript_path=str(transcript), trigger="auto")
            for action in ("pre", "post"):
                result = self.run_hook(action, compact)
                self.assertEqual(0, result.returncode, result.stderr)
            # SessionStart has no agent_id in Codex's schema.
            result = self.run_hook("session", self.event(parent, root,
                transcript_path=str(transcript), source="compact"))
            self.assertEqual(0, result.returncode, result.stderr)
            self.assertIn("child-next", json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"])
            self.assertNotIn("parent-next", result.stdout)
            self.assertNotIn("PARENT-ONLY", result.stdout)
            receipt = RECOVERY.readj(RECOVERY.sdir(child) / "recovery-receipt.json")
            self.assertIsNone(receipt["active_task"])
            self.assertEqual({}, receipt["state_files"])
        self.assertEqual(original, RECOVERY.checkpoint_for(parent).read_bytes())
        self.assertFalse(RECOVERY.state_for(parent, root).exists())

    def test_transcript_identity_rejects_mismatch_and_outside_paths(self):
        root = self.project()
        transcript = RECOVERY.SESSIONS_ROOT / "child.jsonl"
        transcript.parent.mkdir(parents=True)
        transcript.write_text(json.dumps({"type": "session_meta", "payload": {
            "id": "child-a", "source": {"subagent": {"thread_spawn": {
                "parent_thread_id": "parent"}}}}}) + "\n")
        for path, agent_id in ((transcript, "child-b"),
                               (self.temp / "outside.jsonl", None)):
            if not path.exists(): shutil.copyfile(transcript, path)
            result = self.run_hook("pre", self.event("parent", root,
                transcript_path=str(path), agent_id=agent_id))
            self.assertNotEqual(0, result.returncode)
        result = self.run_hook("session", self.event("unrelated-root", root,
            transcript_path=str(transcript), source="compact"))
        self.assertNotEqual(0, result.returncode)
        self.assertFalse(RECOVERY.sdir("child-a").exists())
        transcript.write_text("{broken\n")
        result = self.run_hook("session", self.event("parent", root,
            transcript_path=str(transcript), source="compact"))
        self.assertNotEqual(0, result.returncode)
        self.assertFalse(RECOVERY.sdir("parent").exists())

    def test_child_event_rejects_existing_identity_conflict_before_tool_write(self):
        root = self.project()
        RECOVERY.prompt(self.event("existing-primary", root))
        RECOVERY.subagent(self.event("existing-child", root, parent_thread_id="known-parent"))
        for child, parent in (("existing-primary", "root"), ("existing-child", "wrong-parent")):
            result = self.run_hook("tool", self.event(parent, root,
                agent_id=child, parent_thread_id=parent, tool_use_id="must-not-write"))
            self.assertNotEqual(0, result.returncode)
            self.assertFalse((RECOVERY.sdir(child) / "recent-tool-calls").exists())

    def test_nested_transcript_uses_verified_parent_chain(self):
        root = self.project()
        RECOVERY.subagent(self.event("middle", root, parent_thread_id="root"))
        transcript = RECOVERY.SESSIONS_ROOT / "leaf.jsonl"
        transcript.parent.mkdir(parents=True)
        transcript.write_text(json.dumps({"type": "session_meta", "payload": {
            "id": "leaf", "source": {"subagent": {"thread_spawn": {
                "parent_thread_id": "middle"}}}}}) + "\n")
        result = self.run_hook("session", self.event("root", root,
            transcript_path=str(transcript), source="compact"))
        self.assertEqual(0, result.returncode, result.stderr)
        identity = RECOVERY.readj(RECOVERY.session_identity_for("leaf"))
        self.assertEqual("middle", identity["parent_thread_id"])
        self.assertEqual("subagent", identity["session_kind"])
        self.assertFalse(RECOVERY.sdir("root").exists())

    def test_subagent_stop_uses_child_identity_and_reply(self):
        root, parent, child = self.project(), "stop-root", "stop-child"
        event = self.event(parent, root, agent_id=child, agent_type="worker")
        self.assertEqual(0, self.run_hook("subagent", event).returncode)
        RECOVERY.write_checkpoint(child, self.checkpoint())
        transcript = RECOVERY.SESSIONS_ROOT / "child-stop.jsonl"
        transcript.parent.mkdir(parents=True)
        transcript.write_text(json.dumps({"type": "session_meta", "payload": {
            "id": child, "source": {"subagent": {"thread_spawn": {"parent_thread_id": parent}}}}}) + "\n")
        parent_transcript = RECOVERY.SESSIONS_ROOT / "parent-stop.jsonl"
        parent_transcript.write_text(json.dumps({"type": "session_meta", "payload": {"id": parent}}) + "\n")
        result = self.run_hook("stop", dict(event, hook_event_name="SubagentStop",
            transcript_path=str(parent_transcript), agent_transcript_path=str(transcript),
            last_assistant_message="CHILD-REPLY", turn_id="child-turn"))
        self.assertEqual(0, result.returncode, result.stderr)
        saved = RECOVERY.readj(RECOVERY.sdir(child) / "last-assistant-message.json")
        self.assertEqual("CHILD-REPLY", saved["message"])
        self.assertFalse(RECOVERY.sdir(parent).exists())

    def test_child_fallback_requires_postcompact_and_injects_once_before_tool(self):
        root = self.project()
        event = self.event("fallback-parent", root, agent_id="fallback-child")
        self.assertEqual(0, self.run_hook("subagent", event).returncode)
        RECOVERY.write_checkpoint("fallback-child", self.checkpoint(next_action="child-unique-next"))
        self.assertEqual(0, self.run_hook("pre", event).returncode)
        self.assertEqual({"continue": True}, json.loads(self.run_hook("guard", event).stdout))
        self.assertEqual(0, self.run_hook("post", event).returncode)
        result = self.run_hook("guard", dict(event, hook_event_name="PreToolUse"))
        self.assertEqual(0, result.returncode, result.stderr)
        output = json.loads(result.stdout)["hookSpecificOutput"]
        self.assertEqual("PreToolUse", output["hookEventName"])
        self.assertEqual("deny", output["permissionDecision"])
        self.assertIn("child-unique-next", output["additionalContext"])
        self.assertIn("不要递归读取", output["additionalContext"])
        self.assertEqual({"continue": True}, json.loads(self.run_hook("guard", event).stdout))
        self.assertFalse(RECOVERY.sdir("fallback-parent").exists())

    def test_child_guard_and_stop_use_session_cwd_instead_of_tool_workdir(self):
        root = self.project()
        workdir = root / "nested-tool-workdir"
        workdir.mkdir()
        for action in ("guard", "stop"):
            with self.subTest(action=action):
                child = "workdir-child-" + action
                event = self.event("workdir-parent", root, agent_id=child)
                self.assertEqual(0, self.run_hook("subagent", event).returncode)
                identity = RECOVERY.session_identity_for(child).read_bytes()
                RECOVERY.write_checkpoint(child, self.checkpoint(next_action="continue-after-cwd-change"))
                for phase in ("pre", "post"):
                    self.assertEqual(0, self.run_hook(phase, event).returncode)
                result = self.run_hook(action, dict(event, cwd=str(workdir)))
                self.assertEqual(0, result.returncode, result.stderr)
                output = json.loads(result.stdout)
                if action == "guard":
                    self.assertEqual("deny", output["hookSpecificOutput"]["permissionDecision"])
                    context = output["hookSpecificOutput"]["additionalContext"]
                else:
                    self.assertEqual("block", output["decision"])
                    context = output["reason"]
                self.assertIn("continue-after-cwd-change", context)
                self.assertEqual("resolved", RECOVERY.readj(RECOVERY.state_for(child, root))["status"])
                self.assertEqual(identity, RECOVERY.session_identity_for(child).read_bytes())
                self.assertFalse(RECOVERY.sdir("workdir-parent").exists())

    def test_child_guard_still_rejects_frozen_cwd_identity_conflict(self):
        root, child = self.project(), "wrong-frozen-cwd-child"
        event = self.event("cwd-parent", root, agent_id=child)
        self.assertEqual(0, self.run_hook("subagent", event).returncode)
        RECOVERY.write_checkpoint(child, self.checkpoint())
        for action in ("pre", "post"):
            self.assertEqual(0, self.run_hook(action, event).returncode)
        state = RECOVERY.readj(RECOVERY.state_for(child, root))
        state["cwd"] = str(root / "wrong-frozen-cwd")
        RECOVERY.save_state(child, state)
        result = self.run_hook("guard", event)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual("deny", json.loads(result.stdout)["hookSpecificOutput"]["permissionDecision"])
        result = RECOVERY.readj(RECOVERY.sdir(child) / "recovery-result.json")
        self.assertEqual("conflict", result["status"])
        self.assertIn("cwd does not match", result["reason"])

    def test_normal_session_recovery_and_parent_never_trigger_child_guard(self):
        root = self.project()
        for child in (None, "native-session-child"):
            event = self.event("native-parent", root, agent_id=child)
            self.assertEqual(0, self.run_hook("subagent" if child else "prompt", event).returncode)
            RECOVERY.write_checkpoint(child or "native-parent", self.checkpoint())
            for action in ("pre", "post"):
                self.assertEqual(0, self.run_hook(action, event).returncode)
            if child:
                result = self.run_hook("session", dict(event, source="compact"))
                self.assertEqual(0, result.returncode, result.stderr)
            self.assertEqual({"continue": True}, json.loads(self.run_hook("guard", event).stdout))

    def test_child_stop_restores_pending_compaction_before_accepting_final(self):
        root = self.project()
        event = self.event("stop-fallback-parent", root, agent_id="stop-fallback-child")
        self.assertEqual(0, self.run_hook("subagent", event).returncode)
        RECOVERY.write_checkpoint("stop-fallback-child", self.checkpoint(next_action="finish-after-recovery"))
        for action in ("pre", "post"):
            self.assertEqual(0, self.run_hook(action, event).returncode)
        payload = dict(event, hook_event_name="SubagentStop", last_assistant_message="premature final")
        result = self.run_hook("stop", payload)
        self.assertEqual(0, result.returncode, result.stderr)
        output = json.loads(result.stdout)
        self.assertEqual("block", output["decision"])
        self.assertIn("finish-after-recovery", output["reason"])
        path = RECOVERY.sdir("stop-fallback-child") / "last-assistant-message.json"
        self.assertFalse(path.exists())
        self.assertEqual(0, self.run_hook("stop", dict(payload, last_assistant_message="verified final")).returncode)
        self.assertEqual("verified final", RECOVERY.readj(path)["message"])

    def test_large_child_context_keeps_checkpoint_and_full_evidence_without_full_reload(self):
        root, child = self.project(), "bounded-child"
        event = self.event(child, root, parent_thread_id="bounded-parent")
        RECOVERY.subagent(event)
        RECOVERY.write_checkpoint(child, self.checkpoint(next_action="bounded-unique-next"))
        state = {"capture_id": "bounded-capture"}
        state["checkpoint"] = RECOVERY.freeze_checkpoint(child, state["capture_id"])
        full = "complete evidence " * 2000
        context = RECOVERY.bound_recovery_context(event, state, full)
        self.assertIn("bounded-unique-next", context)
        self.assertIn("不必整份读入历史索引", context)
        self.assertLess(len(context), RECOVERY.RECOVERY_CONTEXT_LIMIT)
        path = RECOVERY.sdir(child) / "captures" / state["capture_id"] / "recovery-context.txt"
        self.assertEqual(full, path.read_text())
        self.assertIn(RECOVERY.sha(path), context)

    def test_bounded_child_context_surfaces_earliest_post_checkpoint_facts(self):
        root, child = self.project(), "lagging-bounded-child"
        event = self.event(child, root, parent_thread_id="lagging-parent")
        RECOVERY.subagent(event)
        checkpoint = RECOVERY.write_checkpoint(child, self.checkpoint(next_action="run effect 2"))
        state = {"capture_id": "lagging-capture", "checkpoint": RECOVERY.freeze_checkpoint(child, "lagging-capture")}
        capture = RECOVERY.sdir(child) / "captures" / state["capture_id"]
        capture.mkdir(parents=True, exist_ok=True)
        response = RECOVERY.sdir(child) / "recent-tool-results" / "lagging.json"
        RECOVERY.atomic(response, {"tool_response": "saved original result"})
        observations = []
        for index in range(5):
            observations.append({"tool_use_id": "lag-{}".format(index), "tool_name": "Bash",
                "captured_at": RECOVERY.now(),
                "scope": RECOVERY.execution_scope(event), "tool_input": {"command": "effect {}".format(index)},
                "response_path": str(response), "response_hash": RECOVERY.sha(response)})
        package = {"session_id": child, "capture_id": state["capture_id"],
                   "scope": RECOVERY.execution_scope(event), "tool_observations": observations,
                   "assistant_messages": {"coverage": "complete", "source": "transcript", "issues": [], "messages": []}, "gaps": []}
        package_path = capture / "inprogress-recovery.json"
        RECOVERY.atomic(package_path, package)
        state["inprogress_recovery"] = {"path": str(package_path), "hash": RECOVERY.sha(package_path)}
        context = RECOVERY.bound_recovery_context(event, state, "x" * (RECOVERY.RECOVERY_CONTEXT_LIMIT + 1))
        self.assertIn("checkpoint 可能滞后", context)
        self.assertIn("lag-0", context)
        self.assertIn("lag-1", context)
        self.assertIn("lag-2", context)
        self.assertNotIn("lag-3", context)
        self.assertIn(str(response), context)
        self.assertEqual(checkpoint["updated_at"], RECOVERY.readj(RECOVERY.checkpoint_for(child))["updated_at"])

    def test_explicit_unknown_session_is_rejected(self):
        root = self.project()
        event = self.event("known-session", root)
        RECOVERY.prompt(event)
        env = dict(os.environ, CODEX_THREAD_ID="known-session", CODEX_RECOVERY_ROOT=str(RECOVERY.ROOT), PYTHONDONTWRITEBYTECODE="1")
        result = subprocess.run([sys.executable, str(Path(__file__).with_name("compaction_recovery.py")), "checkpoint", "--session-id", "wrong-session",
                                 json.dumps(self.checkpoint())], text=True, capture_output=True, env=env)
        self.assertNotEqual(0, result.returncode)
        self.assertIn("identity missing", result.stderr)

    def test_subagent_scope_ignores_parent_loop_state(self):
        root, parent, child = self.project(), "parent-loop", "child-loop"
        (root / "docs" / ".loop-state.json").write_text(json.dumps({
            "current_role": "agent-loop", "operation_state": "waiting_for_agent_done",
            "exact_next_action": "accept parent handoff"}), encoding="utf-8")
        event = self.event(child, root, source={"subagent": {
            "thread_spawn": {"parent_thread_id": parent, "agent_path": "/root/child"}
        }})
        RECOVERY.prompt(event)
        RECOVERY.write_checkpoint(child, self.checkpoint())
        scope = RECOVERY.execution_scope(event)
        self.assertEqual("subagent", scope["session_kind"])
        self.assertEqual(child, scope["session_id"])
        self.assertNotIn("role", scope)
        self.assertNotIn("handoff", scope)

    def test_parent_and_child_long_task_recovery_are_isolated(self):
        root, parent, child = self.project(), "parent-long", "child-long"
        parent_event = self.event(parent, root)
        child_event = self.event(child, root, source={"subagent": {
            "thread_spawn": {"parent_thread_id": parent, "agent_path": "/root/child"}
        }})
        RECOVERY.prompt(parent_event); RECOVERY.prompt(child_event)
        RECOVERY.write_checkpoint(parent, self.checkpoint(next_action="parent-next"))
        RECOVERY.write_checkpoint(child, self.checkpoint(next_action="child-next"))
        for index in range(105):
            RECOVERY.tool(dict(child_event, tool_use_id="child-{}".format(index), tool_name="Bash",
                               tool_input={"command": "child-{}".format(index)},
                               tool_response={"output": "CHILD-{}".format(index)}))
        transcript = self.temp / "child-transcript.jsonl"
        transcript.write_text(json.dumps({"type": "session_meta", "payload": {"id": child}}) + "\n", encoding="utf-8")
        child_event = dict(child_event, transcript_path=str(transcript))
        RECOVERY.pre(child_event)
        state = RECOVERY.readj(RECOVERY.state_for(child, root))
        facts = RECOVERY.read_inprogress(child, state)["tool_observations"]
        self.assertEqual(105, len(facts))
        self.assertTrue(all(x["scope"]["session_id"] == child for x in facts))
        self.assertFalse((RECOVERY.sdir(parent) / "observed-tool-ledger.jsonl").exists())
        RECOVERY.pre(dict(parent_event, trigger="auto"))
        parent_state = RECOVERY.readj(RECOVERY.state_for(parent, root))
        self.assertEqual(parent, parent_state["session_id"])
        self.assertEqual("parent-next", RECOVERY.latest_checkpoint(parent)[0]["next_action"])

    def test_command_entrypoint_dispatches_hook(self):
        event = json.dumps(self.event("entrypoint", self.project()))
        env = dict(os.environ, CODEX_RECOVERY_ROOT=str(RECOVERY.ROOT), PYTHONDONTWRITEBYTECODE="1")
        result = subprocess.run([sys.executable, str(Path(__file__).with_name("compaction_recovery.py")), "prompt"],
                                input=event, text=True, capture_output=True, env=env)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual("UserPromptSubmit", json.loads(result.stdout)["hookSpecificOutput"]["hookEventName"])

    def test_checkpoint_falls_back_to_spool_when_home_is_read_only(self):
        original = RECOVERY.atomic
        with mock.patch.object(RECOVERY, "atomic", side_effect=lambda path, value: (
                (_ for _ in ()).throw(PermissionError("read only")) if path == RECOVERY.checkpoint_for("spool")
                else original(path, value))):
            RECOVERY.write_checkpoint("spool", self.checkpoint())
        self.assertTrue(RECOVERY.spool_checkpoint_for("spool").is_file())


class InProgressRecoveryTest(unittest.TestCase):
    setUp = RecoveryTest.setUp
    project = RecoveryTest.project
    event = RecoveryTest.event
    checkpoint = RecoveryTest.checkpoint
    role_marker = RecoveryTest.role_marker
    def prepare(self, session="long-task", role=None):
        root = self.project()
        RECOVERY.write_checkpoint(session, self.checkpoint())
        transcript = self.temp / "transcript.jsonl"
        self.line(transcript, {"type": "session_meta", "payload": {"id": session}})
        if role:
            (root / "docs/.loop-state.json").write_text(json.dumps({
                "current_role": role, "operation_state": "in_progress",
                "current_handoff": {"handoff_id": "h1", "generation": 1,
                                    "claim_token": "PRIVATE-CLAIM", "tasks": [{"task": "T1", "revision": 0}]}}))
        return root, session, transcript

    def line(self, path, value):
        with path.open("a") as stream: stream.write(json.dumps(value) + "\n")

    def message(self, path, message_id, text, phase="commentary", **extra):
        self.line(path, {"type": "response_item", "payload": dict({
            "type": "message", "role": "assistant", "status": "completed", "id": message_id,
            "phase": phase, "content": [{"type": "output_text", "text": text}]}, **extra)})

    def call(self, root, session, index):
        return dict(self.event(session, root), tool_use_id="call-{}".format(index), tool_name="Bash",
                    tool_input={"command": "check-{}".format(index)},
                    tool_response={"exit_code": 0, "output": "RESULT-{}".format(index)})

    def capture(self, root, session, transcript=None, **extra):
        event = self.event(session, root, transcript_path=str(transcript) if transcript else None, **extra)
        RECOVERY.pre(event)
        state = RECOVERY.readj(RECOVERY.state_for(session, root))
        return event, state

    def context(self, event):
        text = RECOVERY.session(dict(event, source="compact"))["hookSpecificOutput"]["additionalContext"]
        if "完整历史与控制信息已保存" in text:
            state = RECOVERY.readj(RECOVERY.state_for(event["session_id"], event["cwd"]))
            text = (RECOVERY.sdir(event["session_id"]) / "captures" / state["capture_id"] / "recovery-context.txt").read_text()
        return text

    def test_full_tool_index_survives_window_and_missed_checkpoint(self):
        root, session, transcript = self.prepare()
        for index in range(105): RECOVERY.tool(self.call(root, session, index))
        event, state = self.capture(root, session, transcript)
        value = RECOVERY.read_inprogress(session, state)
        self.assertEqual(105, len(value["tool_observations"]))
        context = self.context(event)
        self.assertIn("check-104", context)
        self.assertNotIn("check-0", context)
        index_path = RECOVERY.sdir(session) / "captures" / state["capture_id"] / "recovery-index.json"
        index = RECOVERY.readj(index_path)
        self.assertEqual(105, index["facts_after_checkpoint"])
        self.assertEqual(5, len(index["facts"]))
        self.assertIn(str(index_path), context)
        self.assertIn("不要读取 recovery-context.txt 或 inprogress-recovery.json 全文", context)
        audit = (RECOVERY.sdir(session) / "captures" / state["capture_id"] / "recovery-context.txt").read_text()
        self.assertIn("check-0", audit)
        self.assertEqual(1, len(RECOVERY.latest_checkpoint(session)[0]["completed_steps"]))
        self.assertEqual(20, len(RECOVERY.recent_calls(RECOVERY.sdir(session) / "recent-tool-calls/rolling.jsonl")))

    def test_all_visible_messages_and_three_compaction_cycles(self):
        root, session, transcript = self.prepare()
        for cycle in range(3):
            expected = ["cycle-{}-{}".format(cycle, i) for i in range(8)]
            for index, text in enumerate(expected): self.message(transcript, text, text, "final" if index == 7 else "commentary")
            self.message(transcript, "hidden", "HIDDEN", "analysis")
            self.line(transcript, {"type": "response_item", "payload": {"type": "reasoning", "summary": "HIDDEN"}})
            event, state = self.capture(root, session, transcript)
            history = RECOVERY.read_inprogress(session, state)["assistant_messages"]
            self.assertEqual("complete", history["coverage"])
            self.assertEqual(expected, [x["text"] for x in history["messages"]])
            RECOVERY.post(event)
            self.context(event)
            self.line(transcript, {"type": "compacted", "payload": {"replacement_history": []}})

    def test_first_install_uses_last_real_compaction_boundary(self):
        root, session, transcript = self.prepare()
        self.message(transcript, "old", "BEFORE")
        self.line(transcript, {"type": "compacted", "payload": {}})
        self.message(transcript, "new", "AFTER")
        _, state = self.capture(root, session, transcript)
        self.assertEqual(["AFTER"], [x["text"] for x in RECOVERY.read_inprogress(session, state)["assistant_messages"]["messages"]])

    def test_failed_pre_does_not_advance_cursor(self):
        root, session, transcript = self.prepare()
        self.message(transcript, "first", "FIRST")
        _, first = self.capture(root, session, transcript)
        self.assertFalse((RECOVERY.sdir(session) / "assistant-messages/cursor.json").exists())
        self.message(transcript, "second", "SECOND")
        event, second = self.capture(root, session, transcript)
        self.assertNotEqual(first["capture_id"], second["capture_id"])
        self.assertEqual(2, second["inprogress_recovery"]["message_count"])
        RECOVERY.post(event)

    def test_tool_duplicates_conflicts_and_concurrent_writers(self):
        root, session, _ = self.prepare()
        event = self.call(root, session, 1)
        RECOVERY.tool(event)
        RECOVERY.tool(event)
        bad = dict(event, tool_response={"output": "CONFLICT"})
        self.assertIn("缺口", RECOVERY.tool(bad)["systemMessage"])
        bad_input = dict(event, tool_input={"command": "different"})
        self.assertIn("缺口", RECOVERY.tool(bad_input)["systemMessage"])
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda i: RECOVERY.tool(self.call(root, session, i)), range(2, 18)))
        records = RECOVERY.json_lines(RECOVERY.sdir(session) / "observed-tool-ledger.jsonl")
        self.assertEqual(17, len(records))
        self.assertTrue(all(Path(x["response_path"]).is_file() and RECOVERY.sha(Path(x["response_path"])) == x["response_hash"] for x in records))

    def test_stop_fallback_is_partial_deduplicated_and_redacted(self):
        root, session, _ = self.prepare()
        event = dict(self.event(session, root), turn_id="turn-1", last_assistant_message="API_KEY=secret-one")
        RECOVERY.stop(event)
        RECOVERY.stop(event)
        _, state = self.capture(root, session)
        history = RECOVERY.read_inprogress(session, state)["assistant_messages"]
        self.assertEqual("partial", history["coverage"])
        self.assertEqual(1, len(history["messages"]))
        self.assertNotIn("secret-one", json.dumps(history))

    def test_transcript_redacts_bare_assignments_json_and_excludes_other_roles(self):
        root, session, transcript = self.prepare()
        self.message(transcript, "visible", 'API_KEY=secret-one TOKEN=secret-two {"password":"secret-three"}')
        self.message(transcript, "user", "USER_TEXT", role="user")
        self.message(transcript, "draft", "UNFINISHED", status="in_progress")
        _, state = self.capture(root, session, transcript)
        history = RECOVERY.read_inprogress(session, state)["assistant_messages"]
        self.assertEqual(1, len(history["messages"]))
        self.assertNotIn("secret-", json.dumps(history))
        self.assertNotIn("USER_TEXT", json.dumps(history))

    def test_transcript_discovery_uses_exact_session_id(self):
        root, session, transcript = self.prepare()
        discovered = RECOVERY.SESSIONS_ROOT / "2026/10/29" / ("rollout-" + session + ".jsonl")
        discovered.parent.mkdir(parents=True)
        discovered.write_bytes(transcript.read_bytes())
        self.message(discovered, "discovered", "DISCOVERED")
        _, state = self.capture(root, session)
        self.assertEqual("complete", RECOVERY.read_inprogress(session, state)["assistant_messages"]["coverage"])
        self.assertIn("DISCOVERED", json.dumps(RECOVERY.read_inprogress(session, state)))

    def test_tool_hook_subprocess_writes_ledger_in_private_recovery_root(self):
        root, session, _ = self.prepare()
        env = dict(os.environ, CODEX_THREAD_ID=session, CODEX_RECOVERY_ROOT=str(RECOVERY.ROOT),
                   CODEX_RECOVERY_SPOOL_ROOT=str(RECOVERY.SPOOL_ROOT), CODEX_COMPACT_AFTER_LOOP_ROOT=str(self.temp / "markers"),
                   CODEX_RECOVERY_SESSIONS_ROOT=str(RECOVERY.SESSIONS_ROOT), PYTHONDONTWRITEBYTECODE="1")
        result = subprocess.run([sys.executable, str(Path(__file__).with_name("compaction_recovery.py")), "tool"],
            input=json.dumps(self.call(root, session, 55)), text=True, capture_output=True, env=env)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual({"continue": True}, json.loads(result.stdout))
        path = RECOVERY.sdir(session) / "observed-tool-ledger.jsonl"
        self.assertEqual(1, len(RECOVERY.json_lines(path)))
        self.assertEqual(0o600, path.stat().st_mode & 0o777)

    def test_wrong_transcript_identity_and_corrupt_lines_are_partial(self):
        root, session, transcript = self.prepare()
        with transcript.open("a") as stream: stream.write('{"broken":\n')
        self.message(transcript, "good", "GOOD")
        _, state = self.capture(root, session, transcript)
        self.assertEqual("partial", RECOVERY.read_inprogress(session, state)["assistant_messages"]["coverage"])
        transcript.write_text(json.dumps({"type": "session_meta", "payload": {"id": "other-session"}}) + "\n")
        _, state = self.capture(root, session, transcript)
        self.assertEqual("stop_fallback", RECOVERY.read_inprogress(session, state)["assistant_messages"]["source"])

    def test_oversized_context_is_complete_on_disk_and_bounded_inline(self):
        root, session, transcript = self.prepare()
        for index in range(15): self.message(transcript, str(index), "{}-".format(index) + "visible" * 1000)
        event, state = self.capture(root, session, transcript)
        context = RECOVERY.session(dict(event, source="compact"))["hookSpecificOutput"]["additionalContext"]
        self.assertLessEqual(len(context), 12000)
        full = RECOVERY.sdir(session) / "captures" / state["capture_id"] / "recovery-context.txt"
        self.assertIn(str(full), context)
        self.assertIn(RECOVERY.sha(full), context)
        self.assertIn("14-" + "visible" * 1000, full.read_text())

    def test_failed_recovery_context_write_does_not_advance_message_cursor(self):
        root, session, transcript = self.prepare()
        for index in range(15): self.message(transcript, str(index), "{}-".format(index) + "visible" * 1000)
        event, state = self.capture(root, session, transcript)
        cursor = RECOVERY.sdir(session) / "assistant-messages/cursor.json"
        RECOVERY.post(event)
        self.assertFalse(cursor.exists())
        original = RECOVERY.atomic_text
        with mock.patch.object(RECOVERY, "atomic_text", side_effect=lambda path, value: (
                (_ for _ in ()).throw(PermissionError("fixture blocked")) if path.name == "recovery-context.txt"
                else original(path, value))):
            context = RECOVERY.session(dict(event, source="compact"))["hookSpecificOutput"]["additionalContext"]
        self.assertIn("完整文件写入失败", context)
        self.assertFalse(cursor.exists())
        self.message(transcript, "later", "LATER")
        _, next_state = self.capture(root, session, transcript)
        recovered = RECOVERY.read_inprogress(session, next_state)["assistant_messages"]["messages"]
        self.assertEqual(16, len(recovered))
        self.assertEqual("LATER", recovered[-1]["text"])

    def test_changed_scope_does_not_reuse_old_facts(self):
        root, session, transcript = self.prepare(role="dev-loop")
        RECOVERY.tool(self.call(root, session, 1))
        event, state = self.capture(root, session, transcript)
        self.assertNotIn("PRIVATE-CLAIM", json.dumps(RECOVERY.read_inprogress(session, state)))
        path = root / "docs/.loop-state.json"
        value = RECOVERY.readj(path)
        value["current_handoff"]["generation"] = 2
        path.write_text(json.dumps(value))
        self.assertIn("身份冲突", self.context(event))

    def test_same_handoff_state_transition_preserves_facts(self):
        root, session, transcript = self.prepare(role="dev-loop")
        RECOVERY.tool(self.call(root, session, 1))
        path = root / "docs/.loop-state.json"
        state = RECOVERY.readj(path)
        state["current_handoff"].update(status="awaiting_acceptance", updated_at="now")
        path.write_text(json.dumps(state))
        _, snapshot = self.capture(root, session, transcript)
        self.assertEqual(1, snapshot["inprogress_recovery"]["tool_count"])

    def test_result_corruption_and_package_corruption_are_visible(self):
        root, session, transcript = self.prepare()
        RECOVERY.tool(self.call(root, session, 1))
        event, state = self.capture(root, session, transcript)
        item = RECOVERY.read_inprogress(session, state)["tool_observations"][0]
        Path(item["response_path"]).write_text("changed")
        self.assertIn("missing_or_hash_mismatch", self.context(event))
        event, state = self.capture(root, session, transcript)
        Path(state["inprogress_recovery"]["path"]).write_text("changed package")
        self.assertIn("缺口", self.context(event))

    def test_write_failure_reports_gap_and_keeps_tool_result(self):
        root, session, _ = self.prepare()
        original = RECOVERY.append
        with mock.patch.object(RECOVERY, "append", side_effect=lambda path, value: (
                (_ for _ in ()).throw(PermissionError("fixture blocked")) if path.name == "observed-tool-ledger.jsonl"
                else original(path, value))):
            result = RECOVERY.tool(self.call(root, session, 1))
        self.assertIn("缺口", result["systemMessage"])
        self.assertEqual(1, len(RECOVERY.recent_calls(RECOVERY.sdir(session) / "recent-tool-calls/rolling.jsonl")))

    def test_manual_waiting_complete_and_loop_completion_do_not_enable_new_package(self):
        root, session, transcript = self.prepare()
        _, state = self.capture(root, session, transcript, trigger="manual")
        self.assertNotIn("inprogress_recovery", state)
        RECOVERY.write_checkpoint(session, self.checkpoint("complete"))
        _, state = self.capture(root, session, transcript)
        self.assertNotIn("inprogress_recovery", state)
        RECOVERY.write_checkpoint(session, self.checkpoint())
        self.role_marker(session, "turn-1", root, "agent-loop", completion="dispatched")
        _, state = self.capture(root, session, transcript, turn_id="turn-1")
        self.assertNotIn("inprogress_recovery", state)
        (root / "docs/.loop-state.json").write_text(json.dumps({"current_role": "agent-loop", "operation_state": "waiting_for_agent_done"}))
        _, state = self.capture(root, session, transcript)
        self.assertNotIn("inprogress_recovery", state)


class SemanticRecoveryTest(unittest.TestCase):
    setUp = InProgressRecoveryTest.setUp
    project = InProgressRecoveryTest.project
    checkpoint = InProgressRecoveryTest.checkpoint
    event = InProgressRecoveryTest.event
    prepare = InProgressRecoveryTest.prepare
    line = InProgressRecoveryTest.line
    call = InProgressRecoveryTest.call
    capture = InProgressRecoveryTest.capture
    def understanding(self):
        return {"goal": "修复批量导入且保留前导零", "confirmed": ["CAUSE: shared normalization drops leading zero; evidence=trace.json"],
                "changes": ["READ_ONLY: 尚无代码修改"], "ruled_out": ["REJECT: integer cast conflates 007 and 7"],
                "validation": ["BOUNDARY: single path inspected; batch not verified"],
                "open_questions": ["OPEN: check direct consumer"], "in_flight": ["JOB: original-job-17 pending"]}

    def test_understanding_roundtrip_merge_and_objective_isolation(self):
        value = self.checkpoint()
        value["task_understanding"] = self.understanding()
        first = RECOVERY.write_checkpoint("semantic", value)
        second = RECOVERY.write_checkpoint("semantic", self.checkpoint())
        self.assertEqual(first["task_understanding"], second["task_understanding"])
        value["task_understanding"] = {"changes": ["shared helper fixed"]}
        third = RECOVERY.write_checkpoint("semantic", value)
        self.assertEqual(first["task_understanding"]["confirmed"], third["task_understanding"]["confirmed"])
        self.assertEqual(["shared helper fixed"], third["task_understanding"]["changes"])
        third["status"] = "complete"
        RECOVERY.write_checkpoint("semantic", third)
        new = self.checkpoint()
        new["objective_id"] = "different-goal"
        self.assertNotIn("task_understanding", RECOVERY.write_checkpoint("semantic", new))

    def test_understanding_rejects_bad_shape_without_overwriting_checkpoint(self):
        original = RECOVERY.write_checkpoint("shape", self.checkpoint())
        for invalid in ([], {"unknown": "bad"}, {"confirmed": [{"text": "bad"}]}):
            value = self.checkpoint()
            value["task_understanding"] = invalid
            with self.assertRaises(ValueError): RECOVERY.write_checkpoint("shape", value)
            self.assertEqual(original, RECOVERY.latest_checkpoint("shape")[0])

    def test_reading_findings_survive_bounded_primary_and_child_recovery(self):
        for child in (False, True):
            session = "semantic-child" if child else "semantic-primary"
            root = self.project(session)
            transcript = self.temp / (session + ".jsonl")
            self.line(transcript, {"type": "session_meta", "payload": {"id": session}})
            event = self.event(session, root, transcript_path=str(transcript))
            if child:
                event["parent_thread_id"] = "semantic-parent"
                RECOVERY.subagent(event)
            value = self.checkpoint()
            value["task_understanding"] = self.understanding()
            RECOVERY.write_checkpoint(session, value)
            for index in range(30): RECOVERY.tool(self.call(root, session, index))
            RECOVERY.pre(event)
            text = RECOVERY.session(dict(event, source="compact"))["hookSpecificOutput"]["additionalContext"]
            self.assertLessEqual(len(text), RECOVERY.RECOVERY_CONTEXT_LIMIT)
            for content in self.understanding().values():
                self.assertIn(content[0] if isinstance(content, list) else content, text)
            self.assertIn("不是平台权限设置", text)

    def test_oversized_understanding_keeps_every_section_and_next_action(self):
        root, session, transcript = self.prepare()
        value = self.checkpoint()
        value["task_understanding"] = {key: label + "x" * 12000 for key, label in RECOVERY.UNDERSTANDING_FIELDS}
        RECOVERY.write_checkpoint(session, value)
        event, _ = self.capture(root, session, transcript)
        text = RECOVERY.session(dict(event, source="compact"))["hookSpecificOutput"]["additionalContext"]
        self.assertLessEqual(len(text), RECOVERY.RECOVERY_CONTEXT_LIMIT)
        for _, label in RECOVERY.UNDERSTANDING_FIELDS: self.assertIn(label, text)
        self.assertIn("run next", text)
        self.assertIn("未完整注入", text)
        self.assertIn("sha256=", text)

    def test_oversized_step_metadata_cannot_displace_understanding(self):
        root, session, transcript = self.prepare()
        value = self.checkpoint()
        value.update(current_step="current " + "x" * 15000, next_action="next " + "y" * 15000,
                     task_understanding=self.understanding())
        RECOVERY.write_checkpoint(session, value)
        for index in range(30): RECOVERY.tool(self.call(root, session, index))
        event, _ = self.capture(root, session, transcript)
        text = RECOVERY.session(dict(event, source="compact"))["hookSpecificOutput"]["additionalContext"]
        self.assertLessEqual(len(text), RECOVERY.RECOVERY_CONTEXT_LIMIT)
        self.assertIn('"objective_id": ' + json.dumps(value["objective_id"]), text)
        self.assertIn("CAUSE:", text)
        self.assertIn("current ", text)
        self.assertIn("next ", text)

    def test_manual_and_resume_keep_core_understanding(self):
        root, session, _ = self.prepare()
        value = self.checkpoint()
        value["task_understanding"] = self.understanding()
        RECOVERY.write_checkpoint(session, value)
        event = self.event(session, root, trigger="manual")
        RECOVERY.pre(event)
        text = RECOVERY.session(dict(event, source="resume"))["hookSpecificOutput"]["additionalContext"]
        self.assertIn("CAUSE:", text)
        self.assertIn("BOUNDARY:", text)

    def test_prompt_captures_reading_conclusions_and_remains_within_hook_budget(self):
        context = RECOVERY.prompt(self.event("semantic-prompt", self.project()))["hookSpecificOutput"]["additionalContext"]
        self.assertIn("task_understanding", context)
        self.assertIn("阅读成果也要立即保存", context)
        self.assertLessEqual(len(context), 1800)


if __name__ == "__main__":
    unittest.main()
