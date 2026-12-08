from __future__ import annotations

import json
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
_DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def post(url: str, payload: dict) -> dict:
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    with _DIRECT_OPENER.open(request, timeout=8) as response:
        return json.loads(response.read().decode("utf-8"))


def main() -> int:
    port = pick_free_port()
    url = f"http://127.0.0.1:{port}/mcp"
    proc = subprocess.Popen(
        [sys.executable, "-m", "src.lol_coach_mcp.http_server", "--port", str(port)],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        time.sleep(0.8)
        initialize = post(url, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        tools = post(url, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        status = post(
            url,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "get_lol_status", "arguments": {}},
            },
        )
        print(
            json.dumps(
                {
                    "port": port,
                    "initialize": initialize.get("result", {}).get("serverInfo"),
                    "tools": [tool["name"] for tool in tools["result"]["tools"]],
                    "status": json.loads(status["result"]["content"][0]["text"]),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()


if __name__ == "__main__":
    raise SystemExit(main())
