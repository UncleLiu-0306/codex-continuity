#!/usr/bin/env python3
"""Normalize native heartbeat RPC input before Codex history and hooks."""
import argparse
import asyncio
import json
import os
import signal
import socket
from pathlib import Path

import websockets


def normalize(raw):
    if not isinstance(raw, str):
        return raw
    try:
        message = json.loads(raw)
    except (ValueError, TypeError):
        return raw
    if not isinstance(message, dict) or message.get("method") != "turn/start":
        return raw
    params = message.get("params")
    if not isinstance(params, dict) or params.get("input") != []:
        return raw
    output = params.get("toolOutput")
    if not isinstance(output, dict):
        return raw
    text = output.get("output")
    if (output.get("namespace") != "codex_app"
            or output.get("name") != "automation_update"
            or not isinstance(text, str)
            or not text.strip().startswith("<heartbeat>")
            or not text.strip().endswith("</heartbeat>")):
        return raw
    params["input"] = [{"type": "text", "text": text, "text_elements": []}]
    del params["toolOutput"]
    return json.dumps(message, ensure_ascii=False, separators=(",", ":"))


async def serve(listen, upstream):
    async def bridge(client):
        try:
            async with websockets.unix_connect(upstream, uri="ws://localhost/rpc", max_size=None, proxy=None, compression=None) as server:
                async def pump(source, target, convert=False):
                    async for raw in source:
                        await target.send(normalize(raw) if convert else raw)
                tasks = [asyncio.create_task(pump(client, server, True)),
                         asyncio.create_task(pump(server, client))]
                try:
                    done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                    for task in done:
                        task.result()
                finally:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
        except (OSError, websockets.ConnectionClosed):
            await client.close(code=1011, reason="Codex upstream disconnected")

    # Socket directory must be private; never expose the unauthenticated RPC on TCP.
    path = Path(listen)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.exists():
        raise RuntimeError("Refusing to replace an existing socket: " + listen)
    try:
        async with websockets.unix_serve(bridge, path=listen, max_size=None):
            os.chmod(listen, 0o600)
            await asyncio.Future()
    finally:
        path.unlink(missing_ok=True)


async def managed(listen, upstream, codex):
    for name in (listen, upstream):
        path = Path(name)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if path.exists():
            with socket.socket(socket.AF_UNIX) as probe:
                try:
                    probe.connect(name)
                except ConnectionRefusedError:
                    path.unlink()
                else:
                    raise RuntimeError("Socket already active: " + name)
    process = await asyncio.create_subprocess_exec(
        codex, "-c", "features.code_mode_host=true", "app-server",
        "--listen", "unix://" + upstream, "--analytics-default-enabled")
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    tasks = []
    try:
        for _ in range(300):
            if process.returncode is not None:
                raise RuntimeError("Codex exited during startup")
            if Path(upstream).exists():
                break
            await asyncio.sleep(.1)
        else:
            raise TimeoutError("Codex socket startup timed out")
        tasks = [asyncio.create_task(serve(listen, upstream)),
                 asyncio.create_task(process.wait()), asyncio.create_task(stop.wait())]
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if process.returncode is None:
            process.terminate()
            try:
                await asyncio.wait_for(process.wait(), 10)
            except asyncio.TimeoutError:
                process.kill()
                await process.wait()
        Path(upstream).unlink(missing_ok=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--listen", required=True)
    parser.add_argument("--upstream", required=True)
    parser.add_argument("--codex", help="Start and supervise the original Codex binary")
    args = parser.parse_args()
    asyncio.run(managed(args.listen, args.upstream, args.codex) if args.codex
                else serve(args.listen, args.upstream))
