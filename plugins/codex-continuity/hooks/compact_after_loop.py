#!/usr/bin/env python3
"""Durably compact a Codex Desktop thread after a completed loop turn."""
import argparse
import fcntl
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path


ROOT = Path(os.environ.get("CODEX_COMPACT_AFTER_LOOP_ROOT", str(Path.home() / ".codex" / "compact-after-loop")))
SOCKET = Path.home() / ".codex" / "app-server-control" / "app-server-control.sock"
DESKTOP_LOG_ROOT = Path.home() / "Library" / "Logs" / "com.openai.codex"
SESSIONS_ROOT = Path.home() / ".codex" / "sessions"
ROLES = {"agent-loop", "dev-loop", "loop-state"}
RETRY_SECONDS = (1, 2, 5, 10, 30, 60)
PENDING_BARRIER_SECONDS = 10
COMPACTION_BARRIER_SECONDS = 300
WORKER_MAX_SECONDS = int(os.environ["CODEX_COMPACT_WORKER_MAX_SECONDS"]) if os.environ.get("CODEX_COMPACT_WORKER_MAX_SECONDS") else None


def now():
    return datetime.now(timezone.utc).isoformat()


def private_dir(path):
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(str(path), 0o700)


def atomic_json(path, value):
    private_dir(path.parent)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=str(path.parent), delete=False) as handle:
        os.chmod(handle.name, 0o600)
        json.dump(value, handle, ensure_ascii=False, indent=2, sort_keys=True)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
        temporary = handle.name
    try:
        os.replace(temporary, str(path))
        try:
            directory_fd = os.open(str(path.parent), os.O_RDONLY)
        except OSError:
            directory_fd = None
        if directory_fd is not None:
            try:
                try:
                    os.fsync(directory_fd)
                except OSError:
                    pass
            finally:
                os.close(directory_fd)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def valid_text(value, limit=512):
    return isinstance(value, str) and bool(value.strip()) and len(value) <= limit


def valid_thread_id(value):
    return valid_text(value, 128) and all(c.isalnum() or c in "._-" for c in value)


def valid_request_id(value):
    return isinstance(value, str) and len(value) == 24 and all(c in "0123456789abcdef" for c in value)


def worker_is_running(request_id):
    if not valid_request_id(request_id):
        return False
    path = ROOT / "workers" / (request_id + ".lock")
    if not path.is_file():
        return False
    with path.open("a+") as lock:
        acquired = False
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except BlockingIOError:
            return True
        finally:
            if acquired:
                fcntl.flock(lock, fcntl.LOCK_UN)
    return False


def active_compaction(thread_id, current_time=None):
    if not valid_thread_id(thread_id):
        return False
    current_time = current_time or datetime.now(timezone.utc)
    for path in (ROOT / "requests").glob("*.json"):
        try:
            request = read_json(path)
        except (OSError, ValueError, json.JSONDecodeError):
            continue
        if request.get("thread_id") != thread_id or request.get("status") in {"completed", "failed"}:
            continue
        # A live worker must get the next writer slot before another heartbeat
        # starts. Otherwise recurring heartbeats can starve a waiting worker
        # forever by recreating the same active-writer conflict.
        if worker_is_running(request.get("request_id")):
            return True
        if request.get("compact_requested_at"):
            try:
                age = (current_time - datetime.fromisoformat(request["compact_requested_at"])).total_seconds()
            except (TypeError, ValueError):
                continue
            if (
                request.get("status") == "compacting"
                or request.get("waiting_reason") == "completion_unconfirmed"
            ) and (worker_is_running(request.get("request_id")) or 0 <= age <= COMPACTION_BARRIER_SECONDS):
                return True
        if request.get("status") == "pending" and not request.get("worker_stopped_at"):
            try:
                age = (current_time - datetime.fromisoformat(request["requested_at"])).total_seconds()
            except (KeyError, TypeError, ValueError):
                continue
            if 0 <= age <= PENDING_BARRIER_SECONDS:
                return True
    return False


