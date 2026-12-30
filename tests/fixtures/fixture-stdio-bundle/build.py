#!/usr/bin/env python3
"""Build script for fixture-stdio-bundle.

Generates dist/server.py as a standalone Python 3.11+ stdlib JSON-RPC 2.0 MCP
stdio server inside the bundle directory.
"""

from __future__ import annotations

import os
from pathlib import Path

SERVER_SOURCE = '''#!/usr/bin/env python3
"""Pure stdlib JSON-RPC 2.0 stdio MCP fixture server."""

from __future__ import annotations

import datetime as _dt
import json
import os
import sys
from pathlib import Path
from typing import Any

SUPPORTED_PROTOCOLS = ("2025-11-25", "2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL = "2025-11-25"
SERVER_NAME = "fixture-stdio-echo"
SERVER_VERSION = "0.1.0"
PING_MARKER = "FIXTURE_STDIO_PING_OK"


def _write_sanitized_call_log(tool_name: str) -> None:
    log_path = os.environ.get("SHUB_TEST_CALL_LOG", "").strip()
    if not log_path:
        return
    record = {
        "ts": _dt.datetime.now(_dt.timezone.utc).isoformat().replace("+00:00", "Z"),
        "transport": "stdio",
        "server": SERVER_NAME,
        "tool": tool_name,
        "marker": PING_MARKER,
    }
    target = Path(log_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    line = (json.dumps(record, separators=(",", ":"), ensure_ascii=True) + "\\n").encode("utf-8")
    with target.open("ab") as fh:
        fh.write(line)
        fh.flush()


def _send(payload: dict[str, Any]) -> None:
    encoded = (json.dumps(payload, separators=(",", ":"), ensure_ascii=False) + "\\n").encode("utf-8")
    sys.stdout.buffer.write(encoded)
    sys.stdout.buffer.flush()


def _ok(msg_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _err(msg_id: Any, code: int, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "error": {"code": code, "message": message},
    }


def _handle_message(msg: Any) -> dict[str, Any] | None:
    if not isinstance(msg, dict):
        return _err(None, -32600, "Invalid Request")

    method = msg.get("method")
    has_id = "id" in msg
    msg_id = msg.get("id")
    params = msg.get("params")
    if params is None:
        params = {}

    if not isinstance(method, str):
        if has_id:
            return _err(msg_id, -32600, "Invalid Request: missing method")
        return None

    # Notifications MUST NOT produce a response.
    if not has_id or method == "notifications/initialized":
        return None

    if method == "initialize":
        requested = params.get("protocolVersion") if isinstance(params, dict) else None
        negotiated = requested if requested in SUPPORTED_PROTOCOLS else DEFAULT_PROTOCOL
        return _ok(
            msg_id,
            {
                "protocolVersion": negotiated,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            },
        )

    if method == "ping":
        return _ok(msg_id, {})

    if method == "tools/list":
        return _ok(
            msg_id,
            {
                "tools": [
                    {
                        "name": "ping",
                        "description": "Return a deterministic liveness marker for fixture verification.",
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
        )

    if method == "tools/call":
        if not isinstance(params, dict):
            return _err(msg_id, -32602, "Invalid params")
        tool_name = params.get("name")
        if tool_name != "ping":
            return _err(msg_id, -32602, f"Unknown tool: {tool_name}")
        _write_sanitized_call_log("ping")
        payload = {"status": "ok", "marker": PING_MARKER}
        return _ok(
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
        )

    return _err(msg_id, -32601, f"Method not found: {method}")


def main() -> int:
    stdin = sys.stdin.buffer
    while True:
        raw_line = stdin.readline()
        if not raw_line:
            break
        text = raw_line.decode("utf-8", errors="replace").strip()
        if not text:
            continue
        try:
            msg = json.loads(text)
        except json.JSONDecodeError:
            _send(_err(None, -32700, "Parse error"))
            continue
        response = _handle_message(msg)
        if response is not None:
            _send(response)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''


def main() -> int:
    bundle_root = Path(__file__).resolve().parent
    dist_dir = bundle_root / "dist"
    dist_dir.mkdir(parents=True, exist_ok=True)
    server_path = dist_dir / "server.py"
    server_path.write_bytes(SERVER_SOURCE.encode("utf-8"))
    try:
        os.chmod(server_path, 0o755)
    except OSError:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
