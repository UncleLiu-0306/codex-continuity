#!/usr/bin/env python3
"""接回已安装候选或回退旧注册；不安装、不信任 Hook、不删除运行数据。"""
import argparse
import copy
import hashlib
import json
from pathlib import Path
import shlex
import shutil
import sys

NAMES = ("compaction_recovery.py", "compact_after_loop.py", "compact_loop_turn.py", "heartbeat_transport.py", "codex-heartbeat")
NAMES += ("recovery_read.py", "recovery_ack.py")


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def package_hash(root):
    items = {str(p.relative_to(root)): sha(p) for p in sorted(root.rglob("*"))
             if p.is_file() and "__pycache__" not in p.parts and p.suffix != ".pyc"}
    return hashlib.sha256(json.dumps(items, sort_keys=True).encode()).hexdigest()


def owned(command, home):
    try:
        parts = shlex.split(command)
    except ValueError:
        return False
    return len(parts) >= 2 and parts[0] in {"python3", "/usr/bin/python3"} and parts[1] in {
        str(home / "hooks" / name) for name in NAMES[:3]}


def filtered(value, home):
    result = copy.deepcopy(value)
    for event, groups in list(result.get("hooks", {}).items()):
        for group in groups:
            group["hooks"] = [x for x in group["hooks"] if not owned(x.get("command", ""), home)]
        result["hooks"][event] = [g for g in groups if g["hooks"]]
        if not result["hooks"][event]:
            del result["hooks"][event]
    return result


def write(path, value):
    temporary = path.with_suffix(path.suffix + ".continuity-tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
    temporary.chmod(0o600)
    temporary.replace(path)


def apply(home, installed, backup, expected):
    installed = installed.resolve()
    if package_hash(installed) != expected:
        raise ValueError("installed candidate hash mismatch")
    if json.loads((installed / ".codex-plugin/plugin.json").read_text())["name"] != "codex-continuity":
        raise ValueError("wrong plugin")
    if backup.exists():
        raise ValueError("backup exists; inspect previous transaction")
    for name in NAMES:
        if not (installed / "hooks" / name).is_file():
            raise ValueError("candidate missing " + name)
    original = json.loads((home / "hooks.json").read_text())
    clean = filtered(original, home)
    backup.mkdir(parents=True, mode=0o700)
    shutil.copy2(home / "hooks.json", backup / "hooks.json")
    entries = {}
    for name in NAMES:
        target = home / "hooks" / name
        entries[name] = {"exists": target.exists() or target.is_symlink(),
                         "symlink": str(target.readlink()) if target.is_symlink() else None}
        if target.exists():
            shutil.copy2(target, backup / name)
    receipt = {"installed": str(installed), "package_hash": expected, "entries": entries,
               "before_hooks_hash": sha(home / "hooks.json"), "status": "prepared"}
    write(backup / "receipt.json", receipt)
    try:
        for name in NAMES:
            target = home / "hooks" / name
            temporary = target.with_suffix(target.suffix + ".continuity-link")
            temporary.symlink_to(installed / "hooks" / name)
            temporary.replace(target)
        write(home / "hooks.json", clean)
        receipt["after_hooks_hash"] = sha(home / "hooks.json")
        receipt["status"] = "applied"
        write(backup / "receipt.json", receipt)
    except BaseException:
        rollback(home, backup, check_drift=False)
        raise
    return receipt


def rollback(home, backup, check_drift=True):
    receipt = json.loads((backup / "receipt.json").read_text())
    if check_drift:
        if receipt["status"] != "applied" or sha(home / "hooks.json") != receipt["after_hooks_hash"]:
            raise ValueError("registration changed since apply; reconcile instead of overwriting")
        for name in NAMES:
            target = home / "hooks" / name
            if not target.is_symlink() or str(target.readlink()) != str(Path(receipt["installed"]) / "hooks" / name):
                raise ValueError("compatibility entry changed: " + name)
    for name, old in receipt["entries"].items():
        target = home / "hooks" / name
        target.unlink(missing_ok=True)
        if old["symlink"]:
            target.symlink_to(old["symlink"])
        elif old["exists"]:
            shutil.copy2(backup / name, target)
    shutil.copy2(backup / "hooks.json", home / "hooks.json")
    receipt["status"] = "rolled_back"
    write(backup / "receipt.json", receipt)
    return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["hash", "apply", "rollback"])
    parser.add_argument("--home", type=Path, default=Path.home() / ".codex")
    parser.add_argument("--installed", type=Path)
    parser.add_argument("--backup", type=Path)
    parser.add_argument("--expected-hash")
    args = parser.parse_args()
    try:
        if args.command == "hash": result = {"package_hash": package_hash(args.installed)}
        elif args.command == "apply":
            if not args.installed or not args.backup or not args.expected_hash:
                parser.error("apply needs --installed, --backup and --expected-hash")
            result = apply(args.home.resolve(), args.installed, args.backup, args.expected_hash)
        else: result = rollback(args.home.resolve(), args.backup)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (OSError, ValueError, KeyError) as error:
        print(str(error), file=sys.stderr); sys.exit(1)


if __name__ == "__main__":
    main()
