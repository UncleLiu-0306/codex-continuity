#!/usr/bin/env python3
import fcntl
import importlib.util
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock


SPEC = importlib.util.spec_from_file_location("compact_after_loop", Path(__file__).with_name("compact_after_loop.py"))
COMPACT = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(COMPACT)


class FakeRpc:
    def __init__(self, status="idle", loaded=None, compaction=True, fail_method=None, turns=None, path=None, on_resume=None, fail_error="simulated rpc failure"):
        self.status = status
        self.loaded = loaded or []
        self.compaction = compaction
        self.fail_method = fail_method
        self.turns = turns or []
        self.path = path
        self.on_resume = on_resume
        self.fail_error = fail_error
        self.calls = []

    def request(self, method, params, timeout=10):
        self.calls.append((method, params))
        if method == self.fail_method:
            raise RuntimeError(self.fail_error)
        if method == "thread/loaded/list":
            return {"data": self.loaded}
        if method == "thread/read":
            return {"thread": {"status": {"type": self.status}, "turns": self.turns, "path": self.path}}
        if method == "thread/resume":
            if "thread-1" not in self.loaded:
                self.loaded.append("thread-1")
            if self.status == "notLoaded":
                self.status = "idle"
            if self.on_resume:
                self.on_resume()
        return {}

    def wait_for_compaction(self, thread_id):
        return {"turn_id": "compact-turn", "item_id": "compact-item"} if self.compaction else None


def hold_lock(path, ready):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        ready.set()
        time.sleep(1)


