import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

SPEC = importlib.util.spec_from_file_location("plan", Path(__file__).parents[1] / "plugins/codex-continuity/scripts/plan.py")
P = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(P)


class PlanTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        P.ROOT = self.root / "private"
        self.plan = self.root / "plan.md"
        self.plan.write_text("## R01: single lookup\n## R02: batch lookup\n## R03: CLI entry\n")
        self.source = self.root / "source.py"
        self.source.write_text("version1")
        self.evidence = self.root / "actual-output.txt"
        self.evidence.write_text("observed output")
        self.state = P.init("task", self.plan, "owner")
        for req in self.state["requirements"]:
            P.scope(self.state, req, [self.source], "test-runtime1", ["test", "acceptance"])

    def record(self, req, kind, status="passed"):
        P.record(self.state, req, kind, status, "reviewed actual output", [self.evidence])

    def implementation(self):
        for req in self.state["requirements"]:
            self.record(req, "implementation")

    def complete(self):
        self.implementation()
        for req in self.state["requirements"]:
            for kind in ["test", "acceptance", "result"]:
                self.record(req, kind)

    def test_missing_implementation_blocks_validation(self):
        self.record("R01", "implementation")
        self.record("R02", "implementation")
        self.assertTrue(any("R03" in x for x in P.check(self.state, "implementation")["gaps"]))
        with self.assertRaisesRegex(ValueError, "implementation gaps"):
            self.record("R01", "test")
        self.record("R03", "implementation")
        self.assertFalse(P.check(self.state, "implementation")["gaps"])

    def test_missing_acceptance_blocks_result_even_tests_pass(self):
        self.implementation()
        self.record("R01", "test")
        with self.assertRaisesRegex(ValueError, "acceptance"):
            self.record("R01", "result")
        self.record("R01", "acceptance", "gap")
        self.assertTrue(P.check(self.state, "complete")["gaps"])
        self.record("R01", "acceptance")
        self.record("R01", "result")

    def test_final_and_candidate_drift(self):
        self.complete()
        self.assertFalse(P.check(self.state, "complete")["gaps"])
        self.source.write_text("version2")
        self.assertTrue(P.check(self.state, "complete")["gaps"])

    def test_evidence_changes_invalidate(self):
        self.complete()
        self.evidence.write_text("later failure")
        self.assertTrue(P.check(self.state, "complete")["gaps"])

    def test_failure_supersedes_previous_pass(self):
        self.complete()
        self.record("R01", "acceptance", "gap")
        self.assertTrue(P.check(self.state, "complete")["gaps"])

    def test_new_validation_requires_new_result_reconciliation(self):
        self.complete()
        self.record("R01", "acceptance", "gap")
        self.record("R01", "acceptance")
        self.assertEqual(P.check(self.state, "complete")["gaps"], ["R01: result missing, failed or stale"])
        self.record("R01", "result")
        self.assertFalse(P.check(self.state, "complete")["gaps"])

    def test_scope_update_does_not_invalidate_unrelated_requirement(self):
        self.complete()
        P.scope(self.state, "R01", [self.source], "runtime2", ["test", "acceptance"])
        gaps = P.check(self.state, "complete")["gaps"]
        self.assertTrue(gaps)
        self.assertTrue(all(x.startswith("R01:") for x in gaps))

    def test_plan_shrink_and_history(self):
        self.complete()
        self.plan.write_text("## R01: single lookup\n## R02: batch lookup\n")
        with self.assertRaisesRegex(ValueError, "plan changed"):
            P.check(self.state, "complete")
        with self.assertRaisesRegex(ValueError, "authorization"):
            P.revise(self.state, "remove failed CLI")
        auth = self.root / "user-change.txt"
        auth.write_text("User explicitly removes CLI scope")
        P.revise(self.state, "user scope change", auth)
        self.assertIn("R03", (P.ROOT / "task/revisions/1.md").read_text())
        self.assertEqual(self.state["revision"], 2)
        self.assertTrue(self.state["revisions"][0]["authorization"])

    def test_unchanged_requirement_receipt_preserved_new_requirement_missing(self):
        self.complete()
        self.plan.write_text(self.plan.read_text() + "## R04: new behavior\n")
        P.revise(self.state, "new request")
        self.assertEqual(P.check(self.state, "complete")["gaps"], ["R04: scope missing"])

    def test_child_binding_and_recovery(self):
        P.bind(self.state, "child", "child", ["R01"])
        out = P.hook({"session_id": "child", "hook_event_name": "SessionStart"})
        message = out["hookSpecificOutput"]["additionalContext"]
        self.assertIn(str(self.plan), message)
        self.assertIn("R01", message)
        self.assertEqual(json.loads((P.ROOT / "bindings/owner.json").read_text())["role"], "owner")
        self.assertEqual(P.load("task")["stage"], "development")
        with self.assertRaises(ValueError):
            P.bind(self.state, "other", "owner", [])

    def test_disabled_hook_and_standalone_commands(self):
        P.atomic(P.ROOT / "config.json", {"enabled": False})
        self.assertEqual(P.hook({"session_id": "owner"}), {})
        self.complete()
        self.assertFalse(P.check(self.state, "complete")["gaps"])

    def test_identity_and_missing_evidence(self):
        for value in ["../escape", "..", "/abs", "bad name"]:
            with self.assertRaises(ValueError):
                P.identity(value)
        with self.assertRaises(ValueError):
            P.record(self.state, "R01", "implementation", "passed", "reason", [self.root / "missing"])
        with self.assertRaises(ValueError):
            P.init("task", self.plan, "owner")

    def test_cli_init_creates_one_task(self):
        with tempfile.TemporaryDirectory() as root:
            env = dict(os.environ, CODEX_PLAN_ROOT=root)
            result = subprocess.run(
                ["python3", str(Path(P.__file__)), "init", "--task", "cli-task",
                 "--plan", str(self.plan), "--session", "cli-owner"],
                env=env, text=True, capture_output=True
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(len(result.stdout.splitlines()), 1)
            self.assertTrue((Path(root) / "cli-task/state.json").is_file())


if __name__ == "__main__":
    unittest.main()
