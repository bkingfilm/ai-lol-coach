from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
RESULTS_DIR = ROOT / "test-results"
SENSITIVE_MARKERS = [
    "token",
    "auth",
    "lockfile",
    "remoting",
    "riotclient-auth",
    "commandLine",
    "LeagueClientUx",
    "WeGameApps",
]


class McpClient:
    def __init__(self) -> None:
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "src.lol_coach_mcp.server"],
            cwd=ROOT,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

    def close(self) -> None:
        if self.proc.stdin:
            self.proc.stdin.close()
        self.proc.terminate()
        try:
            self.proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self.proc.kill()

    def send(self, message: dict[str, Any]) -> None:
        if not self.proc.stdin:
            raise RuntimeError("MCP stdin is closed")
        body = json.dumps(message, ensure_ascii=False).encode("utf-8")
        self.proc.stdin.write(f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body)
        self.proc.stdin.flush()

    def receive(self) -> dict[str, Any]:
        if not self.proc.stdout:
            raise RuntimeError("MCP stdout is closed")
        headers: dict[str, str] = {}
        while True:
            line = self.proc.stdout.readline()
            if not line:
                stderr = ""
                if self.proc.stderr:
                    stderr = self.proc.stderr.read().decode("utf-8", errors="replace")
                raise RuntimeError(f"MCP server closed unexpectedly: {stderr}")
            if line in (b"\r\n", b"\n"):
                break
            key, value = line.decode("ascii").split(":", 1)
            headers[key.lower()] = value.strip()
        body = self.proc.stdout.read(int(headers["content-length"]))
        return json.loads(body.decode("utf-8"))

    def request(self, message: dict[str, Any]) -> dict[str, Any]:
        self.send(message)
        return self.receive()


def tool_call(client: McpClient, message_id: int, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    response = client.request(
        {
            "jsonrpc": "2.0",
            "id": message_id,
            "method": "tools/call",
            "params": {
                "name": name,
                "arguments": arguments or {},
            },
        }
    )
    if "error" in response:
        return {"tool": name, "ok": False, "error": response["error"]}
    text = response["result"]["content"][0]["text"]
    data = json.loads(text)
    return {
        "tool": name,
        "ok": True,
        "summary": summarize_tool_result(name, data),
        "data": data,
    }


def summarize_tool_result(name: str, data: dict[str, Any]) -> dict[str, Any]:
    if name == "get_lol_status":
        return {
            "running": data.get("running"),
            "phase": data.get("phase"),
            "availability": data.get("availability"),
            "ports": data.get("ports"),
        }
    if name == "get_recent_match":
        return {
            "phase": data.get("phase"),
            "recentMatches": len(data.get("recentMatches") or []),
            "availability": data.get("availability"),
        }
    if name == "get_champion_select":
        return {
            "phase": data.get("phase"),
            "hasChampSelect": bool(data.get("champSelect")),
            "unavailableReason": data.get("unavailableReason"),
        }
    if name == "get_live_game_state":
        return {
            "phase": data.get("phase"),
            "hasLiveGame": bool(data.get("liveGame")),
            "unavailableReason": data.get("unavailableReason"),
        }
    if name == "analyze_current_game":
        return {
            "phase": data.get("phase"),
            "adviceCount": len(data.get("advice") or []),
            "advice": data.get("advice"),
        }
    return {"keys": sorted(data.keys())}


def main() -> int:
    RESULTS_DIR.mkdir(exist_ok=True)
    client = McpClient()
    try:
        initialize = client.request(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {
                        "name": "lol-coach-local-test",
                        "version": "0.1.0",
                    },
                },
            }
        )
        client.send({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
        tools_list = client.request({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        tool_names = [tool["name"] for tool in tools_list["result"]["tools"]]
        results = [
            tool_call(client, 3, "get_lol_status"),
            tool_call(client, 4, "get_recent_match", {"limit": 3}),
            tool_call(client, 5, "get_champion_select"),
            tool_call(client, 6, "get_live_game_state"),
            tool_call(client, 7, "analyze_current_game"),
        ]
    finally:
        client.close()

    report = {
        "testedAt": datetime.now().astimezone().isoformat(timespec="seconds"),
        "initialize": initialize,
        "tools": tool_names,
        "results": results,
    }
    output_path = RESULTS_DIR / "mcp-local-test-latest.json"
    report_text = json.dumps(report, ensure_ascii=False, indent=2)
    output_path.write_text(report_text, encoding="utf-8")
    sensitive_hits = [marker for marker in SENSITIVE_MARKERS if marker.lower() in report_text.lower()]

    print(
        json.dumps(
            {
                "output": str(output_path),
                "tools": tool_names,
                "summaries": [r.get("summary") for r in results],
                "sensitiveHits": sensitive_hits,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0 if all(result.get("ok") for result in results) and not sensitive_hits else 1


if __name__ == "__main__":
    raise SystemExit(main())
