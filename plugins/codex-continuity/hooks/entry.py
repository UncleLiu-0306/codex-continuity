#!/usr/bin/env python3
"""仅负责模块开关；原脚本保持自身路径、参数和进程语义。"""
import os
from pathlib import Path
import runpy
import sys

if os.environ.get("CODEX_CONTINUITY_LEGACY_ENABLED", "1") != "0":
    script = sys.argv.pop(1)
    if script not in {"compaction_recovery.py", "compact_loop_turn.py"}:
        raise ValueError("unsupported entry")
    sys.argv[0] = str(Path(__file__).with_name(script))
    runpy.run_path(sys.argv[0], run_name="__main__")
