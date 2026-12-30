import json
import re

from .base import HOST_JSON, Adapter, ManagedEdits, entry_hash, json_file, mapping
from .. import fs_ops
from ..models import HubError, require


def encode(data):
    return json.dumps(data, ensure_ascii=False, allow_nan=False)


_SPACE = re.compile(r"[ \t\r\n]*")


def _members(text, start):
    """Find member spans in an already validated JSON object or array."""
    pos = _SPACE.match(text, start + 1).end()
    members = {}
    while text[pos] not in "]}":
        first, key = pos, len(members)
        if text[start] == "{":
            key, pos = HOST_JSON.raw_decode(text, pos)
            colon = _SPACE.match(text, pos).end()
            pos = _SPACE.match(text, colon + 1).end()
        _, end = HOST_JSON.raw_decode(text, pos)
        members[key] = (first, pos, end)
        pos = _SPACE.match(text, end).end()
        if text[pos] == ",":
            pos = _SPACE.match(text, pos + 1).end()
    return members


def _remove(edits, start, key):
    members = _members(edits.text, start)
    first, _, end = members[key]
    keys = list(members)
    index = keys.index(key)
    if index:
        first = members[keys[index - 1]][2]  # include the preceding comma
    elif len(keys) > 1:
        end = members[keys[1]][0]  # include the following comma
    edits.replace(first, end, "")


def _append(edits, start, values):
    if not values:
        return
    members = _members(edits.text, start)
    pos = next(reversed(members.values()))[2] if members else start + 1
    # Encode only the newly managed members, never external numbers or strings.
    edits.replace(pos, pos, (", " if members else "") + encode(values)[1:-1])


def _write(plan, key, raw, data, container, removed, added, active):
    kind = "agy_mcp" if key == "mcp_config" else "agy_skills"
    edits = ManagedEdits(kind, raw)
    if not edits.text:
        edits.replace(0, 0, "{}\n")
    root = _SPACE.match(edits.text).end()
    fields = _members(edits.text, root)
    if container not in data:
        # The last managed member was removed, leaving no external siblings.
        _remove(edits, root, container)
    elif container not in fields:
        _append(edits, root, {container: added})
    else:
        start = fields[container][1]
        for name in removed:
            _remove(edits, start, name)
        _append(edits, start, added)
    require(json_file(edits.text.encode()) == data, 7, "External JSON structure would change")
    plan.write(key, edits, not data, active)


class Agy(Adapter):
    def check_mounts(self, *, detached=False):
        # A renamed junction is both a missing managed link and a new occupant.
        # Verify the entire shared projection before reporting any conflicts.
        for binding in self.active.values():
            for skill in binding["skills"]:
                self.check_link(skill)
        self.check_occupants(detached=detached)

    def check_occupants(self, code=3, *, detached=False):
        """The registry exposes the entire directory, including loose files."""
        fs_ops.plain(self.paths.hub, self.skills)
        if fs_ops.info(self.skills) is None:
            return
        require(self.skills.is_dir(), code, "Invalid AGY skill root")
        owned = {skill["name"] for binding in self.active.values() for skill in binding["skills"]}
        for path in self.skills.iterdir():
            # before_view already verified a provisional link which recovery
            # will remove. It does not belong to the committed set yet.
            if path in self.view.links and self.view.links[path] is None:
                continue
            require(path.name in owned or detached, code, "Unowned entry in AGY skill root")

    def read_registry(self):
        raw = self.read("skills_json")
        data = json_file(raw)
        require(isinstance(data, dict), 7, "Invalid AGY skill registry")
        return raw, data

    def _locations(self):
        raw, data = self.read_registry()
        containers = {k: data[k] for k in ("entries", "skills", "paths", "skillPaths") if k in data}
        paths = []
        for key, locations in containers.items():
            require(isinstance(locations, list), 7, "Invalid AGY skill registry")
            for index, location in enumerate(locations):
                value = location.get("path") if isinstance(location, dict) else location
                require(isinstance(value, str) and value and "\0" not in value,
                        7, "Invalid path in AGY skills.json")
                if value.startswith(("~/", "~\\")):
                    value = value[2:]
                try:
                    paths.append((key, index, (self.paths.user / value).resolve()))
                except (OSError, RuntimeError):
                    raise HubError(7, "Invalid path in AGY skills.json") from None
        return raw, data, containers, paths

    def shadows(self):
        *_, paths = self._locations()
        return [self.paths.user / ".gemini/config/skills",
                *(p for _, _, p in paths if p != self.skills)]

    def _owned_location(self, base, containers, matches):
        path = self.skills.resolve().as_posix()
        expected = base.get("container_key", next(iter(containers), "entries"))
        require(len(matches) == 1, 4,
                f"AGY skills.json {expected} entry missing or duplicated for {path}")
        key, index = matches[0]
        require(base.get("managed_entry_path") == path
                and base.get("container_key", key) == key
                and entry_hash(containers[key][index]) == base.get("entry_sha256"),
                4, f"AGY skills.json {key} entry changed for {path}")
        return key, index

    def check_baseline(self, key):
        if key == "skills_json":
            _, _, containers, paths = self._locations()
            matches = [(k, index) for k, index, p in paths if p == self.skills]
            self._owned_location(self.baseline[key], containers, matches)
        else:
            # MCP entry IDs and fingerprints live only in the lost bindings.
            require(mapping(json_file(self.read(key)), "mcpServers"), 4, "Missing AGY MCP entries")

    def registry(self, plan, new):
        raw, data, containers, paths = self._locations()
        matches = [(key, index) for key, index, p in paths if p == self.skills]
        base = plan.origin("skills_json", raw)
        removed, added = [], []
        if self.active:
            key, index = self._owned_location(base, containers, matches)
            locations = containers[key]
            base["container_key"] = key
            if new or self.active.keys() - {self.unit}:
                return
            locations.pop(index)
            removed.append(index)
            if not locations and not base.get("had_list"):
                data.pop(key)
        else:
            require(not matches, 3, "AGY skill root already registered")
            path = self.skills.resolve().as_posix()
            # Only entries is discoverable by AGY. Legacy keys are checked for shadows.
            key = "entries"
            base["had_list"] = key in containers
            entry = {"path": path}
            data.setdefault(key, []).append(entry)
            added.append(entry)
            base.update(managed_entry_path=path, entry_sha256=entry_hash(entry), container_key=key)
        _write(plan, "skills_json", raw, data, key, removed, added, bool(new))

    def servers(self, plan, new):
        old, added = self.entries(self.old), self.entries(new)
        if not old and not added:
            return
        raw = self.read("mcp_config")
        data = json_file(raw)
        servers = mapping(data, "mcpServers")
        base = plan.origin("mcp_config", raw)
        base.setdefault("had_map", "mcpServers" in data)
        for key, entry in old.items():
            require(entry_hash(servers.get(key)) == entry_hash(entry),
                    4, f"Managed AGY mcpServers.{key} changed")
            del servers[key]
        require(not servers.keys() & added.keys(), 3, "Occupied AGY MCP name")
        if old == added:
            return
        servers.update(added)
        if servers or base["had_map"]:
            data["mcpServers"] = servers
        else:
            data.pop("mcpServers", None)
        active = bool(added) or any(b["mcp_servers"] for u, b in self.active.items() if u != self.unit)
        _write(plan, "mcp_config", raw, data, "mcpServers", old, added, active)
