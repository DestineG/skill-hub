"""Shared projection, integrity and planning logic. Plans have no side effects."""

import copy
import json
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path

from .. import config, fs_ops
from ..fs_ops import digest
from ..models import HubError, require
from ..paths import inside


def entry_hash(entry):
    try:
        return digest(json.dumps(entry, sort_keys=True, separators=(",", ":"), allow_nan=False).encode())
    except (TypeError, ValueError):
        raise HubError(4, "Invalid managed entry") from None


@dataclass(frozen=True)
class _Number:
    """Host numbers are opaque. Never coerce even valid 1e400 to a float."""
    token: str


def _unique(pairs):
    require(len(pairs) == len(dict(pairs)), 7, "Duplicate host keys")
    return dict(pairs)


HOST_JSON = json.JSONDecoder(object_pairs_hook=_unique, parse_float=_Number, parse_int=_Number,
                             parse_constant=lambda _: require(False, 7, "Invalid JSON number"))


def json_file(raw):
    try:
        text = (raw or b"").decode("utf-8")
        return HOST_JSON.decode(text) if text.strip() else {}
    except (ValueError, UnicodeError):
        raise HubError(7, "Invalid host JSON") from None


def mapping(data, key):
    require(isinstance(data, dict) and isinstance(data.get(key, {}), dict),
            7, "Invalid host MCP configuration")
    return data.get(key, {})


def enabled(binding):
    return binding and binding["status"] == "enabled"


@dataclass
class RecoveryView:
    """Verified pre-transaction values used only for read-only revert checks."""
    files: dict = field(default_factory=dict)
    unavailable: set = field(default_factory=set)
    links: dict = field(default_factory=dict)
    claude: dict = field(default_factory=dict)


class ManagedEdits:
    """Edit only verified managed spans. External bytes stay in the host file."""

    def __init__(self, kind, raw):
        self.raw = raw
        self.text = (raw or b"").decode("utf-8")
        self.record = dict(kind=kind, existed_before=raw is not None,
                           existed_empty=raw is not None and not self.text.strip(), edits=[])
        if not self.text.strip():
            self.replace(0, len(self.text), "")

    def replace(self, start, end, replacement):
        old = self.text[start:end]
        if old != replacement:
            self.record["edits"].append([start, len(replacement), old])
            self.text = self.text[:start] + replacement + self.text[end:]

    @staticmethod
    def restore(raw, journal):
        text = (raw or b"").decode("utf-8")
        record = json.loads(journal)
        for start, length, old in reversed(record["edits"]):
            require(0 <= start <= start + length <= len(text), 9, "Invalid managed edit")
            text = text[:start] + old + text[start + length:]
        return text.encode("utf-8") if record["existed_before"] else None


@dataclass
class Plan:
    baseline: dict
    actions: list = field(default_factory=list)
    files: dict = field(default_factory=dict)
    created_dirs: list = field(default_factory=list)
    prune_dirs: list = field(default_factory=list)
    mutation_started: bool = False

    def start_mutation(self):
        self.mutation_started = True

    def origin(self, key, raw):
        empty = raw is not None and not raw.decode("utf-8").strip()
        return self.baseline.setdefault(key, dict(existed_before=raw is not None, existed_empty=empty))

    def write(self, key, edits, empty, active):
        delete = False
        if not active:
            origin = self.baseline.pop(key)
            if empty and (not origin["existed_before"] or origin["existed_empty"]):
                edits.replace(0, len(edits.text), "")
                delete = not origin["existed_before"]
        updated = None if delete else edits.text.encode("utf-8")
        if updated != edits.raw:
            journal = json.dumps(edits.record, allow_nan=False).encode() if edits.raw is not None else None
            self.actions.append(dict(op="file", key=key, before=digest(edits.raw),
                                     after=digest(updated), journal_sha256=digest(journal),
                                     existed_empty=edits.record["existed_empty"]))
            self.files[key] = (journal, updated)


