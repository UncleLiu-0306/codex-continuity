#!/usr/bin/env python3
import importlib.util
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock


SPEC = importlib.util.spec_from_file_location("compact_loop_turn", Path(__file__).with_name("compact_loop_turn.py"))
HOOK = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(HOOK)


class CompactLoopTurnTest(unittest.TestCase):
    def setUp(self):
        self.temp = Path(tempfile.mkdtemp(prefix="compact-loop-turn-test-")).resolve()
        self.addCleanup(shutil.rmtree, self.temp)
        HOOK.COMPACT.ROOT = self.temp
        HOOK.MARKERS = self.temp / "turns"
        self.event = {"session_id": "thread-1", "turn_id": "turn-1", "cwd": str(self.temp)}

    def register(self):
        return HOOK.register(dict(self.event, prompt="继续"))

    def register_heartbeat(self):
        return HOOK.register(dict(self.event, prompt="<heartbeat><automation_id>a</automation_id><instructions>you are agent-loop</instructions></heartbeat>"))

    def state_path(self):
        path = self.temp / "docs" / ".loop-state.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    def test_register_records_state_without_prompt_role(self):
        self.state_path().write_text('{"status":"pending"}\n')
        self.register()
        marker = HOOK.COMPACT.read_json(HOOK.marker_path("thread-1", "turn-1"))
        self.assertEqual(HOOK.state_fingerprint(self.temp), marker["loop_state_before"])
        self.assertEqual(HOOK.signal_fingerprint(self.temp), marker["signal_fingerprint_before"])
        self.assertNotIn("role", marker)

    def test_register_records_declared_heartbeat_role(self):
        event = dict(self.event, prompt="<heartbeat><instructions>你是 AI 搜索的 agent-loop，一次只执行一个轮询周期。</instructions></heartbeat>")
        HOOK.register(event)
        marker = HOOK.COMPACT.read_json(HOOK.marker_path("thread-1", "turn-1"))
        self.assertEqual("agent-loop", marker["role"])

    def test_register_records_heartbeat_role_from_automation_id(self):
        event = dict(self.event, prompt=(
            "<heartbeat><automation_id>ai-v1-2-0-agent-loop</automation_id>"
            "<instructions>只执行一个轮询周期</instructions></heartbeat>"
        ))
        HOOK.register(event)
        marker = HOOK.COMPACT.read_json(HOOK.marker_path("thread-1", "turn-1"))
        self.assertEqual("agent-loop", marker["role"])

    def test_register_blocks_only_heartbeat_during_compaction(self):
        heartbeat = dict(self.event, prompt="<heartbeat><automation_id>a</automation_id><instructions>poll</instructions></heartbeat>")
        with mock.patch.object(HOOK.COMPACT, "active_compaction", return_value=True):
            result = HOOK.register(heartbeat)
            user_result = HOOK.register(dict(self.event, turn_id="turn-2", prompt="请解释 <heartbeat>"))
        self.assertEqual("block", result["decision"])
        self.assertFalse(HOOK.marker_path("thread-1", "turn-1").exists())
        self.assertTrue(user_result["continue"])
        self.assertTrue(HOOK.marker_path("thread-1", "turn-2").exists())

    def test_register_records_explicit_skill_role(self):
        HOOK.register(dict(self.event, prompt="[$dev-loop](/Users/test/.agents/skills/dev-loop/SKILL.md)"))
        marker = HOOK.COMPACT.read_json(HOOK.marker_path("thread-1", "turn-1"))
        self.assertEqual("dev-loop", marker["role"])

    def test_changed_state_without_completion_does_not_submit(self):
        self.register()
        self.state_path().write_text('{"status":"awaiting_acceptance"}\n')
        with mock.patch.object(HOOK.COMPACT, "submit_turn_from_cli", return_value={"request_id": "a" * 24}) as submit:
            HOOK.stop(self.event)
        submit.assert_not_called()

    def test_stop_fallback_submits_agent_handoff_when_cli_marker_is_missing(self):
        self.register_heartbeat()
        self.state_path().write_text('{"status":"pending","revision":2}\n')
        (self.temp / "docs" / ".pending-task.json").write_text('{"task":"T1"}\n')
        event = dict(self.event, last_assistant_message=(
            "<heartbeat><decision>NOTIFY</decision>"
            "<message>已重开 Revision 1，写入 pending。</message></heartbeat>"
        ))
        with mock.patch.object(HOOK.COMPACT, "submit_turn_from_cli", return_value={"request_id": "a" * 24}) as submit:
            HOOK.stop(event)
        submit.assert_called_once()
        marker = HOOK.COMPACT.read_json(HOOK.marker_path("thread-1", "turn-1"))
        self.assertEqual("stop_fallback", marker["completion_source"])
        self.assertEqual("rerouted", marker["completion"])

    def test_stop_recovers_unregistered_heartbeat_with_stable_handoff(self):
        self.state_path().write_text('{"status":"pending","revision":2}\n')
        (self.temp / "docs" / ".pending-task.json").write_text('{"task":"T1"}\n')
        event = dict(self.event, last_assistant_message=(
            "<heartbeat><automation_id>project-agent-loop</automation_id>"
            "<decision>NOTIFY</decision><message>已重开 Revision 1。</message></heartbeat>"
        ))
        with mock.patch.object(HOOK.COMPACT, "submit_turn_from_cli", return_value={"request_id": "a" * 24}) as submit:
            HOOK.stop(event)
        submit.assert_called_once()
        marker = HOOK.COMPACT.read_json(HOOK.marker_path("thread-1", "turn-1"))
        self.assertEqual("stop_unregistered_fallback", marker["completion_source"])
        self.assertEqual("rerouted", marker["completion"])

    def test_stop_does_not_recover_unregistered_quiet_heartbeat(self):
        event = dict(self.event, last_assistant_message=(
            "<heartbeat><automation_id>project-agent-loop</automation_id>"
            "<decision>DONT_NOTIFY</decision><message>暂无信号。</message></heartbeat>"
        ))
        with mock.patch.object(HOOK.COMPACT, "submit_turn_from_cli") as submit:
            HOOK.stop(event)
        submit.assert_not_called()
        self.assertFalse(HOOK.marker_path("thread-1", "turn-1").exists())

    def test_stop_fallback_submits_dev_handoff_when_done_is_ready(self):
        self.event["prompt"] = "<heartbeat><automation_id>dev</automation_id><instructions>you are dev-loop</instructions></heartbeat>"
        self.register_heartbeat()
        self.state_path().write_text('{"status":"awaiting_acceptance"}\n')
        (self.temp / "docs" / ".agent-done.json").write_text('{"status":"passed"}\n')
        event = dict(self.event, last_assistant_message=(
            "<heartbeat><decision>NOTIFY</decision>"
            "<message>任务已交接验收。</message></heartbeat>"
        ))
        marker = HOOK.COMPACT.read_json(HOOK.marker_path("thread-1", "turn-1"))
        marker["role"] = "dev-loop"
        HOOK.COMPACT.atomic_json(HOOK.marker_path("thread-1", "turn-1"), marker)
        with mock.patch.object(HOOK.COMPACT, "submit_turn_from_cli", return_value={"request_id": "a" * 24}) as submit:
            HOOK.stop(event)
        submit.assert_called_once()

    def test_stop_fallback_rejects_polling_and_recovery(self):
        for message in (
            "<heartbeat><decision>DONT_NOTIFY</decision></heartbeat>",
            "<heartbeat><decision>NOTIFY</decision> resume_required=true</heartbeat>",
        ):
            self.event["turn_id"] = "turn-" + str(len(message))
            self.register_heartbeat()
            self.state_path().write_text('{"status":"pending"}\n')
            with mock.patch.object(HOOK.COMPACT, "submit_turn_from_cli") as submit:
                HOOK.stop(dict(self.event, last_assistant_message=message))
            submit.assert_not_called()

    def test_stop_fallback_requires_state_change(self):
        self.register()
        event = dict(self.event, last_assistant_message=(
            "<heartbeat><decision>NOTIFY</decision><message>状态说明</message></heartbeat>"
        ))
        with mock.patch.object(HOOK.COMPACT, "submit_turn_from_cli") as submit:
            HOOK.stop(event)
        submit.assert_not_called()

    def test_stop_fallback_does_not_infer_agent_close_without_terminal_state(self):
        self.register_heartbeat()
        self.state_path().write_text('{"status":"awaiting_acceptance"}\n')
        event = dict(self.event, last_assistant_message=(
            "<heartbeat><decision>NOTIFY</decision><message>当前存在阻塞。</message></heartbeat>"
        ))
        with mock.patch.object(HOOK.COMPACT, "submit_turn_from_cli") as submit:
            HOOK.stop(event)
        submit.assert_not_called()

    def test_blocked_acceptance_revision_is_compaction_boundary(self):
        self.register_heartbeat()
        self.state_path().write_text(
            '{"current_handoff":{"tasks":[{"revision":1}]},'
            '"agent_loop":{"status":"blocked","blocker":"evidence"}}\n'
        )
        acceptance = self.temp / "docs" / "acceptance"
        acceptance.mkdir(parents=True, exist_ok=True)
        (acceptance / "task.md").write_text("独立验收 Revision 1：blocked\n")
        event = dict(self.event, last_assistant_message=(
            "<heartbeat><decision>NOTIFY</decision><message>验收阻塞，已重开 Revision 1。</message></heartbeat>"
        ))
        with mock.patch.object(HOOK.COMPACT, "submit_turn_from_cli", return_value={"request_id": "a" * 24}) as submit:
            HOOK.stop(event)
        submit.assert_called_once()
        marker = HOOK.COMPACT.read_json(HOOK.marker_path("thread-1", "turn-1"))
        self.assertEqual("rerouted", marker["completion"])

    def test_stop_fallback_accepts_signal_change_without_loop_state_change(self):
        self.register_heartbeat()
        (self.temp / "docs").mkdir(parents=True, exist_ok=True)
        (self.temp / "docs" / ".pending-task.json").write_text('{"task":"T1"}\n')
        event = dict(self.event, last_assistant_message=(
            "<heartbeat><decision>NOTIFY</decision><message>已完成首个下发。</message></heartbeat>"
        ))
        with mock.patch.object(HOOK.COMPACT, "submit_turn_from_cli", return_value={"request_id": "a" * 24}) as submit:
            HOOK.stop(event)
        submit.assert_called_once()

    def test_agent_dispatch_completion_submits_once(self):
        self.register()
        self.state_path().write_text('{"status":"pending"}\n')
        HOOK.complete("agent-loop", "dispatched", self.event)
        with mock.patch.object(HOOK.COMPACT, "submit_turn_from_cli", return_value={"request_id": "a" * 24}) as submit:
            HOOK.stop(self.event)
        submit.assert_called_once_with("loop-state", "thread-1", "turn-1", str(self.temp))

    def test_failed_acceptance_reroute_is_a_completion_boundary(self):
        self.register()
        self.state_path().write_text('{"status":"pending","revision":2}\n')
        HOOK.complete("agent-loop", "rerouted", self.event)
        with mock.patch.object(HOOK.COMPACT, "submit_turn_from_cli", return_value={"request_id": "a" * 24}) as submit:
            HOOK.stop(self.event)
        submit.assert_called_once()

    def test_dev_handoff_completion_submits_once(self):
        self.register()
        self.state_path().write_text('{"status":"awaiting_acceptance"}\n')
        HOOK.complete("dev-loop", "handed_off", self.event)
        with mock.patch.object(HOOK.COMPACT, "submit_turn_from_cli", return_value={"request_id": "a" * 24}) as submit:
            HOOK.stop(self.event)
        submit.assert_called_once()

    def test_unchanged_state_does_not_submit(self):
        self.register()
        with mock.patch.object(HOOK.COMPACT, "submit_turn_from_cli") as submit:
            HOOK.stop(self.event)
        submit.assert_not_called()
        self.assertFalse(HOOK.marker_path("thread-1", "turn-1").exists())

    def test_unchanged_state_submits_after_explicit_handoff(self):
        self.register()
        HOOK.complete("dev-loop", "handed_off", self.event)
        with mock.patch.object(HOOK.COMPACT, "submit_turn_from_cli", return_value={"request_id": "a" * 24}) as submit:
            HOOK.stop(self.event)
        submit.assert_called_once_with("loop-state", "thread-1", "turn-1", str(self.temp))
        marker = HOOK.COMPACT.read_json(HOOK.marker_path("thread-1", "turn-1"))
        self.assertEqual(marker["loop_state_before"], marker["loop_state_after"])

    def test_created_and_removed_state_submit_when_completed(self):
        self.register()
        self.state_path().write_text('{}\n')
        HOOK.complete("agent-loop", "dispatched", self.event)
        with mock.patch.object(HOOK.COMPACT, "submit_turn_from_cli", return_value={"request_id": "a" * 24}) as submit:
            HOOK.stop(self.event)
        submit.assert_called_once()

        self.event["turn_id"] = "turn-2"
        self.register()
        self.state_path().unlink()
        HOOK.complete("agent-loop", "closed", self.event)
        with mock.patch.object(HOOK.COMPACT, "submit_turn_from_cli", return_value={"request_id": "b" * 24}) as submit:
            HOOK.stop(self.event)
        submit.assert_called_once()

    def test_polling_and_blocked_are_excluded(self):
        for reason in ("polling", "blocked", "manual_stop"):
            self.event["turn_id"] = "turn-" + reason
            self.register()
            HOOK.exclude("agent-loop", reason, self.event)
            with mock.patch.object(HOOK.COMPACT, "submit_turn_from_cli") as submit:
                HOOK.stop(self.event)
            submit.assert_not_called()

    def concurrent_handoff(self):
        source = {"handoff_id": "handoff-148", "generation": 148, "status": "awaiting_acceptance",
                  "claim_token": "claim-148", "tasks": [{"task": "T1", "path": "docs/tasks/T1.md", "revision": 0}]}
        done = dict(source, status="passed")
        self.state_path().write_text(json.dumps({"current_handoff": source}))
        done_path = self.temp / "docs" / ".agent-done.json"
        done_path.write_text(json.dumps(done))
        self.register_heartbeat()
        successor = {"handoff_id": "handoff-149", "generation": 149, "status": "running",
                     "claim_token": "claim-149", "source_handoff_id": "handoff-148", "source_generation": 148,
                     "tasks": [{"task": "T2", "path": "docs/tasks/T2.md", "revision": 0}]}
        self.state_path().write_text(json.dumps({"current_handoff": successor}))
        (self.temp / "docs" / ".pending-task.json").write_text(json.dumps(successor))
        done_path.write_text(json.dumps(dict(done, status="consumed")))
        return {"session_id": "thread-1", "status": "complete", "revision": 2,
                "updated_at": HOOK.COMPACT.now(), "completed_steps": [{"id": "reconciled", "summary": "restored projections"}]}

    def test_concurrent_reconciliation_recovers_misclassified_polling_at_stop(self):
        checkpoint = self.concurrent_handoff()
        HOOK.exclude("agent-loop", "polling", self.event)
        with mock.patch.object(HOOK, "read_checkpoint", return_value=checkpoint), mock.patch.object(
            HOOK.COMPACT, "submit_turn_from_cli", return_value={"request_id": "a" * 24}
        ) as submit:
            HOOK.stop(self.event)
        submit.assert_called_once()
        marker = HOOK.COMPACT.read_json(HOOK.marker_path("thread-1", "turn-1"))
        self.assertEqual("reconciled", marker["completion"])
        self.assertEqual("polling", marker["recovered_exclusion"])
        self.assertNotIn("exclusion", marker)

    def test_concurrent_reconciliation_does_not_require_final_reply_wrapper(self):
        checkpoint = self.concurrent_handoff()
        with mock.patch.object(HOOK, "read_checkpoint", return_value=checkpoint), mock.patch.object(
            HOOK.COMPACT, "submit_turn_from_cli", return_value={"request_id": "a" * 24}
        ) as submit:
            HOOK.stop(dict(self.event, last_assistant_message="并发交接已收敛，未重复派发。"))
        submit.assert_called_once()

    def test_reconciled_explicit_marker_is_supported_and_clears_old_polling(self):
        checkpoint = self.concurrent_handoff()
        HOOK.exclude("agent-loop", "polling", self.event)
        with mock.patch.object(HOOK, "read_checkpoint", return_value=checkpoint):
            HOOK.record_from_tool(dict(self.event, tool_input={"cmd":
                "rtk python3 ~/.codex/hooks/compact_loop_turn.py complete --role agent-loop --outcome reconciled"}))
        with mock.patch.object(HOOK, "read_checkpoint", return_value=checkpoint), mock.patch.object(
            HOOK.COMPACT, "submit_turn_from_cli", return_value={"request_id": "a" * 24}
        ) as submit:
            HOOK.stop(self.event)
        submit.assert_called_once()

    def test_reconciled_explicit_marker_fails_closed_without_matching_handoff(self):
        self.register_heartbeat()
        with self.assertRaisesRegex(ValueError, "verified concurrent handoff"):
            HOOK.complete("agent-loop", "reconciled", self.event)

    def test_concurrent_reconciliation_fails_closed_for_incomplete_evidence(self):
        for invalid in ("active", "old_checkpoint", "no_steps", "claim", "revision", "path", "source", "generation", "unconsumed", "missing_pending", "blocked", "manual_stop"):
            with self.subTest(invalid=invalid):
                self.event["turn_id"] = "turn-" + invalid
                checkpoint = self.concurrent_handoff()
                if invalid == "active": checkpoint["status"] = "active"
                if invalid == "old_checkpoint": checkpoint["updated_at"] = "2000-01-01T00:00:00+00:00"
                if invalid == "no_steps": checkpoint["completed_steps"] = []
                state = json.loads(self.state_path().read_text())
                if invalid == "source": state["current_handoff"]["source_handoff_id"] = "other-handoff"
                if invalid == "generation": state["current_handoff"]["generation"] = 148
                self.state_path().write_text(json.dumps(state))
                pending_path = self.temp / "docs" / ".pending-task.json"
                pending = json.loads(pending_path.read_text())
                if invalid == "claim": pending["claim_token"] = "other-claim"
                if invalid == "revision": pending["tasks"][0]["revision"] = 1
                if invalid == "path": pending["tasks"][0]["path"] = "other.md"
                pending_path.write_text(json.dumps(pending))
                if invalid == "missing_pending": pending_path.unlink()
                if invalid == "unconsumed":
                    done_path = self.temp / "docs" / ".agent-done.json"
                    done = json.loads(done_path.read_text()); done["status"] = "passed"
                    done_path.write_text(json.dumps(done))
                HOOK.exclude("agent-loop", invalid if invalid in {"blocked", "manual_stop"} else "polling", self.event)
                with mock.patch.object(HOOK, "read_checkpoint", return_value=checkpoint), mock.patch.object(HOOK.COMPACT, "submit_turn_from_cli") as submit:
                    HOOK.stop(self.event)
                submit.assert_not_called()

    def test_ordinary_poll_after_dispatch_is_not_reconciliation(self):
        checkpoint = self.concurrent_handoff()
        self.event["turn_id"] = "turn-later-poll"
        self.register_heartbeat()
        HOOK.exclude("agent-loop", "polling", self.event)
        with mock.patch.object(HOOK, "read_checkpoint", return_value=checkpoint), mock.patch.object(HOOK.COMPACT, "submit_turn_from_cli") as submit:
            HOOK.stop(self.event)
        submit.assert_not_called()

    def test_post_tool_hook_records_cli_exclusion_for_current_turn(self):
        self.register()
        event = dict(self.event, tool_input={"command": "rtk python3 ~/.codex/hooks/compact_loop_turn.py exclude --role agent-loop --reason polling"})
        result = HOOK.exclude_from_tool(event)
        self.assertTrue(result["excluded"])
        self.assertEqual("polling", HOOK.COMPACT.read_json(HOOK.marker_path("thread-1", "turn-1"))["exclusion"])

    def test_post_tool_hook_records_cli_completion_for_current_turn(self):
        self.register()
        event = dict(self.event, tool_input={"command": "rtk python3 ~/.codex/hooks/compact_loop_turn.py complete --role agent-loop --outcome rerouted"})
        result = HOOK.record_from_tool(event)
        self.assertTrue(result["completed"])
        marker = HOOK.COMPACT.read_json(HOOK.marker_path("thread-1", "turn-1"))
        self.assertEqual("rerouted", marker["completion"])

    def test_post_tool_hook_records_shell_quoted_commands(self):
        self.register()
        event = dict(self.event, tool_input={"cmd": "rtk bash -lc 'rtk python3 ~/.codex/hooks/compact_loop_turn.py complete --role agent-loop --outcome rerouted'"})
        self.assertTrue(HOOK.record_from_tool(event)["completed"])
        self.assertEqual("rerouted", HOOK.COMPACT.read_json(HOOK.marker_path("thread-1", "turn-1"))["completion"])

        self.event["turn_id"] = "turn-2"
        self.register()
        event = dict(self.event, tool_input={"cmd": 'rtk bash -lc "rtk python3 ~/.codex/hooks/compact_loop_turn.py exclude --role agent-loop --reason polling"'})
        self.assertTrue(HOOK.record_from_tool(event)["excluded"])
        self.assertEqual("polling", HOOK.COMPACT.read_json(HOOK.marker_path("thread-1", "turn-2"))["exclusion"])

    def test_unrelated_tool_is_ignored(self):
        self.register()
        result = HOOK.exclude_from_tool(dict(self.event, tool_input={"command": "rtk test -f docs/.agent-done.json"}))
        self.assertTrue(result["continue"])
        self.assertNotIn("exclusion", HOOK.COMPACT.read_json(HOOK.marker_path("thread-1", "turn-1")))

    def test_string_tool_input_is_supported(self):
        self.register()
        event = dict(self.event, tool_input="rtk python3 ~/.codex/hooks/compact_loop_turn.py exclude --role agent-loop --reason blocked")
        self.assertTrue(HOOK.exclude_from_tool(event)["excluded"])

    def test_manual_stop_has_no_stop_event_and_no_submission(self):
        self.register()
        self.assertFalse((self.temp / "requests").exists())

    def test_turn_id_cannot_escape_marker_directory(self):
        with self.assertRaisesRegex(ValueError, "invalid thread or turn id"):
            HOOK.marker_path("thread-1", "../outside")


if __name__ == "__main__":
    unittest.main()
