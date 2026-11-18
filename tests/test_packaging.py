import importlib.util
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import tempfile
import unittest

REPO = Path(__file__).parents[1]
PACKAGE = REPO / "plugins/codex-continuity"
SPEC = importlib.util.spec_from_file_location("migrate", REPO / "tools/migrate.py")
M = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(M)


class PackagingTest(unittest.TestCase):
    def test_original_bytes(self):
        for name, expected in json.loads((PACKAGE / "baseline-sha256.json").read_text()).items():
            self.assertEqual(M.sha(PACKAGE / "hooks" / name), expected, name)

    def test_migration_preserves_other_hooks_and_restores(self):
        with tempfile.TemporaryDirectory(prefix="continuity space ") as tmp:
            root = Path(tmp)
            home = root / "home"
            (home / "hooks").mkdir(parents=True)
            for name in M.NAMES:
                shutil.copy2(PACKAGE / "hooks" / name, home / "hooks" / name)
            other = {"type": "command", "command": "python3 /other/lifecycle.py stop"}
            original = {"description": "keep", "hooks": {"Stop": [{"hooks": [
                {"command": 'python3 ' + shlex.quote(str(home / "hooks/compaction_recovery.py")) + ' stop'}, other]}]}}
            M.write(home / "hooks.json", original)
            data = home / "recovery/inflight.json"
            data.parent.mkdir(); data.write_text('{"status":"unknown"}')
            installed = (root / "cache with space").resolve()
            shutil.copytree(PACKAGE, installed)
            backup = root / "backup"
            receipt = M.apply(home, installed, backup, M.package_hash(installed))
            self.assertEqual(json.loads((home / "hooks.json").read_text())["hooks"]["Stop"][0]["hooks"], [other])
            self.assertEqual((home / "hooks/compact_loop_turn.py").resolve(), installed / "hooks/compact_loop_turn.py")
            env = dict(os.environ, CODEX_COMPACT_AFTER_LOOP_ROOT=str(root / "markers"), CODEX_RECOVERY_ROOT=str(root / "recovery"), CODEX_RECOVERY_SPOOL_ROOT=str(root / "spool"), CODEX_RECOVERY_SESSIONS_ROOT=str(root / "sessions"))
            result = subprocess.run(["python3", str(installed / "hooks/entry.py"), "compaction_recovery.py", "prompt"],
                input=json.dumps({"session_id": "test", "cwd": str(root), "prompt": "hello", "hook_event_name": "UserPromptSubmit"}), env=env, text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(str(installed), result.stdout)
            migrated_hooks = (home / "hooks.json").read_bytes()
            M.write(home / "hooks.json", {"hooks": {}, "external_change": True})
            with self.assertRaisesRegex(ValueError, "registration changed"):
                M.rollback(home, backup)
            self.assertTrue(json.loads((home / "hooks.json").read_text())["external_change"])
            (home / "hooks.json").write_bytes(migrated_hooks)
            M.rollback(home, backup)
            self.assertEqual(json.loads((home / "hooks.json").read_text()), original)
            self.assertEqual(data.read_text(), '{"status":"unknown"}')
            self.assertEqual(M.sha(home / "hooks/compact_after_loop.py"), M.sha(PACKAGE / "hooks/compact_after_loop.py"))
            for name in ("recovery_read.py", "recovery_ack.py"):
                self.assertFalse((home / "hooks" / name).is_symlink())
                self.assertEqual(M.sha(home / "hooks" / name), M.sha(PACKAGE / "hooks" / name))

    def test_registered_commands_and_disable(self):
        hooks = json.loads((PACKAGE / "hooks/hooks.json").read_text())["hooks"]
        for groups in hooks.values():
            for group in groups:
                for item in group["hooks"]:
                    command = item["command"].replace("${PLUGIN_ROOT}", str(PACKAGE))
                    result = subprocess.run(shlex.split(command), input="{}", env=dict(os.environ, CODEX_CONTINUITY_LEGACY_ENABLED="0"), capture_output=True, text=True)
                    self.assertEqual((result.returncode, result.stdout), (0, ""))


if __name__ == "__main__":
    unittest.main()
