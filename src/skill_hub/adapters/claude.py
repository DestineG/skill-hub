"""Only the Claude CLI can change MCP registrations. Never journal its config."""

import json
import re
import subprocess

from .base import Adapter, entry_hash
from .. import fs_ops
from ..models import HubError, require
from ..paths import resolve_command


def executable():
    path = resolve_command("claude")
    require(path, 7, "Claude CLI missing")
    return path


def invoke(paths, name, entry, *, on_mutation=fs_ops.untracked):
    if entry is not None:
        args = ["add-json", "-s", "user", name, "-"]
        payload = json.dumps(entry).encode()
    else:
        args, payload = ["remove", "-s", "user", name], b""
    program = executable()
    env = paths.env()
    try:
        on_mutation()
        subprocess.run([program, "mcp", *args], input=payload, check=True, timeout=30,
                       env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        raise HubError(7, "Claude MCP CLI failed") from None


FIELDS = {"type", "command", "args", "url"}
_STRING = re.compile(rb'"(?:[^"\\\x00-\x1f]|\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4}))*"')
_ATOM = re.compile(rb'true|false|null|-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?')
_SPACE = re.compile(rb"[ \n\r\t]*")


class _Reader:
    """Scan JSON syntax without decoding skipped strings, numbers or subtrees.

    Only an owned ID selects an entry. Only the keys of its env object are
    decoded. In particular no general-purpose JSON object for Claude exists.
    """
    def __init__(self, raw, owned):
        self.raw = raw
        self.pos = 0
        self.owned = owned

    def take(self, char):
        self.pos = _SPACE.match(self.raw, self.pos).end()
        if self.raw.startswith(char, self.pos):
            self.pos += 1
            return True
        return False

    def string(self, decode):
        match = _STRING.match(self.raw, self.pos)
        if not match:
            raise ValueError
        self.pos = match.end()
        if decode:
            return json.loads(match[0])

    def select(self, scope, key):
        if scope == "root" and key == "mcpServers":
            return "servers"
        if scope == "servers" and key in self.owned:
            return "entry"
        if scope == "entry":
            if key == "env":
                return "env"
            if key in FIELDS:
                return "args" if key == "args" else "text"
        return None

    def value(self, scope=None):
        if self.take(b"{"):
            if scope in ("text", "args"):
                scope = None
            result = {} if scope else None
            if not self.take(b"}"):
                while True:
                    self.pos = _SPACE.match(self.raw, self.pos).end()
                    key = self.string(bool(scope))
                    if not self.take(b":"):
                        raise ValueError
                    child = self.select(scope, key)
                    value = self.value(child)
                    if child or scope in ("servers", "env"):
                        if key in result:
                            raise ValueError
                        result[key] = value
                    if self.take(b"}"):
                        break
                    if not self.take(b","):
                        raise ValueError
            return result
        if self.take(b"["):
            result = [] if scope == "args" else None
            if not self.take(b"]"):
                while True:
                    if result is None:
                        self.value()
                    else:
                        result.append(self.value("text"))
                    if self.take(b"]"):
                        break
                    if not self.take(b","):
                        raise ValueError
            return result
        if self.raw.startswith(b'"', self.pos):
            return self.string(scope == "text")
        match = _ATOM.match(self.raw, self.pos)
        if not match:
            raise ValueError
        self.pos = match.end()

    def servers(self):
        root = self.value("root")
        if not isinstance(root, dict) or _SPACE.match(self.raw, self.pos).end() != len(self.raw):
            raise ValueError
        result = root.get("mcpServers", {})
        if not isinstance(result, dict):
            raise ValueError
        return result


class Claude(Adapter):
    @staticmethod
    def fingerprint(entry):
        if not isinstance(entry, dict):
            return None
        public = {key: entry[key] for key in FIELDS if key in entry}
        if "env" in entry:
            if not isinstance(entry["env"], dict):
                return None
            public["env"] = sorted(entry["env"])
        return entry_hash(public)

    def signatures(self, owned=()):
        raw = self.read("claude")
        try:
            entries = _Reader(raw, owned).servers() if raw and raw.strip() else {}
        except (ValueError, RecursionError):
            raise HubError(7, "Invalid Claude configuration") from None
        result = {k: self.fingerprint(v) if k in owned else None for k, v in entries.items()}
        for name, signature in self.view.claude.items():
            if signature is None:
                result.pop(name, None)
            else:
                result[name] = signature
        return result

    def servers(self, plan, new):
        old, added = self.entries(self.old), self.entries(new)
        if new:
            plan.baseline["mode"] = "read_only_cli_managed"
        elif not self.active.keys() - {self.unit}:
            plan.baseline.clear()
        if not old and not added:
            return
        signatures = self.signatures(old)
        for name, entry in old.items():
            require(signatures.get(name) == self.fingerprint(entry),
                    4, f"Managed Claude mcpServers.{name} missing or changed")
        require(not (signatures.keys() - old.keys()) & added.keys(), 3, "Occupied Claude MCP name")
        executable()
        for add, entries in [(False, old), (True, added)]:
            for name, entry in entries.items():
                if old.get(name) != added.get(name):
                    plan.actions.append(dict(op="claude", name=name, entry=entry, add=add))
