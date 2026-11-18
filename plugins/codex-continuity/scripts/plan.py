#!/usr/bin/env python3
"""本地计划双核对；只验证记录与身份，语义结论仍由任务 owner 裁定。"""
import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile


ROOT = Path(os.environ.get("CODEX_PLAN_ROOT", str(Path.home() / ".codex/continuity-plans")))


def identity(value):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", value) or value in {".", ".."}:
        raise ValueError("invalid identity")
    return value


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def atomic(path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile("w", dir=str(path.parent), encoding="utf-8", delete=False) as handle:
        os.chmod(handle.name, 0o600)
        json.dump(value, handle, ensure_ascii=False, indent=2)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(handle.name, path)


@contextmanager
def lock():
    ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (ROOT / ".lock").open("a") as handle:
        os.chmod(handle.name, 0o600)
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def load(task):
    return json.loads((ROOT / identity(task) / "state.json").read_text())


def save(state):
    atomic(ROOT / state["id"] / "state.json", state)


def requirements(text):
    # 只读需求表第一列或 Rxx 标题，正文中的引用不建立新需求。
    result = {}
    for line in text.splitlines():
        match = re.match(r"(?:\|\s*|#{1,6}\s+)(R\d+)\s*(?:\||[:： -])\s*(.+)", line)
        if match:
            key, body = match.groups()
            if key in result:
                raise ValueError("duplicate requirement: " + key)
            result[key] = body.strip().rstrip("|").strip()
    if not result or any(not body for body in result.values()):
        raise ValueError("plan needs Rxx requirement table rows or headings")
    return result


def current_plan(state):
    if digest(state["plan"]) != state["plan_hash"]:
        raise ValueError("plan changed; revise with reason before continuing")


def snapshot(state, text):
    path = ROOT / state["id"] / "revisions" / (str(state["revision"]) + ".md")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with path.open("x", encoding="utf-8") as handle:
        handle.write(text)
    path.chmod(0o600)


def init(task, plan, session):
    path = ROOT / identity(task) / "state.json"
    if path.exists():
        raise ValueError("task already exists; bind or revise instead")
    plan = Path(plan).resolve()
    text = plan.read_text()
    state = {"id": task, "owner": identity(session), "plan": str(plan), "plan_hash": digest(plan),
             "revision": 1, "requirements": requirements(text), "scopes": {}, "records": [],
             "revisions": [], "stage": "development"}
    snapshot(state, text)
    save(state)
    bind(state, session, "owner", [])
    return state


def bind(state, session, role, assigned):
    session = identity(session)
    if role == "owner" and session != state["owner"]:
        raise ValueError("owner transfer requires explicit task revision")
    if role == "child" and (not assigned or set(assigned) - state["requirements"].keys()):
        raise ValueError("child needs assigned requirements")
    path = ROOT / "bindings" / (session + ".json")
    if path.exists() and json.loads(path.read_text())["task"] != state["id"]:
        raise ValueError("session already bound to another task; unbind first")
    atomic(path, {"task": state["id"], "role": role, "assigned": assigned})


def files(paths):
    result = {}
    for name in paths:
        path = Path(name).resolve()
        if path.is_dir():
            # 调用者只声明有关范围；不读取整个项目或用户目录。
            children = sorted(p for p in path.rglob("*") if p.is_file() and
                              not any(x in {".git", "__pycache__", ".DS_Store"} for x in p.parts))
            result[str(path)] = {str(p.relative_to(path)): digest(p) for p in children}
        else:
            result[str(path)] = digest(path) if path.is_file() else None
    return result


def candidate(state, req):
    scope = state["scopes"].get(req)
    if not scope:
        raise ValueError("requirement needs scope: " + req)
    value = {"requirement": state["requirements"][req], "scope": scope,
             "files": files(scope["inputs"])}
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def scope(state, req, inputs, environment, checks):
    if req not in state["requirements"] or not inputs or not environment.strip():
        raise ValueError("requirement, inputs and environment are required")
    if set(checks) - {"test", "acceptance"} or not checks:
        raise ValueError("checks must include test and/or acceptance")
    state["scopes"][req] = {"inputs": [str(Path(p).resolve()) for p in inputs],
                              "environment": environment, "checks": sorted(set(checks))}
    state["stage"] = "development"
    save(state)


def valid_record(record, state, req, kind):
    return (record["requirement"] == req and record["kind"] == kind and record["status"] == "passed"
            and record["candidate"] == candidate(state, req)
            and (kind != "result" or record.get("validation") == validation_refs(state, req))
            and all(Path(p).is_file() and digest(p) == sha for p, sha in record["evidence"].items()))


def validation_refs(state, req):
    return {kind: next((i for i in range(len(state["records"]) - 1, -1, -1)
                        if state["records"][i]["requirement"] == req and state["records"][i]["kind"] == kind), None)
            for kind in state["scopes"][req]["checks"]}


def check(state, stage):
    current_plan(state)
    gaps = []
    for req in state["requirements"]:
        if req not in state["scopes"]:
            gaps.append(req + ": scope missing")
            continue
        kinds = ["implementation"]
        if stage == "complete":
            kinds += state["scopes"][req]["checks"] + ["result"]
        for kind in kinds:
            latest = next((r for r in reversed(state["records"]) if r["requirement"] == req and r["kind"] == kind), None)
            if not latest or not valid_record(latest, state, req, kind):
                gaps.append(req + ": " + kind + " missing, failed or stale")
    state["stage"] = ("complete" if stage == "complete" else "validation") if not gaps else "development" if stage == "implementation" else "validation-gaps"
    save(state)
    return {"task": state["id"], "revision": state["revision"], "stage": state["stage"], "gaps": gaps}


def record(state, req, kind, status, reason, evidence):
    current_plan(state)
    if not reason.strip() or not evidence or not all(Path(p).is_file() for p in evidence):
        raise ValueError("reason and existing evidence files required")
    if kind in {"test", "acceptance", "result"} and check(state, "implementation")["gaps"]:
        raise ValueError("first reconcile all implementation gaps")
    if kind == "result":
        for check_kind in state["scopes"][req]["checks"]:
            latest = next((r for r in reversed(state["records"]) if r["requirement"] == req and r["kind"] == check_kind), None)
            if not latest or not valid_record(latest, state, req, check_kind):
                raise ValueError("result needs current " + check_kind + " evidence")
    entry = {"requirement": req, "kind": kind, "status": status, "reason": reason,
                             "revision": state["revision"], "candidate": candidate(state, req),
                             "evidence": {str(Path(p).resolve()): digest(p) for p in evidence}}
    if kind == "result":
        entry["validation"] = validation_refs(state, req)
    state["records"].append(entry)
    state["stage"] = "development" if kind == "implementation" else "validation"
    save(state)


def revise(state, reason, authorization=None):
    if not reason.strip():
        raise ValueError("revision reason required")
    text = Path(state["plan"]).read_text()
    new = requirements(text)
    changed = [k for k, v in state["requirements"].items() if new.get(k) != v]
    if changed and (not authorization or not Path(authorization).is_file()):
        raise ValueError("removing or rewriting commitments needs saved user scope authorization")
    auth = {str(Path(authorization).resolve()): digest(authorization)} if authorization else {}
    state["revisions"].append({"revision": state["revision"], "hash": state["plan_hash"],
                                "reason": reason, "changed": changed, "authorization": auth})
    state["revision"] += 1
    state["plan_hash"] = digest(state["plan"])
    state["requirements"] = new
    state["stage"] = "development"
    snapshot(state, text)
    save(state)


def enabled():
    config = ROOT / "config.json"
    return os.environ.get("CODEX_PLAN_ENABLED", "1") != "0" and (
        not config.exists() or json.loads(config.read_text()).get("enabled", True))


def hook(event):
    if not enabled():
        return {}
    session = event.get("session_id", "")
    if not session:
        return {}
    binding = ROOT / "bindings" / (identity(session) + ".json")
    if binding.exists():
        bound = json.loads(binding.read_text()); state = load(bound["task"])
        message = ("当前计划 " + state["id"] + "，修订 " + str(state["revision"]) + "，位置 " + state["plan"] +
                   "，记录 " + str(ROOT / state["id"] / "state.json") + "，阶段 " + state["stage"] +
                   "。先读回计划和当前缺口；已通过记录仍需核对候选是否变化。将身份、阶段、缺口和下一步写入已有 checkpoint 的文字字段，不修改原 schema 或覆盖他人理解。")
        if bound["role"] == "child":
            message += " 子任务只负责 " + ",".join(bound["assigned"]) + "，不得裁定整个任务完成。"
    else:
        message = ("长程、跨轮或无项目开发开始实现前，先保存本地计划并登记稳定需求编号。已有项目计划直接复用，不另造竞争计划；简单问答无需计划。"
                   "开发后逐项核对功能、入口、消费者、配置及失败路径，缺项继续补；必要测试和真实验收后，再逐项核对原计划效果与证据，缺项继续补验。"
                   "使用插件 codex-implementing-plan Skill 及 scripts/plan.py；无项目可将 plan.md 放在私有任务目录。")
    return {"hookSpecificOutput": {"hookEventName": event.get("hook_event_name", "UserPromptSubmit"), "additionalContext": message}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("init"); p.add_argument("--task", required=True); p.add_argument("--plan", required=True); p.add_argument("--session", required=True)
    p = sub.add_parser("bind"); p.add_argument("--task", required=True); p.add_argument("--session", required=True); p.add_argument("--role", choices=["owner", "child"], default="owner"); p.add_argument("--assigned", nargs="*", default=[])
    p = sub.add_parser("unbind"); p.add_argument("--session", required=True)
    p = sub.add_parser("scope"); p.add_argument("--task", required=True); p.add_argument("--requirement", required=True); p.add_argument("--inputs", nargs="+", required=True); p.add_argument("--environment", required=True); p.add_argument("--checks", nargs="+", choices=["test", "acceptance"], default=["test", "acceptance"])
    p = sub.add_parser("record"); p.add_argument("--task", required=True); p.add_argument("--requirement", required=True); p.add_argument("--kind", choices=["implementation", "test", "acceptance", "result"], required=True); p.add_argument("--status", choices=["passed", "gap"], required=True); p.add_argument("--reason", required=True); p.add_argument("--evidence", nargs="+", required=True)
    p = sub.add_parser("check"); p.add_argument("--task", required=True); p.add_argument("--stage", choices=["implementation", "complete"], required=True)
    p = sub.add_parser("revise"); p.add_argument("--task", required=True); p.add_argument("--reason", required=True); p.add_argument("--authorization")
    p = sub.add_parser("show"); p.add_argument("--task", required=True)
    sub.add_parser("hook")
    args = parser.parse_args()
    try:
        if args.command == "hook":
            print(json.dumps(hook(json.load(sys.stdin)), ensure_ascii=False)); return
        with lock():
            if args.command == "init": result = init(args.task, args.plan, args.session)
            elif args.command == "unbind":
                (ROOT / "bindings" / (identity(args.session) + ".json")).unlink(); result = {"unbound": args.session}
            else:
                state = load(args.task)
                if args.command == "bind": bind(state, args.session, args.role, args.assigned)
                elif args.command == "scope": scope(state, args.requirement, args.inputs, args.environment, args.checks)
                elif args.command == "record": record(state, args.requirement, args.kind, args.status, args.reason, args.evidence)
                elif args.command == "revise": revise(state, args.reason, args.authorization)
                elif args.command == "check":
                    result = check(state, args.stage); print(json.dumps(result, ensure_ascii=False)); sys.exit(bool(result["gaps"]))
                result = load(args.task)
            print(json.dumps(result, ensure_ascii=False))
    except (OSError, ValueError, KeyError) as error:
        print(json.dumps({"error": str(error)}, ensure_ascii=False), file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
