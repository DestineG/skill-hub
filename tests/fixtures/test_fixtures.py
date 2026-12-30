#!/usr/bin/env python3
"""Standalone self-tests for all skill-hub test fixtures (pure Python 3.11+ stdlib)."""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import tomllib
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

FIXTURES_DIR = Path(__file__).resolve().parent

UNIT_ID_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
SKILL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
WINDOWS_RESERVED = {
    "con",
    "prn",
    "aux",
    "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}

CATALOG_TOP_KEYS = {"schema_version", "defaults", "capabilities"}
CATALOG_CAP_KEYS = {
    "type",
    "trust",
    "description",
    "tags",
    "default_bootstrap",
    "hosts",
    "requires_cli",
    "source",
}
CATALOG_SOURCE_KEYS = {"kind", "url", "ref", "commit", "subpath", "skill_name", "manifest"}

BUNDLE_TOP_KEYS = {
    "schema_version",
    "name",
    "version",
    "description",
    "requires",
    "build",
    "skills",
    "mcp_servers",
}
BUNDLE_BUILD_KEYS = {"workdir", "timeout_sec", "venv", "steps", "artifacts"}
BUNDLE_SKILL_KEYS = {"name", "path"}
BUNDLE_MCP_STDIO_KEYS = {
    "name",
    "transport",
    "command",
    "args",
    "env_vars",
    "static_env",
    "smoke_expect_tool",
}
BUNDLE_MCP_HTTP_KEYS = {
    "name",
    "transport",
    "url",
    "bearer_token_env_var",
    "static_headers",
    "smoke_expect_tool",
}


def parse_frontmatter(skill_md: Path) -> tuple[dict[str, str], str]:
    raw = skill_md.read_text(encoding="utf-8")
    lines = raw.split("\n")
    if len(lines) < 3 or lines[0] != "---":
        raise AssertionError(f"{skill_md}: missing opening YAML frontmatter delimiter")
    end_idx = None
    for idx in range(1, len(lines)):
        if lines[idx] == "---":
            end_idx = idx
            break
    if end_idx is None:
        raise AssertionError(f"{skill_md}: missing closing YAML frontmatter delimiter")
    meta: dict[str, str] = {}
    for line in lines[1:end_idx]:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if ":" not in line:
            raise AssertionError(f"{skill_md}: invalid frontmatter line: {line!r}")
        key, raw_val = line.split(":", 1)
        val = raw_val.strip()
        # Enforce strict YAML scalar safety: unquoted values MUST NOT contain ': '.
        is_quoted = (
            (len(val) >= 2 and val.startswith('"') and val.endswith('"'))
            or (len(val) >= 2 and val.startswith("'") and val.endswith("'"))
        )
        if not is_quoted and ": " in val:
            raise AssertionError(
                f"{skill_md}: unquoted YAML scalar contains ': ' in {key.strip()!r}: {val!r}"
            )
        meta[key.strip()] = val[1:-1] if is_quoted else val
    body = "\n".join(lines[end_idx + 1 :])
    return meta, body


def expand_placeholders(value: str, install_dir: Path) -> str:
    replacements = {
        "${PYTHON}": sys.executable,
        "${INSTALL_DIR}": str(install_dir),
    }
    out = value
    for token, actual in replacements.items():
        out = out.replace(token, actual)
    if "${" in out:
        raise AssertionError(f"Unresolved placeholder in manifest value: {out!r}")
    return out


def resolve_inside(root: Path, rel_path: str) -> Path:
    if not rel_path or rel_path.startswith(("/", "\\")) or ".." in Path(rel_path).parts:
        raise AssertionError(f"Unsafe relative path in manifest: {rel_path!r}")
    resolved_root = root.resolve()
    target = (resolved_root / rel_path).resolve()
    if not target.is_relative_to(resolved_root):
        raise AssertionError(f"Manifest path escapes install_dir: {rel_path!r}")
    return target


def execute_manifest_build(bundle_dir: Path, manifest: dict[str, Any]) -> list[Path]:
    build = manifest.get("build")
    if not build:
        return []
    workdir = resolve_inside(bundle_dir, build.get("workdir", "."))
    timeout_sec = int(build.get("timeout_sec", 120))
    for step in build.get("steps", []):
        cmd = [expand_placeholders(arg, bundle_dir) for arg in step]
        proc = subprocess.run(
            cmd,
            cwd=workdir,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
        if proc.returncode != 0:
            raise AssertionError(
                f"Manifest build step {cmd!r} failed (rc={proc.returncode}): {proc.stderr}"
            )
    artifacts: list[Path] = []
    for rel_artifact in build.get("artifacts", []):
        artifact_path = resolve_inside(bundle_dir, rel_artifact)
        if not artifact_path.is_file():
            raise AssertionError(f"Declared build artifact missing after build: {rel_artifact!r}")
        artifacts.append(artifact_path)
    return artifacts


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def readline_with_timeout(stream: Any, timeout: float = 5.0) -> bytes:
    """Read one line from a subprocess pipe without ever blocking indefinitely."""
    result: list[bytes] = []
    errors: list[BaseException] = []

    def _read() -> None:
        try:
            result.append(stream.readline())
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    thread = threading.Thread(target=_read, daemon=True)
    thread.start()
    thread.join(timeout=timeout)
    if thread.is_alive():
        raise TimeoutError(f"Timed out after {timeout:.1f}s waiting for subprocess stdout line")
    if errors:
        raise errors[0]
    return result[0] if result else b""


def http_post_mcp(
    url: str,
    payload: dict[str, Any],
    *,
    accept: str = "application/json, text/event-stream",
    session_id: str | None = None,
    extra_headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    headers = {
        "Content-Type": "application/json",
        "Accept": accept,
    }
    if session_id:
        headers["Mcp-Session-Id"] = session_id
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, {k.lower(): v for k, v in exc.headers.items()}, exc.read()


class FixtureIntegrityTests(unittest.TestCase):
    def test_all_fixture_files_utf8_no_bom_lf(self) -> None:
        files = [
            p
            for p in FIXTURES_DIR.rglob("*")
            if p.is_file() and "__pycache__" not in p.parts and ".git" not in p.parts
        ]
        self.assertGreaterEqual(len(files), 8)
        for path in files:
            data = path.read_bytes()
            self.assertFalse(data.startswith(b"\xef\xbb\xbf"), f"BOM found in {path}")
            self.assertNotIn(b"\r", data, f"CRLF/CR found in {path}")
            data.decode("utf-8")

    def test_skill_frontmatter_validity(self) -> None:
        cases = [
            (
                FIXTURES_DIR / "fixture-skill" / "SKILL.md",
                "fixture-skill",
                "FIXTURE_SKILL_MARKER_V1",
                200,
            ),
            (
                FIXTURES_DIR / "fixture-stdio-bundle" / "skills" / "fixture-stdio" / "SKILL.md",
                "fixture-stdio",
                "FIXTURE_STDIO_PING_OK",
                200,
            ),
            (
                FIXTURES_DIR / "fixture-http-bundle" / "skills" / "fixture-http" / "SKILL.md",
                "fixture-http",
                "FIXTURE_HTTP_PING_OK",
                200,
            ),
            (
                FIXTURES_DIR.parent.parent / "skills" / "skill-hub" / "SKILL.md",
                "skill-hub",
                "skill-hub",
                250,
            ),
        ]
        for skill_md, expected_name, expected_marker, max_desc_len in cases:
            self.assertTrue(skill_md.is_file(), f"Missing {skill_md}")
            meta, body = parse_frontmatter(skill_md)
            self.assertEqual(meta.get("name"), expected_name)
            self.assertRegex(meta["name"], SKILL_NAME_RE)
            desc = meta.get("description", "")
            self.assertTrue(desc, f"Empty description in {skill_md}")
            self.assertLessEqual(
                len(desc), max_desc_len, f"Description > {max_desc_len} chars in {skill_md}"
            )
            self.assertIn(expected_marker, body)

    def test_catalog_and_bundle_manifests_match_schema(self) -> None:
        catalog_path = FIXTURES_DIR / "test-catalog.toml"
        catalog = tomllib.loads(catalog_path.read_text(encoding="utf-8"))
        self.assertEqual(catalog["schema_version"], 1)
        self.assertTrue(set(catalog.keys()).issubset(CATALOG_TOP_KEYS))
        self.assertEqual(catalog["defaults"]["hosts"], ["agy", "claude", "codex"])

        caps = catalog["capabilities"]
        self.assertEqual(
            set(caps.keys()),
            {"fixture-skill", "fixture-stdio-bundle", "fixture-http-bundle"},
        )
        for cap_id, cap in caps.items():
            self.assertRegex(cap_id, UNIT_ID_RE)
            self.assertNotIn(cap_id, WINDOWS_RESERVED)
            self.assertTrue(set(cap.keys()).issubset(CATALOG_CAP_KEYS))
            self.assertIn(cap["type"], ("skill", "bundle"))
            self.assertEqual(cap["trust"], "own")
            src = cap["source"]
            self.assertTrue(set(src.keys()).issubset(CATALOG_SOURCE_KEYS))
            self.assertEqual(src["kind"], "git")
            self.assertTrue(src["url"].startswith("file://"))
            self.assertIn("ref", src)
            self.assertNotIn("commit", src)

        for bundle_id, expected_transport in (
            ("fixture-stdio-bundle", "stdio"),
            ("fixture-http-bundle", "http"),
        ):
            manifest_path = FIXTURES_DIR / bundle_id / "skill-bundle.toml"
            manifest = tomllib.loads(manifest_path.read_text(encoding="utf-8"))
            self.assertEqual(manifest["schema_version"], 1)
            self.assertEqual(manifest["name"], bundle_id)
            self.assertTrue(set(manifest.keys()).issubset(BUNDLE_TOP_KEYS))
            if "build" in manifest:
                self.assertTrue(set(manifest["build"].keys()).issubset(BUNDLE_BUILD_KEYS))
            self.assertGreaterEqual(len(manifest["skills"]), 1)
            for skill in manifest["skills"]:
                self.assertTrue(set(skill.keys()).issubset(BUNDLE_SKILL_KEYS))
                self.assertRegex(skill["name"], SKILL_NAME_RE)
                skill_dir = FIXTURES_DIR / bundle_id / skill["path"]
                self.assertTrue((skill_dir / "SKILL.md").is_file())
            self.assertGreaterEqual(len(manifest["mcp_servers"]), 1)
            for srv in manifest["mcp_servers"]:
                self.assertRegex(srv["name"], UNIT_ID_RE)
                self.assertEqual(srv["transport"], expected_transport)
                allowed = (
                    BUNDLE_MCP_STDIO_KEYS
                    if expected_transport == "stdio"
                    else BUNDLE_MCP_HTTP_KEYS
                )
                self.assertTrue(set(srv.keys()).issubset(allowed))


class StdioBundleFixtureTests(unittest.TestCase):
    def test_manifest_driven_build_and_stdio_mcp_handshake_and_ping(self) -> None:
        src_bundle = FIXTURES_DIR / "fixture-stdio-bundle"
        manifest = tomllib.loads((src_bundle / "skill-bundle.toml").read_text(encoding="utf-8"))
        self.assertIn("build", manifest)
        for rel_artifact in manifest["build"]["artifacts"]:
            self.assertFalse(
                (src_bundle / rel_artifact).exists(),
                f"{rel_artifact} must be generated by [build], not pre-committed",
            )

        with tempfile.TemporaryDirectory() as tmp:
            work_bundle = Path(tmp) / "fixture-stdio-bundle"
            shutil.copytree(src_bundle, work_bundle)

            # Execute [build].steps and verify [build].artifacts directly from skill-bundle.toml.
            work_manifest = tomllib.loads(
                (work_bundle / "skill-bundle.toml").read_text(encoding="utf-8")
            )
            artifacts = execute_manifest_build(work_bundle, work_manifest)
            self.assertGreaterEqual(len(artifacts), 1)
            for artifact in artifacts:
                generated_bytes = artifact.read_bytes()
                self.assertFalse(generated_bytes.startswith(b"\xef\xbb\xbf"))
                self.assertNotIn(b"\r", generated_bytes)

            # Launch MCP server strictly via manifest's command + args + smoke_expect_tool.
            server_spec = work_manifest["mcp_servers"][0]
            self.assertEqual(server_spec["transport"], "stdio")
            launch_cmd = [
                expand_placeholders(server_spec["command"], work_bundle),
                *[expand_placeholders(arg, work_bundle) for arg in server_spec["args"]],
            ]
            expected_tool = server_spec["smoke_expect_tool"]

            call_log = Path(tmp) / "stdio-calls.jsonl"
            env = os.environ.copy()
            env["SHUB_TEST_CALL_LOG"] = str(call_log)

            for proto in ("2025-11-25", "2025-03-26"):
                with subprocess.Popen(
                    launch_cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    env=env,
                ) as proc:
                    assert proc.stdin is not None and proc.stdout is not None
                    try:
                        def rpc(
                            obj: dict[str, Any], expect_reply: bool = True
                        ) -> dict[str, Any] | None:
                            assert proc.stdin is not None and proc.stdout is not None
                            raw = (json.dumps(obj) + "\n").encode("utf-8")
                            proc.stdin.write(raw)
                            proc.stdin.flush()
                            if not expect_reply:
                                return None
                            line = readline_with_timeout(proc.stdout, timeout=5.0)
                            self.assertTrue(line, "Unexpected EOF from stdio server")
                            self.assertTrue(line.endswith(b"\n"))
                            self.assertNotIn(b"\r", line)
                            return json.loads(line.decode("utf-8"))

                        init_resp = rpc(
                            {
                                "jsonrpc": "2.0",
                                "id": 1,
                                "method": "initialize",
                                "params": {
                                    "protocolVersion": proto,
                                    "capabilities": {},
                                    "clientInfo": {"name": "fixture-test", "version": "1.0"},
                                },
                            }
                        )
                        assert init_resp is not None
                        self.assertEqual(init_resp["id"], 1)
                        self.assertEqual(init_resp["result"]["protocolVersion"], proto)

                        # Notification produces no response; next reply must be id=2.
                        rpc(
                            {"jsonrpc": "2.0", "method": "notifications/initialized"},
                            expect_reply=False,
                        )

                        list_resp = rpc(
                            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
                        )
                        assert list_resp is not None
                        self.assertEqual(list_resp["id"], 2)
                        tool_names = [t["name"] for t in list_resp["result"]["tools"]]
                        self.assertIn(expected_tool, tool_names)

                        call_resp = rpc(
                            {
                                "jsonrpc": "2.0",
                                "id": 3,
                                "method": "tools/call",
                                "params": {
                                    "name": expected_tool,
                                    "arguments": {"message": "SENSITIVE_DUMMY_SECRET_DO_NOT_LOG"},
                                },
                            }
                        )
                        assert call_resp is not None
                        self.assertEqual(call_resp["id"], 3)
                        self.assertFalse(call_resp["result"]["isError"])
                        payload = json.loads(call_resp["result"]["content"][0]["text"])
                        self.assertEqual(
                            payload,
                            {"status": "ok", "marker": "FIXTURE_STDIO_PING_OK"},
                        )

                        proc.stdin.close()
                        rc = proc.wait(timeout=5)
                        self.assertEqual(rc, 0)
                    finally:
                        if proc.poll() is None:
                            proc.kill()
                            proc.wait(timeout=5)

            log_lines = call_log.read_text(encoding="utf-8").strip().splitlines()
            self.assertEqual(len(log_lines), 2)
            for line in log_lines:
                self.assertNotIn("SENSITIVE_DUMMY_SECRET_DO_NOT_LOG", line)
                entry = json.loads(line)
                self.assertEqual(entry["transport"], "stdio")
                self.assertEqual(entry["tool"], expected_tool)
                self.assertEqual(entry["marker"], "FIXTURE_STDIO_PING_OK")


class HttpBundleFixtureTests(unittest.TestCase):
    def test_manifest_driven_http_mcp_json_and_sse_handshake_and_ping(self) -> None:
        src_bundle = FIXTURES_DIR / "fixture-http-bundle"
        manifest = tomllib.loads((src_bundle / "skill-bundle.toml").read_text(encoding="utf-8"))
        server_spec = manifest["mcp_servers"][0]
        self.assertEqual(server_spec["transport"], "http")
        expected_tool = server_spec["smoke_expect_tool"]

        parsed_url = urllib.parse.urlsplit(server_spec["url"])
        self.assertEqual(parsed_url.scheme, "http")
        self.assertEqual(parsed_url.hostname, "127.0.0.1")
        self.assertEqual(parsed_url.port, 18765)
        self.assertEqual(parsed_url.path, "/mcp")
        self.assertEqual(parsed_url.query, "")

        with tempfile.TemporaryDirectory() as tmp:
            work_bundle = Path(tmp) / "fixture-http-bundle"
            shutil.copytree(src_bundle, work_bundle)
            execute_manifest_build(work_bundle, manifest)

            server_py = work_bundle / "server.py"
            self.assertTrue(server_py.is_file())
            port = find_free_port()
            url = f"{parsed_url.scheme}://{parsed_url.hostname}:{port}{parsed_url.path}"

            call_log = Path(tmp) / "http-calls.jsonl"
            env = os.environ.copy()
            env["SHUB_TEST_CALL_LOG"] = str(call_log)
            with subprocess.Popen(
                [
                    sys.executable,
                    str(server_py),
                    "--host",
                    parsed_url.hostname,
                    "--port",
                    str(port),
                    "--path",
                    parsed_url.path,
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
            ) as proc:
                assert proc.stdout is not None
                try:
                    ready_line = (
                        readline_with_timeout(proc.stdout, timeout=5.0)
                        .decode("utf-8", errors="replace")
                        .strip()
                    )
                    self.assertTrue(
                        ready_line.startswith(f"READY {url}"),
                        f"Unexpected server startup line: {ready_line!r}",
                    )

                    # 1. JSON mode with protocol 2025-11-25
                    status, headers, body = http_post_mcp(
                        url,
                        {
                            "jsonrpc": "2.0",
                            "id": 1,
                            "method": "initialize",
                            "params": {
                                "protocolVersion": "2025-11-25",
                                "capabilities": {},
                                "clientInfo": {"name": "fixture-test", "version": "1.0"},
                            },
                        },
                    )
                    self.assertEqual(status, 200)
                    self.assertIn("application/json", headers.get("content-type", ""))
                    sid = headers.get("mcp-session-id")
                    self.assertTrue(sid, "Missing Mcp-Session-Id header")
                    init_json = json.loads(body.decode("utf-8"))
                    self.assertEqual(init_json["result"]["protocolVersion"], "2025-11-25")

                    status, headers, body = http_post_mcp(
                        url,
                        {"jsonrpc": "2.0", "method": "notifications/initialized"},
                        session_id=sid,
                    )
                    self.assertEqual(status, 202)
                    self.assertEqual(body, b"")
                    self.assertEqual(headers.get("mcp-session-id"), sid)

                    status, headers, body = http_post_mcp(
                        url,
                        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                        session_id=sid,
                    )
                    self.assertEqual(status, 200)
                    list_json = json.loads(body.decode("utf-8"))
                    self.assertIn(expected_tool, [t["name"] for t in list_json["result"]["tools"]])

                    status, headers, body = http_post_mcp(
                        url,
                        {
                            "jsonrpc": "2.0",
                            "id": 3,
                            "method": "tools/call",
                            "params": {
                                "name": expected_tool,
                                "arguments": {"message": "HTTP_SECRET_DO_NOT_LOG"},
                            },
                        },
                        session_id=sid,
                        extra_headers={"Authorization": "Bearer DUMMY_TOKEN_DO_NOT_LOG"},
                    )
                    self.assertEqual(status, 200)
                    call_json = json.loads(body.decode("utf-8"))
                    payload = json.loads(call_json["result"]["content"][0]["text"])
                    self.assertEqual(payload, {"status": "ok", "marker": "FIXTURE_HTTP_PING_OK"})

                    # 2. SSE mode with protocol 2025-03-26
                    status, headers, body = http_post_mcp(
                        url,
                        {
                            "jsonrpc": "2.0",
                            "id": 10,
                            "method": "initialize",
                            "params": {
                                "protocolVersion": "2025-03-26",
                                "capabilities": {},
                                "clientInfo": {"name": "fixture-sse-test", "version": "1.0"},
                            },
                        },
                        accept="text/event-stream",
                    )
                    self.assertEqual(status, 200)
                    self.assertIn("text/event-stream", headers.get("content-type", ""))
                    sse_sid = headers.get("mcp-session-id")
                    self.assertTrue(sse_sid)
                    sse_text = body.decode("utf-8")
                    self.assertIn("event: message\n", sse_text)
                    data_lines = [
                        line[len("data: ") :]
                        for line in sse_text.splitlines()
                        if line.startswith("data: ")
                    ]
                    self.assertEqual(len(data_lines), 1)
                    sse_init = json.loads(data_lines[0])
                    self.assertEqual(sse_init["result"]["protocolVersion"], "2025-03-26")

                    status, headers, body = http_post_mcp(
                        url,
                        {
                            "jsonrpc": "2.0",
                            "id": 11,
                            "method": "tools/call",
                            "params": {"name": expected_tool, "arguments": {}},
                        },
                        accept="text/event-stream",
                        session_id=sse_sid,
                    )
                    self.assertEqual(status, 200)
                    self.assertIn("text/event-stream", headers.get("content-type", ""))
                    sse_data = [
                        line[len("data: ") :]
                        for line in body.decode("utf-8").splitlines()
                        if line.startswith("data: ")
                    ]
                    sse_call = json.loads(sse_data[0])
                    sse_payload = json.loads(sse_call["result"]["content"][0]["text"])
                    self.assertEqual(
                        sse_payload, {"status": "ok", "marker": "FIXTURE_HTTP_PING_OK"}
                    )

                    # 3. Verify GET /mcp -> 405 and DELETE /mcp -> 204
                    get_req = urllib.request.Request(url, method="GET")
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        urllib.request.urlopen(get_req, timeout=5)
                    self.assertEqual(ctx.exception.code, 405)

                    del_req = urllib.request.Request(
                        url,
                        headers={"Mcp-Session-Id": sid},
                        method="DELETE",
                    )
                    with urllib.request.urlopen(del_req, timeout=5) as resp:
                        self.assertEqual(resp.status, 204)

                    # 4. Verify sanitized call log
                    log_lines = call_log.read_text(encoding="utf-8").strip().splitlines()
                    self.assertEqual(len(log_lines), 2)
                    for line in log_lines:
                        self.assertNotIn("HTTP_SECRET_DO_NOT_LOG", line)
                        self.assertNotIn("DUMMY_TOKEN_DO_NOT_LOG", line)
                        entry = json.loads(line)
                        self.assertEqual(entry["transport"], "http")
                        self.assertEqual(entry["tool"], expected_tool)
                        self.assertEqual(entry["marker"], "FIXTURE_HTTP_PING_OK")
                finally:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=5)

    def test_verbose_http_access_log_redacts_query_and_non_mcp_paths(self) -> None:
        """R4-W11 & R5-W06: --verbose stderr access logs MUST log only canonical route (/mcp or <non-mcp-path>)."""
        server_py = FIXTURES_DIR / "fixture-http-bundle" / "server.py"
        port = find_free_port()
        base_url = f"http://127.0.0.1:{port}"
        path_secret = "gh" + "p_PATH_SECRET_TOKEN_888"
        query_secret = "VERBOSE_SECRET_TOKEN_999"
        with subprocess.Popen(
            [sys.executable, "-B", str(server_py), "--port", str(port), "--verbose"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        ) as proc:
            assert proc.stdout is not None and proc.stderr is not None
            try:
                ready = readline_with_timeout(proc.stdout, timeout=5.0).decode("utf-8", errors="replace").strip()
                self.assertTrue(ready.startswith(f"READY {base_url}/mcp"), ready)

                status, _, _ = http_post_mcp(
                    f"{base_url}/mcp?token={query_secret}&api_key=LEAK_ME",
                    {"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {}},
                )
                self.assertEqual(status, 200)

                req_path_secret = urllib.request.Request(
                    f"{base_url}/secret/{path_secret}?secret=HEALTH_SECRET_777",
                    method="GET",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req_path_secret, timeout=5)
                self.assertEqual(ctx.exception.code, 404)

                with urllib.request.urlopen(f"{base_url}/healthz?secret=HEALTH_SECRET_777", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
                stderr_text = proc.stderr.read().decode("utf-8", errors="replace")

        self.assertIn('"POST /mcp"', stderr_text)
        self.assertIn('"GET <non-mcp-path>"', stderr_text)
        self.assertNotIn(query_secret, stderr_text)
        self.assertNotIn(path_secret, stderr_text)
        self.assertNotIn("/secret/", stderr_text)
        self.assertNotIn("LEAK_ME", stderr_text)
        self.assertNotIn("HEALTH_SECRET_777", stderr_text)
        self.assertNotIn("token=", stderr_text)
        self.assertNotIn("api_key=", stderr_text)
        self.assertNotIn("secret=", stderr_text)


class SubprocessTimeoutGuardTests(unittest.TestCase):
    def test_readline_with_timeout_unblocks_on_silent_subprocess(self) -> None:
        with subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(10)"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        ) as proc:
            assert proc.stdout is not None
            try:
                with self.assertRaises(TimeoutError):
                    readline_with_timeout(proc.stdout, timeout=0.2)
            finally:
                proc.kill()
                proc.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
