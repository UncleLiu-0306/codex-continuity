import asyncio
import copy
import json
import tempfile
from pathlib import Path

import websockets
from heartbeat_transport import normalize, serve


def check_normalize():
    original = {"id": 7, "method": "turn/start", "params": {
        "threadId": "test", "input": [], "turnTrigger": "heartbeat",
        "toolOutput": {"name": "automation_update", "namespace": "codex_app",
                       "output": "<heartbeat>\n测试\n</heartbeat>"}}}
    raw = json.dumps(original)
    result = json.loads(normalize(raw))
    assert result["params"]["input"][0]["text"] == original["params"]["toolOutput"]["output"]
    assert "toolOutput" not in result["params"]
    assert result["params"]["turnTrigger"] == "heartbeat"
    assert normalize(normalize(raw)) == normalize(raw)
    for field, value in [("name", "other"), ("namespace", "other"), ("output", "ordinary output"),
                         ("output", {"text": "<heartbeat>x</heartbeat>"})]:
        item = copy.deepcopy(original)
        item["params"]["toolOutput"][field] = value
        candidate = json.dumps(item)
        assert normalize(candidate) == candidate
    for candidate in ["not JSON", "null", "[]", b"bytes"]:
        assert normalize(candidate) == candidate
    for change in ["method", "input"]:
        item = copy.deepcopy(original)
        if change == "method": item["method"] = "turn/steer"
        else: item["params"]["input"] = [{"type": "text", "text": "user"}]
        candidate = json.dumps(item)
        assert normalize(candidate) == candidate
    return raw, result


async def check_bridge(raw, expected):
    with tempfile.TemporaryDirectory(prefix="heartbeat-transport-") as directory:
        upstream = str(Path(directory) / "upstream.sock")
        listen = str(Path(directory) / "entry.sock")
        async def echo(connection):
            await connection.send('{"method":"probe/notification"}')
            async for message in connection:
                await connection.send(message)
        async with websockets.unix_serve(echo, path=upstream):
            worker = asyncio.create_task(serve(listen, upstream))
            try:
                for _ in range(100):
                    if Path(listen).exists(): break
                    await asyncio.sleep(.01)
                async with websockets.unix_connect(listen, proxy=None) as connection:
                    assert json.loads(await connection.recv())["method"] == "probe/notification"
                    await connection.send(raw)
                    assert json.loads(await connection.recv()) == expected
                    await connection.send('{"id":8,"result":{"ok":true}}')
                    assert await connection.recv() == '{"id":8,"result":{"ok":true}}'
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)


if __name__ == "__main__":
    asyncio.run(check_bridge(*check_normalize()))
    print("PASS: heartbeat normalization, negative cases, bidirectional RPC")
