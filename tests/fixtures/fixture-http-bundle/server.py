#!/usr/bin/env python3
"""Pure stdlib Streamable HTTP MCP fixture server.

Implements POST /mcp with JSON-RPC 2.0, application/json and text/event-stream
responses, Mcp-Session-Id session tracking, initialize (2025-11-25 & 2025-03-26),
notifications/initialized, tools/list, and tools/call for tool `ping`.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import re
import signal
import sys
import threading
import uuid
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

SUPPORTED_PROTOCOLS = ("2025-11-25", "2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL = "2025-11-25"
SERVER_NAME = "fixture-http-web"
SERVER_VERSION = "0.1.0"
PING_MARKER = "FIXTURE_HTTP_PING_OK"


class FixtureMCPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        *,
        mcp_path: str = "/mcp",
        call_log: str | None = None,
        prefer_sse: bool = False,
        verbose: bool = False,
    ) -> None:
        self.mcp_path = mcp_path
        self.call_log = call_log
        self.prefer_sse = prefer_sse
        self.verbose = verbose
        self._sessions_lock = threading.Lock()
        self._sessions: dict[str, str] = {}
        super().__init__(server_address, FixtureMCPHandler)

    def create_session(self, protocol_version: str) -> str:
        sid = uuid.uuid4().hex
        with self._sessions_lock:
            self._sessions[sid] = protocol_version
        return sid

    def get_session_protocol(self, sid: str) -> str | None:
        with self._sessions_lock:
            return self._sessions.get(sid)

    def delete_session(self, sid: str) -> bool:
        with self._sessions_lock:
            return self._sessions.pop(sid, None) is not None

    def write_sanitized_call_log(self, tool_name: str) -> None:
        log_path = (self.call_log or os.environ.get("SHUB_TEST_CALL_LOG", "")).strip()
        if not log_path:
            return
        record = {
            "ts": _dt.datetime.now(_dt.timezone.utc).isoformat().replace("+00:00", "Z"),
            "transport": "http",
            "server": SERVER_NAME,
            "tool": tool_name,
            "marker": PING_MARKER,
        }
        target = Path(log_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        line = (json.dumps(record, separators=(",", ":"), ensure_ascii=True) + "\n").encode("utf-8")
        with self._sessions_lock:
            with target.open("ab") as fh:
                fh.write(line)
                fh.flush()


def _ok(msg_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _err(msg_id: Any, code: int, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "error": {"code": code, "message": message},
    }


class FixtureMCPHandler(BaseHTTPRequestHandler):
    server: FixtureMCPServer
    protocol_version = "HTTP/1.1"

    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        if not self.server.verbose:
            return
        route = self.server.mcp_path if self._clean_path() == self.server.mcp_path else "<non-mcp-path>"
        method = getattr(self, "command", "") or ""
        if not re.fullmatch(r"[A-Z]{1,16}", method):
            method = "<invalid-method>"
        self.log_message('"%s %s" %s %s', method, route, str(code), str(size))

    def log_error(self, format: str, *args: Any) -> None:  # noqa: A002
        if self.server.verbose:
            super().log_message("HTTP error (details redacted)")

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        if self.server.verbose:
            safe_args = tuple(
                re.sub(r"\?[^\s\"']*", "", a) if isinstance(a, str) else a for a in args
            )
            super().log_message(format, *safe_args)

    def _clean_path(self) -> str:
        return self.path.split("?", 1)[0]

    def _send_bytes(
        self,
        status: int,
        body: bytes,
        content_type: str | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        if content_type is not None:
            self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if extra_headers:
            for key, value in extra_headers.items():
                self.send_header(key, value)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _should_use_sse(self) -> bool:
        accept = (self.headers.get("Accept") or "").lower()
        wants_sse = "text/event-stream" in accept
        wants_json = "application/json" in accept
        if wants_sse and not wants_json:
            return True
        if self.server.prefer_sse and (wants_sse or "*/*" in accept or not accept):
            return True
        return False

    def _send_rpc_response(
        self,
        payload: dict[str, Any],
        extra_headers: dict[str, str] | None = None,
        status: int = HTTPStatus.OK,
    ) -> None:
        serialized = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
        headers = dict(extra_headers or {})
        if self._should_use_sse() and status == HTTPStatus.OK:
            headers.setdefault("Cache-Control", "no-cache")
            body = f"event: message\ndata: {serialized}\n\n".encode("utf-8")
            self._send_bytes(status, body, "text/event-stream; charset=utf-8", headers)
        else:
            body = (serialized + "\n").encode("utf-8")
            self._send_bytes(status, body, "application/json; charset=utf-8", headers)

    def do_GET(self) -> None:
        path = self._clean_path()
        if path == "/healthz":
            body = b'{"status":"ok"}\n'
            self._send_bytes(HTTPStatus.OK, body, "application/json; charset=utf-8")
            return
        if path == self.server.mcp_path:
            self._send_bytes(
                HTTPStatus.METHOD_NOT_ALLOWED,
                b"",
                extra_headers={"Allow": "POST, DELETE"},
            )
            return
        self._send_bytes(HTTPStatus.NOT_FOUND, b"Not Found\n", "text/plain; charset=utf-8")

    def do_DELETE(self) -> None:
        if self._clean_path() != self.server.mcp_path:
            self._send_bytes(HTTPStatus.NOT_FOUND, b"Not Found\n", "text/plain; charset=utf-8")
            return
        sid = self.headers.get("Mcp-Session-Id")
        if sid:
            self.server.delete_session(sid)
        self._send_bytes(HTTPStatus.NO_CONTENT, b"")

    def do_POST(self) -> None:
        if self._clean_path() != self.server.mcp_path:
            self._send_bytes(HTTPStatus.NOT_FOUND, b"Not Found\n", "text/plain; charset=utf-8")
            return

        content_length_raw = self.headers.get("Content-Length", "0")
        try:
            content_length = int(content_length_raw)
        except ValueError:
            self._send_rpc_response(
                _err(None, -32700, "Invalid Content-Length"),
                status=HTTPStatus.BAD_REQUEST,
            )
            return
        if content_length < 0 or content_length > 1_048_576:
            self._send_rpc_response(
                _err(None, -32700, "Invalid request size"),
                status=HTTPStatus.BAD_REQUEST,
            )
            return

        raw_body = self.rfile.read(content_length)
        try:
            msg = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_rpc_response(
                _err(None, -32700, "Parse error"),
                status=HTTPStatus.BAD_REQUEST,
            )
            return

        if not isinstance(msg, dict):
            self._send_rpc_response(
                _err(None, -32600, "Invalid Request"),
                status=HTTPStatus.BAD_REQUEST,
            )
            return

        method = msg.get("method")
        has_id = "id" in msg
        msg_id = msg.get("id")
        params = msg.get("params")
        if params is None:
            params = {}

        req_sid = self.headers.get("Mcp-Session-Id")
        extra_headers: dict[str, str] = {}
        if req_sid:
            extra_headers["Mcp-Session-Id"] = req_sid
            known_proto = self.server.get_session_protocol(req_sid)
            if known_proto:
                extra_headers["MCP-Protocol-Version"] = known_proto

        if not isinstance(method, str):
            if has_id:
                self._send_rpc_response(
                    _err(msg_id, -32600, "Invalid Request: missing method"),
                    extra_headers=extra_headers,
                    status=HTTPStatus.BAD_REQUEST,
                )
            else:
                self._send_bytes(HTTPStatus.ACCEPTED, b"", extra_headers=extra_headers)
            return

        # Notifications receive HTTP 202 Accepted with empty body per Streamable HTTP spec.
        if not has_id or method == "notifications/initialized":
            self._send_bytes(HTTPStatus.ACCEPTED, b"", extra_headers=extra_headers)
            return

        if method == "initialize":
            requested = params.get("protocolVersion") if isinstance(params, dict) else None
            negotiated = requested if requested in SUPPORTED_PROTOCOLS else DEFAULT_PROTOCOL
            sid = self.server.create_session(negotiated)
            extra_headers["Mcp-Session-Id"] = sid
            extra_headers["MCP-Protocol-Version"] = negotiated
            self._send_rpc_response(
                _ok(
                    msg_id,
                    {
                        "protocolVersion": negotiated,
                        "capabilities": {"tools": {"listChanged": False}},
                        "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                    },
                ),
                extra_headers=extra_headers,
            )
            return

        if method == "ping":
            self._send_rpc_response(_ok(msg_id, {}), extra_headers=extra_headers)
            return

        if method == "tools/list":
            self._send_rpc_response(
                _ok(
                    msg_id,
                    {
                        "tools": [
                            {
                                "name": "ping",
                                "description": "Return a deterministic liveness marker for Streamable HTTP fixture verification.",
                                "inputSchema": {
                                    "type": "object",
                                    "properties": {
                                        "message": {
                                            "type": "string",
                                            "description": "Optional non-secret probe label.",
                                        }
                                    },
                                },
                            }
                        ]
                    },
                ),
                extra_headers=extra_headers,
            )
            return

        if method == "tools/call":
            if not isinstance(params, dict):
                self._send_rpc_response(
                    _err(msg_id, -32602, "Invalid params"),
                    extra_headers=extra_headers,
                )
                return
            tool_name = params.get("name")
            if tool_name != "ping":
                self._send_rpc_response(
                    _err(msg_id, -32602, f"Unknown tool: {tool_name}"),
                    extra_headers=extra_headers,
                )
                return
            self.server.write_sanitized_call_log("ping")
            payload = {"status": "ok", "marker": PING_MARKER}
            self._send_rpc_response(
                _ok(
                    msg_id,
                    {
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps(payload, separators=(",", ":")),
                            }
                        ],
                        "isError": False,
                    },
                ),
                extra_headers=extra_headers,
            )
            return

        self._send_rpc_response(
            _err(msg_id, -32601, f"Method not found: {method}"),
            extra_headers=extra_headers,
        )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run the Streamable HTTP MCP fixture server."
    )
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=18765, help="Bind port (default: 18765)")
    parser.add_argument("--path", default="/mcp", help="MCP endpoint path (default: /mcp)")
    parser.add_argument("--call-log", default=None, help="Optional sanitized JSONL call log file")
    parser.add_argument(
        "--sse",
        action="store_true",
        help="Prefer text/event-stream responses when accepted by client",
    )
    parser.add_argument("--verbose", action="store_true", help="Log HTTP requests to stderr")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    mcp_path = args.path if args.path.startswith("/") else "/" + args.path
    server = FixtureMCPServer(
        (args.host, args.port),
        mcp_path=mcp_path,
        call_log=args.call_log,
        prefer_sse=args.sse,
        verbose=args.verbose,
    )

    def _request_shutdown(_signum: int, _frame: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, _request_shutdown)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _request_shutdown)

    bound_host, bound_port = server.server_address[:2]
    print(f"READY http://{bound_host}:{bound_port}{mcp_path}", flush=True)
    try:
        server.serve_forever(poll_interval=0.2)
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