class Adapter:
    fingerprint = staticmethod(entry_hash)

    def __init__(self, paths, state, unit, host, view=None):
        self.paths = paths
        self.unit = unit
        self.host = host
        self.view = view or RecoveryView()
        self.baseline = state["host_baselines"].get(host, {})
        self.active = {name: info["hosts"][host] for name, info in state["units"].items()
                       if enabled(info["hosts"].get(host))}
        self.old = self.active.get(unit)
        self.skills = paths.skills(host)

    def read(self, key):
        if key in self.view.files:
            return self.view.files[key]
        path = self.paths.config(key)
        fs_ops.plain(self.paths.user, path)
        return fs_ops.read_bytes(path)

    def render(self, server):
        http = server["transport"] == "http"
        if http:
            if "bearer_token_env_var" in server:
                require(self.host == "codex", 5, "Host cannot safely forward bearer credentials")
            entry = {"serverUrl" if self.host == "agy" else "url": server["url"]}
            if server.get("static_headers"):
                key = "http_headers" if self.host == "codex" else "headers"
                entry[key] = server["static_headers"]
            if "bearer_token_env_var" in server:
                entry["bearer_token_env_var"] = server["bearer_token_env_var"]
        else:
            entry = {"command": server["command"], "args": server["args"]}
            if server.get("static_env"):
                entry["env"] = server["static_env"]
            if self.host == "codex" and server.get("env_vars"):
                entry["env_vars"] = server["env_vars"]
        if self.host == "agy":
            entry["disabled"] = False
        elif self.host == "claude":
            entry["type"] = server["transport"]
        else:
            entry["enabled"] = True
        return entry

    def entries(self, binding):
        if not binding:
            return {}
        result = {s["id"]: self.render(s) for s in binding["spec_snapshot"]["mcp_servers"]}
        signatures = {s["id"]: s.get("entry_sha256") for s in binding["mcp_servers"]}
        for name, entry in result.items():
            require(self.fingerprint(entry) == signatures.get(name),
                    4, f"MCP snapshot fingerprint changed for {name}")
        require(result.keys() == signatures.keys(), 4, "MCP snapshot IDs changed")
        return result

    def bind(self, directory, revision, sha, spec, source):
        links = [dict(name=s["name"], link_path=(self.skills / s["name"]).as_posix(),
                      target_path=inside(directory, s["path"]).resolve().as_posix())
                 for s in spec["skills"]]
        servers = [dict(id=s["id"], transport=s["transport"], entry_sha256=self.fingerprint(self.render(s)))
                   for s in spec["mcp_servers"]]
        return dict(status="enabled", rev_id=revision, install_dir=directory.as_posix(),
                    resolved_commit=sha, source=source, spec_snapshot=spec, skills=links,
                    mcp_servers=servers)

    def shadows(self):
        if self.host == "codex":
            return [self.paths.user / ".agents/skills"]
        return []

    def check_link(self, item):
        root = self.paths.hub if self.host == "agy" else self.paths.user
        fs_ops.plain(root, self.skills)
        path = self.skills / item["name"]
        matches = (self.view.links[path] == Path(item["target_path"]) if path in self.view.links
                   else fs_ops.matches(path, item["target_path"]))
        require(path == Path(item["link_path"]) and matches,
                4, f"Managed skill link missing or changed at {path.as_posix()}")

    def revert_checks(self):
        """Independently inspect each target. Never apply a partial plan."""
        if self.old:
            for skill in self.old["skills"]:
                yield partial(self.check_link, skill)
            if "skills_json" not in self.view.unavailable:
                yield partial(self.registry, Plan(copy.deepcopy(self.baseline)), None)
            server_file = {"agy": "mcp_config", "codex": "config_toml", "claude": "claude"}
            if server_file[self.host] not in self.view.unavailable:
                yield partial(self.servers, Plan(copy.deepcopy(self.baseline)), None)

    def check_mounts(self, *, detached=False):
        if self.old:
            for skill in self.old["skills"]:
                self.check_link(skill)

    def check_links(self, new):
        old_links = {s["name"] for s in self.old["skills"]} if self.old else set()
        root = self.paths.hub if self.host == "agy" else self.paths.user
        fs_ops.plain(root, self.skills)
        shadows = self.shadows()
        for item in new["skills"]:
            name = item["name"]
            require(name in old_links or fs_ops.info(self.skills / name) is None,
                    3, f"Occupied skill path {(self.skills / name).as_posix()}")
            for folder in shadows:
                if fs_ops.info(folder / name) is not None:
                    raise HubError(3, f"Shadowed skill at {(folder / name).as_posix()}")
                if folder.name == name and (folder / "SKILL.md").is_file():
                    raise HubError(3, f"Shadowed skill at {folder.as_posix()}")
            target = Path(item["target_path"])
            fs_ops.plain(self.paths.hub, target)
            require(target.is_dir(), 6, f"Missing skill target {target.as_posix()}")
            directory = Path(new["install_dir"])
            inside(directory, (target / "SKILL.md").relative_to(directory).as_posix())
            config.check_skill(target, name)

    def plan(self, binding):
        new = binding if enabled(binding) else None
        plan = Plan(copy.deepcopy(self.baseline))
        # Forgetting a disabled binding cannot expose a detached AGY directory.
        self.check_mounts(detached=binding is None and not self.active)
        if not self.old and not new:
            return plan
        if new:
            require(new["skills"] and {s["name"] for s in new["skills"]}
                    == {s["name"] for s in new["spec_snapshot"]["skills"]},
                    4, "Skill snapshot names changed")
        old_links = self.old["skills"] if self.old else []
        new_links = new["skills"] if new else []
        for skill in old_links:
            if skill not in new_links:
                plan.actions.append(dict(op="link", add=False, **skill))
        if not new:
            self.registry(plan, new)
        self.servers(plan, new)
        if new:
            self.registry(plan, new)
            # Report drift in the managed projection before external shadows.
            self.check_links(new)
        for skill in new_links:
            if skill not in old_links:
                plan.actions.append(dict(op="link", add=True, **skill))
        if new and plan.actions:
            for directory in self.paths.host_dirs(self.host):
                if fs_ops.info(directory) is None:
                    label = directory.relative_to(self.paths.user).as_posix()
                    plan.created_dirs.append(label)
                    dirs = plan.baseline.setdefault("created_dirs", [])
                    if label not in dirs:
                        dirs.append(label)
        if not new and not self.active.keys() - {self.unit}:
            plan.prune_dirs = self.baseline.get("created_dirs", [])
            plan.baseline.pop("created_dirs", None)
        return plan

    def registry(self, plan, new):
        pass

    def servers(self, plan, new):
        raise NotImplementedError