def reusable_request(thread_id, role):
    for path in (ROOT / "requests").glob("*.json"):
        try:
            request = read_json(path)
        except (OSError, ValueError, json.JSONDecodeError):
            continue
        if (
            request.get("thread_id") != thread_id
            or request.get("role") != role
            or request.get("status") in {"completed", "failed"}
            or request.get("compact_requested_at")
        ):
            continue
        if worker_is_running(request.get("request_id")):
            return request
    return None


def make_request_id(thread_id, role, task_id, generation):
    value = "\0".join((thread_id, role, task_id, generation))
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:24]


def submit(thread_id, role, task_id, generation, cwd):
    if role not in ROLES:
        raise ValueError("unsupported loop role")
    if not valid_thread_id(thread_id):
        raise ValueError("invalid thread id")
    if not valid_text(task_id) or not valid_text(generation):
        raise ValueError("task_id and generation are required")
    request_id = make_request_id(thread_id, role, task_id, generation)
    request_path = ROOT / "requests" / (request_id + ".json")
    receipt_path = ROOT / "receipts" / (request_id + ".json")
    if receipt_path.is_file():
        return read_json(receipt_path), False
    if request_path.is_file():
        return read_json(request_path), False
    if request := reusable_request(thread_id, role):
        return request, False
    request = {
        "schema_version": 2,
        "request_id": request_id,
        "thread_id": thread_id,
        "role": role,
        "task_id": task_id,
        "generation": generation,
        "cwd": str(Path(cwd).resolve()),
        "status": "pending",
        "attempts": 0,
        "requested_at": now(),
    }
    atomic_json(request_path, request)
    return request, True


def submit_turn(thread_id, turn_id, role, cwd):
    if role not in ROLES:
        raise ValueError("unsupported loop role")
    if not valid_thread_id(thread_id):
        raise ValueError("invalid thread id")
    if not valid_thread_id(turn_id):
        raise ValueError("invalid turn id")
    request_id = hashlib.sha256("\0".join((thread_id, turn_id, role)).encode("utf-8")).hexdigest()[:24]
    request_path = ROOT / "requests" / (request_id + ".json")
    receipt_path = ROOT / "receipts" / (request_id + ".json")
    if receipt_path.is_file():
        return read_json(receipt_path), False
    if request_path.is_file():
        return read_json(request_path), False
    if request := reusable_request(thread_id, role):
        return request, False
    request = {
        "schema_version": 3,
        "request_id": request_id,
        "thread_id": thread_id,
        "turn_id": turn_id,
        "role": role,
        "trigger": "loop_state" if role == "loop-state" else "loop_turn",
        "cwd": str(Path(cwd).resolve()),
        "status": "pending",
        "attempts": 0,
        "requested_at": now(),
    }
    atomic_json(request_path, request)
    return request, True