class CompactAfterLoopTest(unittest.TestCase):
    def setUp(self):
        self.temp = Path(tempfile.mkdtemp(prefix="compact-after-loop-test-")).resolve()
        self.addCleanup(shutil.rmtree, self.temp)
        COMPACT.ROOT = self.temp / "state"
        COMPACT.SESSIONS_ROOT = self.temp / "sessions"
        COMPACT.SESSIONS_ROOT.mkdir()

    def submit(self, role="agent-loop", generation="generation-1"):
        return COMPACT.submit("thread-1", role, "TASK-1", generation, self.temp)[0]

    def shared(self, thread_id, rpc):
        return {"shared": True, "desktop_transport": "websocket", "thread_loaded": True}

    def rollout(self, events):
        path = COMPACT.SESSIONS_ROOT / "rollout.jsonl"
        path.write_text("\n".join(json.dumps({"type": "event_msg", "payload": event}) for event in events) + "\n")
        return path

    def test_submit_is_direct_idempotent_and_relaunches_waiting(self):
        with mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "thread-1"}), mock.patch.object(COMPACT, "launch_worker") as launch:
            first = COMPACT.submit_from_cli("agent-loop", "TASK-1", "generation-1")
            second = COMPACT.submit_from_cli("agent-loop", "TASK-1", "generation-1")
        self.assertTrue(first["created"])
        self.assertFalse(second["created"])
        self.assertEqual(first["request_id"], second["request_id"])
        self.assertEqual(2, launch.call_count)
        self.assertFalse((COMPACT.ROOT / "arms").exists())

    def test_passed_failed_and_partial_handoffs_submit(self):
        for index, status in enumerate(("passed", "failed", "partial")):
            request, created = COMPACT.submit("thread-1", "dev-loop", "TASK-" + status, "done-at-" + str(index), self.temp)
            self.assertTrue(created)
            self.assertEqual("pending", request["status"])

    def test_turn_submission_is_idempotent_without_task_metadata(self):
        first, created = COMPACT.submit_turn("thread-1", "turn-1", "agent-loop", self.temp)
        duplicate, duplicated = COMPACT.submit_turn("thread-1", "turn-1", "agent-loop", self.temp)
        other_role, other_created = COMPACT.submit_turn("thread-1", "turn-1", "dev-loop", self.temp)
        self.assertTrue(created)
        self.assertFalse(duplicated)
        self.assertTrue(other_created)
        self.assertEqual(first["request_id"], duplicate["request_id"])
        self.assertNotEqual(first["request_id"], other_role["request_id"])
        self.assertEqual("loop_turn", first["trigger"])
        self.assertEqual("turn-1", first["turn_id"])
        self.assertNotIn("task_id", first)
        self.assertNotIn("generation", first)

    def test_new_handoff_reuses_same_role_live_waiting_request(self):
        first, created = COMPACT.submit_turn("thread-1", "turn-1", "agent-loop", self.temp)
        path = COMPACT.ROOT / "requests" / (first["request_id"] + ".json")
        first.update(status="waiting", waiting_reason="turn_active")
        COMPACT.atomic_json(path, first)
        with mock.patch.object(COMPACT, "worker_is_running", return_value=True):
            reused, second_created = COMPACT.submit_turn("thread-1", "turn-2", "agent-loop", self.temp)
        self.assertTrue(created)
        self.assertFalse(second_created)
        self.assertEqual(first["request_id"], reused["request_id"])
        self.assertEqual(1, len(list((COMPACT.ROOT / "requests").glob("*.json"))))

    def test_loop_state_turn_submission_is_supported(self):
        request, created = COMPACT.submit_turn("thread-1", "turn-state", "loop-state", self.temp)
        self.assertTrue(created)
        self.assertEqual("loop_state", request["trigger"])

    def test_failed_retry_generation_is_a_new_request(self):
        first = self.submit("dev-loop", "failed-at-1")
        duplicate = self.submit("dev-loop", "failed-at-1")
        retried = self.submit("dev-loop", "failed-at-2")
        agent = self.submit("agent-loop", "failed-at-1")
        self.assertEqual(first["request_id"], duplicate["request_id"])
        self.assertEqual(3, len(list((COMPACT.ROOT / "requests").glob("*.json"))))
        self.assertNotEqual(first["request_id"], retried["request_id"])
        self.assertNotEqual(first["request_id"], agent["request_id"])

    def test_topology_failure_waits_without_compacting(self):
        request = self.submit()
        rpc = FakeRpc(loaded=[])
        result = COMPACT.run_once(request["request_id"], rpc, lambda tid, client: COMPACT.topology_for(tid, client, "[AppServerConnection] Transport start success transport=stdio"))
        self.assertEqual("topology_unavailable", result["waiting_reason"])
        self.assertNotIn("thread/compact/start", [method for method, _ in rpc.calls])
        self.assertFalse((COMPACT.ROOT / "receipts" / (request["request_id"] + ".json")).exists())

    def test_unloaded_completed_thread_resumes_then_compacts(self):
        request = self.submit(generation="resume-unloaded")
        path = self.rollout([
            {"type": "task_started", "turn_id": "turn-1"},
            {"type": "task_complete", "turn_id": "turn-1"},
        ])
        rpc = FakeRpc(status="notLoaded", path=str(path))
        result = COMPACT.run_once(
            request["request_id"], rpc, lambda tid, client: COMPACT.topology_for(tid, client, "")
        )
        methods = [method for method, _ in rpc.calls]
        self.assertEqual("completed", result["status"])
        self.assertEqual(1, methods.count("thread/resume"))
        self.assertIn("thread/compact/start", methods)
        self.assertEqual("complete", result["rollout_lifecycle_after_resume"]["state"])

    def test_unloaded_active_thread_is_not_resumed(self):
        request = self.submit(generation="active-unloaded")
        path = self.rollout([{"type": "task_started", "turn_id": "turn-1"}])
        rpc = FakeRpc(status="notLoaded", path=str(path))
        result = COMPACT.run_once(
            request["request_id"], rpc, lambda tid, client: COMPACT.topology_for(tid, client, "")
        )
        methods = [method for method, _ in rpc.calls]
        self.assertEqual("turn_active", result["waiting_reason"])
        self.assertNotIn("thread/resume", methods)
        self.assertNotIn("thread/compact/start", methods)

    def test_active_writer_uses_desktop_follower_once(self):
        request = self.submit(generation="active-writer")
        path = self.rollout([
            {"type": "task_started", "turn_id": "turn-1"},
            {"type": "task_complete", "turn_id": "turn-1"},
        ])
        rpc = FakeRpc(
            status="notLoaded",
            path=str(path),
            fail_method="thread/resume",
            fail_error="{\"code\":-32600,\"message\":\"thread thread-1 already has an active writer\"}",
            turns=[{
                "id": "desktop-compact-turn",
                "startedAt": int(time.time()),
                "items": [{"type": "contextCompaction", "id": "desktop-compact-item"}],
            }],
        )
        follower = mock.Mock(return_value={"ok": True})
        result = COMPACT.run_once(request["request_id"], rpc, lambda tid, client: {"shared": False}, follower)
        methods = [method for method, _ in rpc.calls]
        self.assertEqual("completed", result["status"])
        self.assertEqual(1, methods.count("thread/resume"))
        self.assertNotIn("thread/compact/start", methods)
        follower.assert_called_once_with("thread-1")
        self.assertEqual("desktop-follower", result["compaction_route"])
        self.assertTrue((COMPACT.ROOT / "receipts" / (request["request_id"] + ".json")).is_file())

    def test_non_writer_rpc_error_does_not_use_desktop_follower(self):
        request = self.submit(generation="ordinary-rpc-error")
        path = self.rollout([
            {"type": "task_started", "turn_id": "turn-1"},
            {"type": "task_complete", "turn_id": "turn-1"},
        ])
        rpc = FakeRpc(status="notLoaded", path=str(path), fail_method="thread/resume")
        follower = mock.Mock()
        result = COMPACT.run_once(request["request_id"], rpc, lambda tid, client: {"shared": False}, follower)
        self.assertEqual("rpc_error", result["waiting_reason"])
        follower.assert_not_called()

    def test_loaded_active_writer_also_uses_desktop_follower(self):
        request = self.submit(generation="loaded-active-writer")
        rpc = FakeRpc(
            fail_method="thread/resume",
            fail_error="thread thread-1 already has an active writer",
            turns=[{
                "id": "desktop-compact-turn",
                "startedAt": int(time.time()),
                "items": [{"type": "contextCompaction", "id": "desktop-compact-item"}],
            }],
        )
        follower = mock.Mock(return_value={"ok": True})
        result = COMPACT.run_once(request["request_id"], rpc, self.shared, follower)
        self.assertEqual("completed", result["status"])
        follower.assert_called_once_with("thread-1")
        self.assertNotIn("thread/compact/start", [method for method, _ in rpc.calls])

    def test_desktop_owner_unavailable_remains_recoverable(self):
        request = self.submit(generation="owner-unavailable")
        path = self.rollout([
            {"type": "task_started", "turn_id": "turn-1"},
            {"type": "task_complete", "turn_id": "turn-1"},
        ])
        rpc = FakeRpc(
            status="notLoaded",
            path=str(path),
            fail_method="thread/resume",
            fail_error="thread thread-1 already has an active writer",
        )
        result = COMPACT.run_once(request["request_id"], rpc, lambda tid, client: {"shared": False}, mock.Mock(side_effect=RuntimeError("no-client-found")))
        self.assertEqual("owner_unavailable", result["waiting_reason"])
        self.assertNotIn("compact_requested_at", result)
        self.assertFalse((COMPACT.ROOT / "receipts" / (request["request_id"] + ".json")).exists())

    def test_new_turn_after_resume_prevents_compaction(self):
        request = self.submit(generation="resume-race")
        path = self.rollout([
            {"type": "task_started", "turn_id": "turn-1"},
            {"type": "task_complete", "turn_id": "turn-1"},
        ])

        def start_turn():
            with path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps({"type": "event_msg", "payload": {"type": "task_started", "turn_id": "turn-2"}}) + "\n")

        rpc = FakeRpc(status="notLoaded", path=str(path), on_resume=start_turn)
        result = COMPACT.run_once(
            request["request_id"], rpc, lambda tid, client: COMPACT.topology_for(tid, client, "")
        )
        self.assertEqual("turn_active", result["waiting_reason"])
        self.assertNotIn("thread/compact/start", [method for method, _ in rpc.calls])

    def test_transport_log_is_diagnostic_when_thread_is_loaded(self):
        rpc = FakeRpc(loaded=["thread-1"])
        log = "\n".join(("[AppServerConnection] Transport start success transport=websocket", "transport_closed transportKind=websocket"))
        topology = COMPACT.topology_for("thread-1", rpc, log)
        self.assertTrue(topology["shared"])
        self.assertIsNone(topology["desktop_transport"])

    def test_missing_transport_log_still_compacts_loaded_thread(self):
        request = self.submit(generation="missing-transport-log")
        rpc = FakeRpc(loaded=["thread-1"])
        result = COMPACT.run_once(
            request["request_id"],
            rpc,
            lambda tid, client: COMPACT.topology_for(tid, client, ""),
        )
        methods = [method for method, _ in rpc.calls]
        self.assertEqual("completed", result["status"])
        self.assertIn("thread/resume", methods)
        self.assertIn("thread/compact/start", methods)

    def test_waiting_request_completes_after_recovery(self):
        request = self.submit()
        down = FakeRpc(loaded=["thread-1"])
        COMPACT.run_once(request["request_id"], down, lambda tid, client: {"shared": False})
        up = FakeRpc(loaded=["thread-1"])
        result = COMPACT.run_once(request["request_id"], up, self.shared)
        self.assertEqual("completed", result["status"])
        self.assertEqual(2, result["attempts"])
        self.assertTrue((COMPACT.ROOT / "receipts" / (request["request_id"] + ".json")).is_file())

    def test_older_waiting_request_is_coalesced_by_newer_compaction(self):
        older = self.submit(generation="older")
        newer = self.submit(generation="newer")
        newer["compact_requested_at"] = "9999-01-01T00:00:00+00:00"
        newer.update(status="completed", compaction={"turn_id": "compact-turn", "item_id": "compact-item"})
        COMPACT.atomic_json(COMPACT.ROOT / "receipts" / (newer["request_id"] + ".json"), newer)

        rpc = FakeRpc()
        result = COMPACT.run_once(older["request_id"], rpc, self.shared)

        self.assertEqual("completed", result["status"])
        self.assertEqual(newer["request_id"], result["coalesced_by"])
        self.assertEqual([], rpc.calls)
        self.assertTrue((COMPACT.ROOT / "receipts" / (older["request_id"] + ".json")).is_file())

    def test_active_thread_waits(self):
        request = self.submit()
        rpc = FakeRpc(status="active")
        result = COMPACT.run_once(request["request_id"], rpc, self.shared)
        self.assertEqual("turn_active", result["waiting_reason"])
        self.assertNotIn("thread/compact/start", [method for method, _ in rpc.calls])

    def test_unconfirmed_or_rpc_failure_never_writes_receipt(self):
        for fail_method, compaction, reason in ((None, False, "completion_unconfirmed"), ("thread/resume", True, "rpc_error")):
            request = self.submit(generation=str(fail_method))
            result = COMPACT.run_once(request["request_id"], FakeRpc(compaction=compaction, fail_method=fail_method), self.shared)
            self.assertEqual(reason, result["waiting_reason"])
            self.assertFalse((COMPACT.ROOT / "receipts" / (request["request_id"] + ".json")).exists())

    def test_completed_compaction_is_reconciled_when_notification_is_missed(self):
        request = self.submit(generation="reconcile")
        rpc = FakeRpc(
            compaction=False,
            turns=[{
                "id": "compact-turn",
                "startedAt": int(time.time()) + 1,
                "items": [{"type": "contextCompaction", "id": "compact-item"}],
            }],
        )
        rpc.wait_for_compaction = mock.Mock(side_effect=TimeoutError("missed notification"))
        result = COMPACT.run_once(request["request_id"], rpc, self.shared)
        self.assertEqual("completed", result["status"])
        self.assertEqual("compact-item", result["compaction"]["item_id"])

    def test_thread_lock_prevents_parallel_compaction(self):
        request = self.submit()
        ready = threading.Event()
        process = threading.Thread(target=hold_lock, args=(COMPACT.ROOT / "locks" / "thread-1.lock", ready))
        process.start()
        self.assertTrue(ready.wait(2))
        try:
            rpc = FakeRpc()
            result = COMPACT.run_once(request["request_id"], rpc, self.shared)
            self.assertEqual("thread_locked", result["waiting_reason"])
            self.assertNotIn("thread/compact/start", [method for method, _ in rpc.calls])
        finally:
            process.join(3)

    def test_default_worker_waits_past_old_lifetime_and_completes_original_request(self):
        request = self.submit()
        rpc = mock.Mock()
        waiting = {"status": "waiting", "waiting_reason": "thread_locked"}
        completed = {"status": "completed", "request_id": request["request_id"]}
        with mock.patch.object(COMPACT, "run_once", side_effect=[waiting] * 10 + [completed]) as run_once, \
                mock.patch.object(COMPACT.time, "sleep") as sleep:
            result = COMPACT.run_worker(request["request_id"], rpc_factory=lambda: rpc)
        self.assertIsNone(COMPACT.WORKER_MAX_SECONDS)
        self.assertEqual("completed", result["status"])
        self.assertEqual(11, run_once.call_count)
        self.assertGreater(sum(call.args[0] for call in sleep.call_args_list), 300)

    def test_worker_lock_prevents_duplicate_worker(self):
        request = self.submit()
        ready = threading.Event()
        process = threading.Thread(target=hold_lock, args=(COMPACT.ROOT / "workers" / (request["request_id"] + ".lock"), ready))
        process.start()
        self.assertTrue(ready.wait(2))
        try:
            with mock.patch.object(COMPACT, "Rpc") as rpc:
                result = COMPACT.run_worker(request["request_id"], max_seconds=0)
            self.assertEqual(request["request_id"], result["request_id"])
            rpc.assert_not_called()
        finally:
            process.join(3)

    def test_active_compaction_uses_fresh_pending_or_live_worker(self):
        request = self.submit()
        now = datetime.now(timezone.utc)
        self.assertTrue(COMPACT.active_compaction("thread-1", now))
        self.assertFalse(COMPACT.active_compaction("thread-2", now))

        path = COMPACT.ROOT / "requests" / (request["request_id"] + ".json")
        request["requested_at"] = (now - timedelta(seconds=11)).isoformat()
        COMPACT.atomic_json(path, request)
        self.assertFalse(COMPACT.active_compaction("thread-1", now))

        request.update(status="compacting", compact_requested_at=(now - timedelta(seconds=299)).isoformat())
        COMPACT.atomic_json(path, request)
        self.assertTrue(COMPACT.active_compaction("thread-1", now))
        request["compact_requested_at"] = (now - timedelta(seconds=301)).isoformat()
        COMPACT.atomic_json(path, request)
        self.assertFalse(COMPACT.active_compaction("thread-1", now))

        ready = threading.Event()
        process = threading.Thread(target=hold_lock, args=(COMPACT.ROOT / "workers" / (request["request_id"] + ".lock"), ready))
        process.start()
        self.assertTrue(ready.wait(2))
        try:
            request.update(status="waiting", waiting_reason="turn_active")
            request.pop("compact_requested_at", None)
            COMPACT.atomic_json(path, request)
            self.assertTrue(COMPACT.active_compaction("thread-1", now))
            request.update(status="compacting", compact_requested_at=(now - timedelta(seconds=301)).isoformat())
            COMPACT.atomic_json(path, request)
            self.assertTrue(COMPACT.active_compaction("thread-1", now))
            request["status"] = "completed"
            COMPACT.atomic_json(path, request)
            self.assertFalse(COMPACT.active_compaction("thread-1", now))
        finally:
            process.join(3)

    def test_missing_thread_id_is_non_blocking(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertFalse(COMPACT.submit_from_cli("dev-loop", "TASK-1", "done-at")["submitted"])

    def test_unconfirmed_request_relaunches_only_when_worker_is_gone(self):
        request = self.submit()
        path = COMPACT.ROOT / "requests" / (request["request_id"] + ".json")
        request.update(status="waiting", waiting_reason="completion_unconfirmed")
        COMPACT.atomic_json(path, request)
        with mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "thread-1"}), \
                mock.patch.object(COMPACT, "worker_is_running", return_value=False), \
                mock.patch.object(COMPACT, "launch_worker") as launch:
            result = COMPACT.submit_from_cli("agent-loop", "TASK-1", "generation-1")
        self.assertEqual("completion_unconfirmed", COMPACT.read_json(path)["waiting_reason"])
        self.assertEqual(request["request_id"], result["request_id"])
        launch.assert_called_once_with(request["request_id"])

        launch.reset_mock()
        with mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "thread-1"}), \
                mock.patch.object(COMPACT, "worker_is_running", return_value=True), \
                mock.patch.object(COMPACT, "launch_worker") as launch:
            COMPACT.submit_from_cli("agent-loop", "TASK-1", "generation-1")
        launch.assert_not_called()

    def test_real_desktop_log_path_shape_is_supported(self):
        log_root = self.temp / "logs"
        log_dir = log_root / "2026" / "07" / "30"
        log_dir.mkdir(parents=True)
        main = log_dir / "codex-desktop-current-123-t0-i1-000000-0.log"
        shard = log_dir / "codex-desktop-current-123-t1-i1-000001-0.log"
        older = log_dir / "codex-desktop-old-456-t0-i1-000000-0.log"
        main.write_text(
            "2026-07-30T01:00:00Z info [AppServerConnection] Transport start success transport=websocket\n",
            encoding="utf-8",
        )
        shard.write_text("unrelated newer shard output\n", encoding="utf-8")
        older.write_text(
            "2026-07-30T00:00:00Z info [AppServerConnection] Transport start success transport=stdio\n",
            encoding="utf-8",
        )
        os.utime(main, (1, 1))
        os.utime(older, (2, 2))
        os.utime(shard, (3, 3))
        old_root = COMPACT.DESKTOP_LOG_ROOT
        COMPACT.DESKTOP_LOG_ROOT = log_root
        self.addCleanup(setattr, COMPACT, "DESKTOP_LOG_ROOT", old_root)
        text = COMPACT.desktop_log_text()
        self.assertIn("transport=websocket", text)
        self.assertNotIn("transport=stdio", text)
        rpc = FakeRpc(loaded=["thread-1"])
        self.assertTrue(COMPACT.topology_for("thread-1", rpc, text)["shared"])

    def test_submit_can_launch_worker_from_python_without_websocket(self):
        with mock.patch.object(COMPACT.sys, "executable", "/missing-websocket-python"), \
                mock.patch.object(COMPACT.shutil, "which", return_value="/working-python"), \
                mock.patch.object(COMPACT.subprocess, "run") as check, \
                mock.patch.object(COMPACT.subprocess, "Popen") as popen:
            check.side_effect = [mock.Mock(returncode=1), mock.Mock(returncode=0)]
            COMPACT.launch_worker("a" * 24)
        self.assertEqual("/working-python", popen.call_args.args[0][0])

    def test_request_id_cannot_escape_state_directory(self):
        with self.assertRaisesRegex(ValueError, "invalid request id"):
            COMPACT.run_once("../outside", FakeRpc(), self.shared)

        with self.assertRaisesRegex(ValueError, "invalid turn id"):
            COMPACT.submit_turn("thread-1", "../outside", "agent-loop", self.temp)


if __name__ == "__main__":
    unittest.main()
