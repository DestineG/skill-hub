"""Local test repositories and an isolated host sandbox shared by both suites."""

import contextlib
import hashlib
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from skill_hub import cli
from skill_hub.paths import Paths, resolve_command

STDIO = '''import json, sys
ready = False
for line in sys.stdin:
    msg = json.loads(line)
    if msg["method"] == "initialize":
        assert msg["params"]["protocolVersion"] == "2025-11-25"
        result = {"protocolVersion": "2025-11-25"}
    elif msg["method"] == "notifications/initialized":
        assert "id" not in msg
        ready = True
        continue
    elif msg["method"] == "tools/list":
        assert ready
        result = {"tools": [{"name": "ping"}]}
    else:
        raise RuntimeError
    print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}), flush=True)
'''

MANIFEST = '''schema_version = 1
name = "demo"
version = "1"
description = "Local test"
[build]
steps = [["${PYTHON}", "build.py"]]
artifacts = ["dist/server.py"]
[[skills]]
name = "demo-skill"
path = "skills/demo-skill"
[[mcp_servers]]
name = "echo"
transport = "stdio"
command = "${PYTHON}"
args = ["${INSTALL_DIR}/dist/server.py"]
static_env = { MODE = "safe" }
env_vars = ["TEMP"]
smoke_expect_tool = "ping"
'''

HTTP = MANIFEST[:MANIFEST.index("[build]")] + MANIFEST[MANIFEST.index("[[skills]]"):MANIFEST.index("transport")] + '''transport = "http"
url = "http://127.0.0.1:18765/mcp"
smoke_expect_tool = "ping"
static_headers = { X-Mode = "test" }
'''

CLAUDE = '''import json, os, sys
from pathlib import Path
home = Path(os.environ["HOME"])
assert str(home) == os.environ["SHUB_FAKE_HOME"]
path = Path(os.environ.get("CLAUDE_CONFIG_DIR", home)) / ".claude.json"
path.parent.mkdir(parents=True, exist_ok=True)
data = json.loads(path.read_text("utf-8")) if path.exists() else {}
servers = data.setdefault("mcpServers", {})
assert sys.argv[1] == "mcp" and sys.argv[3:5] == ["-s", "user"]
key = sys.argv[5]
if sys.argv[2] == "add-json":
    assert key not in servers and sys.argv[6:] == ["-"]
    val = json.load(sys.stdin)
    assert val["type"] in ("http", "stdio")
    assert "TEMP" not in val.get("env", {})
    servers[key] = val
else:
    assert sys.argv[2] == "remove" and len(sys.argv) == 6
    del servers[key]
path.write_text(json.dumps(data), encoding="utf-8", newline="\\n")
'''


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def skill(path, name="demo", body="marker-one"):
    return write(path / "SKILL.md", f"---\nname: {name}\ndescription: Local test\n---\n{body}\n")


def bundle(path, manifest=MANIFEST):
    skill(path / "skills/demo-skill", "demo-skill")
    write(path / "skill-bundle.toml", manifest)
    write(path / "build.py", 'from pathlib import Path\nPath("dist").mkdir(exist_ok=True)\n'
          f'Path("dist/server.py").write_text({STDIO!r}, encoding="utf-8", newline="\\n")\n')


def publish(repo, *, gitlinks=None, symlinks=()):
    """Build a loose Git object database without running git commit or touching a user index."""
    dot = repo / ".git"
    if not dot.exists():
        subprocess.run([resolve_command("git"), "init", "--object-format=sha1", "-q", "-b", "main", str(repo)],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def put(kind, data):
        obj = f"{kind} {len(data)}\0".encode() + data
        oid = hashlib.sha1(obj).hexdigest()
        path = dot / "objects" / oid[:2] / oid[2:]
        if not path.exists():
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(zlib.compress(obj))
        return oid

    def tree(folder):
        data = b""
        for p in sorted(folder.iterdir(), key=lambda p: p.name + ("/" if p.is_dir() else "")):
            if p.name == ".git":
                continue
            if gitlinks and p in gitlinks:
                mode, oid = "160000", gitlinks[p]
            elif p in symlinks:
                mode, oid = "120000", put("blob", p.read_bytes())
            else:
                mode, oid = ("40000", tree(p)) if p.is_dir() else ("100644", put("blob", p.read_bytes()))
            data += f"{mode} {p.name}\0".encode() + bytes.fromhex(oid)
        return put("tree", data)

    ref = dot / "refs/heads/main"
    parent = f"parent {ref.read_text().strip()}\n" if ref.exists() else ""
    user = "Test <test@example.invalid> 1700000000 +0000"
    oid = put("commit", f"tree {tree(repo)}\n{parent}author {user}\ncommitter {user}\n\ntest\n".encode())
    write(ref, oid + "\n")
    return oid


class Sandbox(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="sh-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo = self.root / "repo"
        self.user = self.root / "user"
        self.user.mkdir()
        self.hub = self.root / "hub"
        self.cat = self.root / "catalog.toml"
        self.paths = Paths(self.user, self.hub, self.cat)
        self.flags = ["--json", "--catalog", str(self.cat), "--user-home", str(self.user),
                      "--hub-home", str(self.hub)]
        self.environment = patch.dict(os.environ, HOME=str(self.user), USERPROFILE=str(self.user),
                                      TEMP=str(self.root), TMP=str(self.root), SKILL_HUB_HOME=str(self.hub),
                                      GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                                      SHUB_FAKE_HOME=str(self.user), PYTHONDONTWRITEBYTECODE="1",
                                      PYTHONPATH=str(ROOT / "src"), PYTHONUTF8="1")
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.catalog()

    def fake_claude(self):
        folder = self.root / "bin"
        script = write(folder / "fake.py", CLAUDE)
        if os.name == "nt":
            write(folder / "claude.cmd", f'@"{sys.executable}" -B "{script}" %*\n')
        else:
            p = write(folder / "claude", f'#!/bin/sh\nexec "{sys.executable}" -B "{script}" "$@"\n')
            p.chmod(p.stat().st_mode | stat.S_IXUSR)
        os.environ["PATH"] = str(folder) + os.pathsep + os.environ["PATH"]

    def catalog(self, kind="skill", sha=None, extra="", source="", trust=None):
        trust = trust or ("third_party" if sha else "own")
        selector = f'commit = "{sha}"' if sha else 'ref = "main"'
        write(self.cat, f'''schema_version = 1
[defaults]
hosts = ["agy", "claude", "codex"]
[capabilities.demo]
type = "{kind}"
trust = "{trust}"
description = "Demo"
tags = ["local"]
default_bootstrap = true
{extra}
[capabilities.demo.source]
kind = "git"
url = "{self.repo.as_uri()}"
{selector}
{source}
''')

    def invoke(self, *args, code=0, last=False):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            actual = cli.main([*args, *self.flags] if last else [*self.flags, *args])
        self.assertEqual(err.getvalue(), "")
        doc = json.loads(out.getvalue())
        self.assertEqual(set(doc), {"schema_version", "command", "ok", "results", "errors"})
        self.assertEqual(doc["schema_version"], 1)
        self.assertEqual(actual, code, (args, doc))
        self.assertEqual(doc["ok"], code == 0)
        return doc

    def data(self):
        return json.loads(self.paths.ledger.read_text("utf-8"))

    def binding(self, host="agy"):
        return self.data()["units"]["demo"]["hosts"][host]

    def install(self, hosts="agy", *args, **kw):
        return self.invoke("install", "demo", "--to", hosts, *args, **kw)

    def dev(self, hosts="agy", *args, **kw):
        return self.install(hosts, "--dev", str(self.repo), *args, **kw)
