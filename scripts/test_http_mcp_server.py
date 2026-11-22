from __future__ import annotations

import json
import subprocess
import sys
import time
import urllib.request
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
URL = "http://127.0.0.1:8765/mcp"


def post(payload: dict) -> dict:
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(URL, data=body, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=8) as response:
        return json.loads(response.read().decode("utf-8"))


def main() -> int:
    proc = subprocess.Popen(
        [sys.executable, "-m", "src.lol_coach_mcp.http_server", "--port", "8765"],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        time.sleep(1)
        initialize = post({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        tools = post({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        status = post(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "get_lol_status", "arguments": {}},
            }
        )
        print(
            json.dumps(
                {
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

