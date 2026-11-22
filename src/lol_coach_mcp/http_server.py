from __future__ import annotations

import argparse
import json
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .server import SCHEMA_VERSION, TOOLS, handle_message


ROOT = Path(__file__).resolve().parents[2]
REQUEST_LOG = ROOT / "test-results" / "mcp-http-requests.log"


def append_request_log(entry: dict[str, Any]) -> None:
    REQUEST_LOG.parent.mkdir(exist_ok=True)
    entry = {"time": datetime.now().astimezone().isoformat(timespec="seconds"), **entry}
    with REQUEST_LOG.open("a", encoding="utf-8") as file:
        file.write(json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n")


class McpHttpHandler(BaseHTTPRequestHandler):
    server_version = "LolCoachMcpHttp/0.1.0"
    # HTTP/1.1 开启 keep-alive，避免每个请求都断开连接
    protocol_version = "HTTP/1.1"

    def route_path(self) -> str:
        path = urlparse(self.path).path
        if path != "/" and path.endswith("/"):
            path = path.rstrip("/")
        return path

    def do_GET(self) -> None:
        path = self.route_path()
        append_request_log({"httpMethod": "GET", "path": path})
        if path == "/health":
            self.write_json(200, {"ok": True, "service": "lol-coach-mcp"})
            return
        if path == "/":
            self.write_json(
                200,
                {
                    "ok": True,
                    "service": "lol-coach-mcp",
                    "mcpEndpoint": "/mcp",
                    "transport": "streamable-http",
                },
            )
            return
        if path == "/mcp":
            # Streamable HTTP 规范：不支持 SSE 下行流时，GET /mcp 必须回 405，
            # 否则客户端会把 200 JSON 当成协议错误直接断开会话。
            self.send_response(405)
            self.send_header("Allow", "POST, OPTIONS")
            self.send_header("Content-Length", "0")
            self.send_no_cache_headers()
            self.end_headers()
            return
        self.write_json(404, {"error": "not_found"})

    def do_DELETE(self) -> None:
        # 无会话状态，按规范对 DELETE /mcp 回 405
        append_request_log({"httpMethod": "DELETE", "path": self.route_path()})
        self.send_response(405)
        self.send_header("Allow", "POST, OPTIONS")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self) -> None:
        path = self.route_path()
        if path != "/mcp":
            append_request_log({"httpMethod": "POST", "path": path, "status": 404})
            self.write_json(404, {"error": "not_found"})
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length).decode("utf-8")
            message = json.loads(body)
            params = message.get("params") or {}
            append_request_log(
                {
                    "httpMethod": "POST",
                    "path": path,
                    "mcpMethod": message.get("method"),
                    "tool": params.get("name"),
                }
            )
            response = handle_message(message)
        except Exception as exc:
            append_request_log({"httpMethod": "POST", "path": path, "error": str(exc)})
            self.write_json(
                400,
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": str(exc)},
                },
            )
            return

        if response is None:
            self.send_response(202)
            # HTTP/1.1 keep-alive 下必须带 Content-Length，否则客户端会一直等响应体
            self.send_header("Content-Length", "0")
            self.send_no_cache_headers()
            self.end_headers()
            return
        self.write_json(200, response)

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, MCP-Protocol-Version")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_no_cache_headers()
        self.end_headers()

    def send_no_cache_headers(self) -> None:
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")

    def write_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_no_cache_headers()
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        return


def main() -> None:
    parser = argparse.ArgumentParser(description="Local HTTP wrapper for LOL Coach MCP")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", default=8765, type=int)
    args = parser.parse_args()

    httpd = ThreadingHTTPServer((args.host, args.port), McpHttpHandler)
    print(f"LOL Coach MCP HTTP listening on http://{args.host}:{args.port}/mcp", flush=True)
    httpd.serve_forever()


if __name__ == "__main__":
    main()
