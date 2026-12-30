"""Minimal MCP client. Never invoke a tool or forward server diagnostics."""

import http.client
import json
import os
import signal
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from . import __version__
from .models import HubError, require
from .paths import resolve_command

VERSION = "2025-11-25"
LIMIT = 4 * 1024 * 1024
MAX_TOOL_PAGES = 20


def _matches_id(response, expected):
    value = response.get("id")
    return type(value) is type(expected) and value == expected


def exchange(send, expected):
    def call(method, params, number=None):
        msg = {"jsonrpc": "2.0", "method": method, "params": params}
        if number is not None:
            msg["id"] = number
        result = send(msg, version)
        if number is not None:
            require(result["jsonrpc"] == "2.0" and _matches_id(result, number)
                    and "error" not in result and isinstance(result["result"], dict), 8)
            return result["result"]

    version = VERSION
    init = call("initialize", {"protocolVersion": version, "capabilities": {},
                               "clientInfo": {"name": "skill-hub", "version": __version__}}, 1)
    version = init["protocolVersion"]
    require(isinstance(version, str) and version, 8)
    call("notifications/initialized", {})
    params = {}
    cursors = set()
    for page in range(MAX_TOOL_PAGES):
        result = call("tools/list", params, page + 2)
        tools = result["tools"]
        require(isinstance(tools, list) and all(isinstance(t, dict) and isinstance(t.get("name"), str)
                                               for t in tools), 8)
        if not expected or any(t["name"] == expected for t in tools):
            return
        cursor = result.get("nextCursor")
        require(isinstance(cursor, str) and cursor and cursor not in cursors, 8)
        cursors.add(cursor)
        params = {"cursor": cursor}
    raise HubError(8, "MCP tool page limit exceeded")


def kill_tree(proc):
    if os.name == "nt":
        taskkill = resolve_command("taskkill")
        require(taskkill, 8, "Taskkill executable missing")
        subprocess.run([taskkill, "/PID", str(proc.pid), "/T", "/F"], timeout=5,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def stdio(server, env, cwd, timeout):
    env.update(server.get("static_env", {}))
    name = server["command"]
    command = resolve_command(cwd / name if os.path.dirname(name) else name, path=env.get("PATH"))
    require(command, 8, "Missing MCP executable")
    argv = [command, *server["args"]]
    proc = subprocess.Popen(argv, env=env, cwd=cwd,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            start_new_session=os.name != "nt", bufsize=0)
    deadline = time.monotonic() + timeout

    def send(msg, _version):
        _remaining(deadline)
        proc.stdin.write(json.dumps(msg).encode() + b"\n")
        if "id" in msg:
            while True:
                line = proc.stdout.readline(LIMIT)
                require(line and line.endswith(b"\n"), 8)
                reply = json.loads(line)
                if "id" in reply:
                    return reply

    passed = threading.Event()

    def run():
        try:
            exchange(send, server.get("smoke_expect_tool"))
            _remaining(deadline)
            passed.set()
        except Exception:
            pass
        finally:
            proc.stdin.close()

    worker = threading.Thread(target=run, daemon=True)
    try:
        worker.start()
        worker.join(timeout)
        if not worker.is_alive():
            try:
                proc.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                pass
    finally:
        try:
            if proc.poll() is None or worker.is_alive():
                kill_tree(proc)
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)
            worker.join(1)
            proc.stdin.close()
            proc.stdout.close()
    require(passed.is_set(), 8)


def _remaining(deadline):
    seconds = deadline - time.monotonic()
    require(seconds > 0, 8, "MCP handshake timed out")
    return seconds


def _chunks(response, sock, deadline):
    size = 0
    while not response.isclosed():
        sock.settimeout(_remaining(deadline))
        # read() and readline() may wait for many more chunks on one timeout.
        chunk = response.read1(min(65536, LIMIT + 1 - size))
        _remaining(deadline)
        if not chunk:
            break
        size += len(chunk)
        require(size <= LIMIT, 8, "MCP response too large")
        yield chunk


def sse(chunks, number):
    fields = []
    pending = bytearray()
    previous_cr = False
    for chunk in chunks:
        if not chunk:
            continue
        # Dispatch bare CR immediately, even if the stream stays open. A following
        # LF is part of the same delimiter, including across a read boundary.
        if previous_cr:
            chunk = chunk.removeprefix(b"\n")
        previous_cr = chunk.endswith(b"\r")
        lines = chunk.replace(b"\r\n", b"\n").replace(b"\r", b"\n").split(b"\n")
        pending.extend(lines[0])
        if len(lines) == 1:
            continue
        lines[0] = bytes(pending)
        pending = bytearray(lines.pop())
        for line in lines:
            if line.startswith(b"data:"):
                fields.append(line[5:].removeprefix(b" "))
            elif not line and fields:
                payload = b"\n".join(fields).strip()
                fields.clear()
                if not payload:
                    continue
                reply = json.loads(payload)
                if _matches_id(reply, number):
                    return reply
    raise ValueError


def streamable_http(server, env, timeout):
    url = urlsplit(server["url"])
    client = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
    endpoint = (url.path or "/") + ("?" + url.query if url.query else "")
    headers = {**server.get("static_headers", {}), "Content-Type": "application/json",
               "Accept": "application/json, text/event-stream"}
    if "bearer_token_env_var" in server:
        headers["Authorization"] = "Bearer " + env[server["bearer_token_env_var"]]
    deadline = time.monotonic() + timeout

    def send(msg, version):
        conn = client(url.hostname, url.port, timeout=_remaining(deadline))
        if msg["method"] != "initialize":
            headers["MCP-Protocol-Version"] = version
        try:
            conn.connect()
            sock = conn.sock  # getresponse may detach this for Connection: close
            sock.settimeout(_remaining(deadline))
            conn.request("POST", endpoint, body=json.dumps(msg).encode(), headers=headers)
            sock.settimeout(_remaining(deadline))
            with conn.getresponse() as response:
                _remaining(deadline)
                require(200 <= response.status < 300, 8)
                if msg["method"] == "initialize" and response.getheader("Mcp-Session-Id"):
                    headers["Mcp-Session-Id"] = response.getheader("Mcp-Session-Id")
                if "id" not in msg:
                    return
                chunks = _chunks(response, sock, deadline)
                if response.headers.get_content_type() == "text/event-stream":
                    return sse(chunks, msg["id"])
                require(response.headers.get_content_type() == "application/json", 8)
                return json.loads(b"".join(chunks))
        finally:
            conn.close()

    exchange(send, server.get("smoke_expect_tool"))
    _remaining(deadline)


def check(server, env, cwd, timeout):
    try:
        if server["transport"] != "stdio":
            streamable_http(server, env, timeout)
        elif cwd is None:
            with tempfile.TemporaryDirectory(prefix="shub-smoke-") as empty:
                stdio(server, env, Path(empty), timeout)
        else:
            stdio(server, env, cwd, timeout)
    except Exception:
        raise HubError(8, "MCP handshake or expected tool check failed") from None