def launch_worker(request_id):
    log_path = ROOT / "logs" / (request_id + ".log")
    private_dir(log_path.parent)
    log = open(log_path, "a", encoding="utf-8")
    try:
        python = next(
            (
                candidate
                for candidate in dict.fromkeys((sys.executable, shutil.which("python3"), "/usr/bin/python3"))
                if candidate
                and subprocess.run(
                    [candidate, "-c", "import websocket"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                ).returncode == 0
            ),
            None,
        )
        if python is None:
            raise RuntimeError("no Python interpreter with websocket-client is available")
        subprocess.Popen(
            [python, str(Path(__file__).resolve()), "worker", "--request-id", request_id],
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            close_fds=True,
            start_new_session=True,
        )
    finally:
        log.close()


class Rpc:
    def __init__(self, socket_path=SOCKET):
        import websocket

        self.websocket = websocket
        stream = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        stream.connect(str(socket_path))
        self.socket = websocket.create_connection("ws://localhost/rpc", socket=stream, timeout=10, suppress_origin=True)
        self.next_id = 1
        self.inbox = []

    def send(self, value):
        self.socket.send(json.dumps(value, separators=(",", ":")))

    def receive(self, timeout):
        self.socket.settimeout(timeout)
        try:
            message = self.socket.recv()
        except self.websocket.WebSocketTimeoutException as error:
            raise TimeoutError("app-server response timed out") from error
        if not message:
            raise RuntimeError("app-server socket closed")
        return json.loads(message)

    def request(self, method, params, timeout=10):
        request_id = self.next_id
        self.next_id += 1
        self.send({"method": method, "id": request_id, "params": params})
        deadline = time.monotonic() + timeout
        while True:
            message = self.receive(max(0.001, deadline - time.monotonic()))
            if message.get("id") != request_id:
                self.inbox.append(message)
                continue
            if "error" in message:
                raise RuntimeError(json.dumps(message["error"], ensure_ascii=False))
            return message.get("result")

    def initialize(self):
        self.request("initialize", {
            "clientInfo": {"name": "compact_after_loop", "version": "2"},
            "capabilities": {"experimentalApi": True},
        })
        self.send({"method": "initialized", "params": {}})

    def wait_for_compaction(self, thread_id, timeout=180):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            message = self.inbox.pop(0) if self.inbox else self.receive(max(0.001, deadline - time.monotonic()))
            params = message.get("params") or {}
            item = params.get("item") or {}
            if message.get("method") == "item/completed" and params.get("threadId") == thread_id and item.get("type") == "contextCompaction":
                return {"turn_id": params.get("turnId"), "item_id": item.get("id")}
        return None

    def close(self):
        self.socket.close()


class DesktopIpc:
    """Small client for Desktop's existing owner/follower bridge."""

    def __init__(self, socket_path=None):
        self.socket_path = socket_path or (Path.home() / ".codex" / "ipc" / "ipc.sock")
        self.socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.socket.settimeout(10)
        self.socket.connect(str(self.socket_path))
        self.client_id = None

    def send(self, value):
        payload = json.dumps(value, separators=(",", ":")).encode("utf-8")
        self.socket.sendall(len(payload).to_bytes(4, "little") + payload)

    def receive(self):
        header = self._read_exact(4)
        if header is None:
            raise RuntimeError("Desktop IPC socket closed")
        size = int.from_bytes(header, "little")
        payload = self._read_exact(size)
        if payload is None:
            raise RuntimeError("Desktop IPC socket closed")
        return json.loads(payload.decode("utf-8"))

    def _read_exact(self, size):
        chunks = []
        remaining = size
        while remaining:
            chunk = self.socket.recv(remaining)
            if not chunk:
                return None
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    def request(self, method, params, *, target_client_id=None, version=1, timeout=30):
        request_id = str(uuid.uuid4())
        self.send({
            "type": "request",
            "requestId": request_id,
            "sourceClientId": self.client_id,
            "version": version,
            "method": method,
            "params": params,
            "targetClientId": target_client_id,
            "timeoutMs": timeout * 1000,
        })
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.socket.settimeout(max(0.001, deadline - time.monotonic()))
            message = self.receive()
            if message.get("type") == "client-discovery-request":
                self.send({
                    "type": "client-discovery-response",
                    "requestId": message.get("requestId"),
                    "response": {"canHandle": False},
                })
                continue
            if message.get("requestId") != request_id:
                continue
            if message.get("resultType") == "error":
                raise RuntimeError(str(message.get("error")))
            return message.get("result") or {}
        raise TimeoutError("Desktop IPC request timed out")

    def initialize(self):
        request_id = str(uuid.uuid4())
        self.send({
            "type": "request",
            "requestId": request_id,
            "method": "initialize",
            "params": {"clientType": "compact_after_loop"},
        })
        while True:
            message = self.receive()
            if message.get("requestId") == request_id:
                if message.get("resultType") == "error":
                    raise RuntimeError(str(message.get("error")))
                self.client_id = (message.get("result") or {}).get("clientId")
                if not valid_text(self.client_id, 128):
                    raise RuntimeError("Desktop IPC did not return a client id")
                return

    def close(self):
        self.socket.close()


def desktop_follower_compact(thread_id, ipc_factory=DesktopIpc):
    ipc = ipc_factory()
    try:
        ipc.initialize()
        request_id = str(uuid.uuid4())
        ipc.send({
            "type": "request",
            "requestId": request_id,
            "sourceClientId": ipc.client_id,
            "version": 1,
            "method": "thread-owner-discovery",
            "params": {
                "hostId": os.environ.get("CODEX_HOST_ID", "local"),
                "conversationId": thread_id,
            },
            "timeoutMs": 30000,
        })
        deadline = time.monotonic() + 30
        owner = None
        while time.monotonic() < deadline:
            ipc.socket.settimeout(max(0.001, deadline - time.monotonic()))
            message = ipc.receive()
            if message.get("type") == "client-discovery-request":
                ipc.send({
                    "type": "client-discovery-response",
                    "requestId": message.get("requestId"),
                    "response": {"canHandle": False},
                })
                continue
            if message.get("requestId") != request_id:
                continue
            if message.get("resultType") == "error":
                raise RuntimeError(str(message.get("error")))
            owner = message.get("handledByClientId")
            break
        if not valid_text(owner, 128):
            raise RuntimeError("Desktop thread owner unavailable")
        return ipc.request(
            "thread-follower-compact-thread",
            {"conversationId": thread_id},
            target_client_id=owner,
        )
    finally:
        ipc.close()


def active_writer_error(error):
    return "already has an active writer" in str(error).lower()


def wait_for_compaction_record(rpc, request, timeout=180):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if compaction := completed_compaction(rpc, request):
            return compaction
        time.sleep(min(2, max(0, deadline - time.monotonic())))
    return None


def run_follower_compaction(request_path, receipt_path, request, rpc, follower_compact, original_error):
    request.update(
        status="compacting",
        compact_requested_at=now(),
        compaction_route="desktop-follower",
        checked_at=now(),
        last_error=str(original_error),
    )
    request.pop("waiting_reason", None)
    atomic_json(request_path, request)
    try:
        follower_compact(request["thread_id"])
    except Exception as error:
        request.pop("compact_requested_at", None)
        request.pop("compaction_route", None)
        return waiting(request_path, request, "owner_unavailable", error)
    compaction = completed_compaction(rpc, request) or wait_for_compaction_record(rpc, request, timeout=30)
    if not compaction:
        return waiting(request_path, request, "completion_unconfirmed", original_error)
    request.update(status="completed", completed_at=now(), compaction=compaction)
    request.pop("waiting_reason", None)
    request.pop("last_error", None)
    atomic_json(request_path, request)
    atomic_json(receipt_path, request)
    return request


def desktop_log_text():
    logs = list(DESKTOP_LOG_ROOT.glob("*/*/*/codex-desktop-*.log"))
    if not logs:
        return ""
    latest = max(logs, key=lambda item: item.stat().st_mtime)
    prefix = latest.name.split("-t", 1)[0] + "-t"
    events = []
    for path in latest.parent.glob(prefix + "*.log"):
        with path.open(encoding="utf-8", errors="replace") as handle:
            events.extend(
                line.rstrip("\n")
                for line in handle
                if "[AppServerConnection]" in line
                and ("Transport start success" in line or "transport_closed" in line)
            )
    return "\n".join(sorted(events, key=lambda line: line.split(" ", 1)[0]))


def topology_for(thread_id, rpc, log_text=None):
    transport = None
    for line in (desktop_log_text() if log_text is None else log_text).splitlines():
        if "[AppServerConnection]" in line and "Transport start success" in line:
            transport = "websocket" if "transport=websocket" in line else ("stdio" if "transport=stdio" in line else None)
        elif "transport_closed" in line and ("transportKind=websocket" in line or "transport=websocket" in line):
            transport = None
    loaded = rpc.request("thread/loaded/list", {}).get("data", [])
    return {
        "shared": thread_id in loaded,
        "desktop_transport": transport,
        "thread_loaded": thread_id in loaded,
    }


def reversed_lines(path, block_size=65536):
    with path.open("rb") as handle:
        position = handle.seek(0, os.SEEK_END)
        remainder = b""
        while position:
            size = min(block_size, position)
            position -= size
            handle.seek(position)
            parts = (handle.read(size) + remainder).split(b"\n")
            remainder = parts.pop(0)
            for line in reversed(parts):
                if line:
                    yield line
        if remainder:
            yield remainder


def rollout_lifecycle(path):
    try:
        rollout = Path(path).expanduser().resolve(strict=True)
        sessions = SESSIONS_ROOT.resolve(strict=True)
        if os.path.commonpath((str(rollout), str(sessions))) != str(sessions):
            return {"state": "unknown", "reason": "rollout_outside_sessions"}
        before = rollout.stat()
        latest_complete = None
        for raw in reversed_lines(rollout):
            if b'"task_started"' not in raw and b'"task_complete"' not in raw:
                continue
            value = json.loads(raw)
            payload = value.get("payload") or {}
            event = payload.get("type") if value.get("type") == "event_msg" else None
            turn_id = payload.get("turn_id")
            if event not in {"task_started", "task_complete"}:
                continue
            if not valid_thread_id(turn_id):
                return {"state": "unknown", "reason": "invalid_turn_id"}
            if latest_complete is None:
                if event == "task_started":
                    return {"state": "active", "turn_id": turn_id}
                latest_complete = turn_id
            elif event == "task_started" and turn_id == latest_complete:
                after = rollout.stat()
                if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                    return {"state": "unknown", "reason": "rollout_changed"}
                return {"state": "complete", "turn_id": turn_id}
        return {"state": "unknown", "reason": "unpaired_or_missing_lifecycle"}
    except (OSError, TypeError, ValueError, json.JSONDecodeError) as error:
        return {"state": "unknown", "reason": type(error).__name__}


def coalesced_compaction(request):
    requested_at = request.get("requested_at", "")
    if request.get("compact_requested_at") or not requested_at:
        return None
    for path in (ROOT / "receipts").glob("*.json"):
        try:
            receipt = read_json(path)
        except (OSError, ValueError, json.JSONDecodeError):
            continue
        if (
            receipt.get("request_id") != request.get("request_id")
            and receipt.get("thread_id") == request.get("thread_id")
            and receipt.get("status") == "completed"
            and receipt.get("compact_requested_at", "") >= requested_at
            and receipt.get("compaction")
        ):
            return receipt
    return None


def waiting(request_path, request, reason, error=None):
    request.update(status="waiting", waiting_reason=reason, checked_at=now())
    if error:
        request["last_error"] = str(error)
    atomic_json(request_path, request)
    return request


def completed_compaction(rpc, request):
    try:
        turns = rpc.request(
            "thread/read", {"threadId": request["thread_id"], "includeTurns": True}, timeout=30
        )["thread"].get("turns", [])
    except Exception:
        return None
    return next(
        (
            {"turn_id": turn.get("id"), "item_id": item.get("id")}
            for turn in reversed(turns)
            if turn.get("startedAt", 0) >= datetime.fromisoformat(request["compact_requested_at"]).timestamp() - 5
            for item in turn.get("items", [])
            if item.get("type") == "contextCompaction"
        ),
        None,
    )


def run_once(request_id, rpc, topology_probe=topology_for, follower_compact=desktop_follower_compact):
    if not valid_request_id(request_id):
        raise ValueError("invalid request id")
    request_path = ROOT / "requests" / (request_id + ".json")
    receipt_path = ROOT / "receipts" / (request_id + ".json")
    if receipt_path.is_file():
        return read_json(receipt_path)
    request = read_json(request_path)
    if request.get("status") in {"compacting", "waiting"} and request.get("compact_requested_at"):
        if compaction := completed_compaction(rpc, request):
            request.update(status="completed", completed_at=now(), compaction=compaction)
            request.pop("waiting_reason", None)
            request.pop("last_error", None)
            atomic_json(request_path, request)
            atomic_json(receipt_path, request)
            return request
        if request.get("waiting_reason") == "completion_unconfirmed" or request.get("status") == "compacting":
            return waiting(request_path, request, "completion_unconfirmed")
    if request.get("status") == "completed":
        return request
    if covering := coalesced_compaction(request):
        request.update(
            status="completed",
            completed_at=now(),
            compaction=covering["compaction"],
            coalesced_by=covering["request_id"],
        )
        request.pop("waiting_reason", None)
        request.pop("last_error", None)
        atomic_json(request_path, request)
        atomic_json(receipt_path, request)
        return request
    lock_path = ROOT / "locks" / (request["thread_id"] + ".lock")
    private_dir(lock_path.parent)
    with lock_path.open("a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return waiting(request_path, request, "thread_locked")
        if receipt_path.is_file():
            return read_json(receipt_path)
        request = read_json(request_path)
        if request.get("status") == "completed":
            return request
        request["attempts"] = int(request.get("attempts", 0)) + 1
        topology = topology_probe(request["thread_id"], rpc)
        request.update(topology=topology, checked_at=now())
        resumed = False
        if not topology.get("shared"):
            thread = rpc.request(
                "thread/read", {"threadId": request["thread_id"], "includeTurns": False}, timeout=30
            )["thread"]
            status = thread["status"]["type"]
            if status != "notLoaded":
                return waiting(request_path, request, "topology_unavailable")
            lifecycle = rollout_lifecycle(thread.get("path"))
            request["rollout_lifecycle_before_resume"] = lifecycle
            if lifecycle.get("state") != "complete":
                reason = "turn_active" if lifecycle.get("state") == "active" else "rollout_unavailable"
                return waiting(request_path, request, reason)
            try:
                rpc.request("thread/resume", {"threadId": request["thread_id"], "excludeTurns": True}, timeout=30)
                resumed = True
            except Exception as error:
                if active_writer_error(error):
                    return run_follower_compaction(request_path, receipt_path, request, rpc, follower_compact, error)
                return waiting(request_path, request, "rpc_error", error)
            topology = topology_probe(request["thread_id"], rpc)
            request.update(topology=topology, checked_at=now())
            if not topology.get("shared"):
                return waiting(request_path, request, "topology_unavailable")
            thread = rpc.request(
                "thread/read", {"threadId": request["thread_id"], "includeTurns": False}, timeout=30
            )["thread"]
            status = thread["status"]["type"]
            lifecycle = rollout_lifecycle(thread.get("path"))
            request["rollout_lifecycle_after_resume"] = lifecycle
            if lifecycle.get("state") != "complete":
                reason = "turn_active" if lifecycle.get("state") == "active" else "rollout_unavailable"
                return waiting(request_path, request, reason)
        else:
            status = rpc.request(
                "thread/read", {"threadId": request["thread_id"], "includeTurns": False}, timeout=30
            )["thread"]["status"]["type"]
        if status != "idle":
            reason = "turn_active" if status == "active" else "thread_" + status
            return waiting(request_path, request, reason)
        compact_started = False
        try:
            if not resumed:
                rpc.request("thread/resume", {"threadId": request["thread_id"], "excludeTurns": True}, timeout=30)
            request.update(status="compacting", compact_requested_at=now())
            request.pop("waiting_reason", None)
            request.pop("last_error", None)
            atomic_json(request_path, request)
            rpc.request("thread/compact/start", {"threadId": request["thread_id"]})
            compact_started = True
            compaction = rpc.wait_for_compaction(request["thread_id"])
        except Exception as error:
            if not compact_started and active_writer_error(error):
                return run_follower_compaction(request_path, receipt_path, request, rpc, follower_compact, error)
            if compact_started:
                if completed := completed_compaction(rpc, request):
                    compaction = completed
                else:
                    return waiting(request_path, request, "completion_unconfirmed", error)
            else:
                return waiting(request_path, request, "rpc_error", error)
        if not compaction:
            compaction = completed_compaction(rpc, request)
        if not compaction:
            return waiting(request_path, request, "completion_unconfirmed")
        request.update(status="completed", completed_at=now(), compaction=compaction)
        request.pop("waiting_reason", None)
        request.pop("last_error", None)
        atomic_json(request_path, request)
        atomic_json(receipt_path, request)
        return request


def run_worker(request_id, rpc_factory=Rpc, topology_probe=topology_for, max_seconds=WORKER_MAX_SECONDS):
    if not valid_request_id(request_id):
        raise ValueError("invalid request id")
    worker_lock_path = ROOT / "workers" / (request_id + ".lock")
    private_dir(worker_lock_path.parent)
    with worker_lock_path.open("a+") as worker_lock:
        try:
            fcntl.flock(worker_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return read_json(ROOT / "requests" / (request_id + ".json"))
        deadline = time.monotonic() + max_seconds if max_seconds is not None else None
        attempt = 0
        while deadline is None or time.monotonic() < deadline:
            rpc = None
            try:
                rpc = rpc_factory()
                rpc.initialize()
                result = run_once(request_id, rpc, topology_probe)
                if result.get("status") == "completed":
                    return result
            except Exception as error:
                path = ROOT / "requests" / (request_id + ".json")
                request = read_json(path)
                request["attempts"] = int(request.get("attempts", 0)) + 1
                waiting(path, request, "rpc_error", error)
            finally:
                if rpc is not None:
                    try:
                        rpc.close()
                    except Exception:
                        pass
            delay = RETRY_SECONDS[min(attempt, len(RETRY_SECONDS) - 1)]
            attempt += 1
            time.sleep(delay if deadline is None else min(delay, max(0, deadline - time.monotonic())))
        path = ROOT / "requests" / (request_id + ".json")
        request = read_json(path)
        request["worker_stopped_at"] = now()
        atomic_json(path, request)
        return request


def submit_from_cli(role, task_id, generation):
    thread_id = os.environ.get("CODEX_THREAD_ID")
    if not valid_thread_id(thread_id):
        return {"submitted": False, "reason": "CODEX_THREAD_ID is unavailable"}
    request, created = submit(thread_id, role, task_id, generation, Path.cwd())
    if request.get("status") != "completed" and not worker_is_running(request["request_id"]):
        launch_worker(request["request_id"])
    return {
        "submitted": True,
        "created": created,
        "request_id": request["request_id"],
        "thread_id": thread_id,
        "status": request["status"],
    }


def submit_turn_from_cli(role, thread_id, turn_id, cwd):
    request, created = submit_turn(thread_id, turn_id, role, cwd)
    if request.get("status") != "completed" and not worker_is_running(request["request_id"]):
        launch_worker(request["request_id"])
    return {
        "submitted": True,
        "created": created,
        "request_id": request["request_id"],
        "thread_id": thread_id,
        "turn_id": turn_id,
        "status": request["status"],
    }


def main(argv=None):
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="action", required=True)
    submit_parser = subparsers.add_parser("submit")
    submit_parser.add_argument("--role", required=True, choices=sorted(ROLES))
    submit_parser.add_argument("--task-id", required=True)
    submit_parser.add_argument("--generation", required=True)
    turn_parser = subparsers.add_parser("submit-turn")
    turn_parser.add_argument("--role", required=True, choices=sorted(ROLES))
    turn_parser.add_argument("--thread-id", required=True)
    turn_parser.add_argument("--turn-id", required=True)
    turn_parser.add_argument("--cwd", default=str(Path.cwd()))
    worker_parser = subparsers.add_parser("worker")
    worker_parser.add_argument("--request-id", required=True)
    args = parser.parse_args(argv)
    if args.action == "submit":
        result = submit_from_cli(args.role, args.task_id, args.generation)
    elif args.action == "submit-turn":
        result = submit_turn_from_cli(args.role, args.thread_id, args.turn_id, args.cwd)
    else:
        result = run_worker(args.request_id)
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
