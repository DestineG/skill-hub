"""Strict v1 catalog and manifest parsers."""

import json
import re
import sys
import tomllib

from .models import HOSTS, PLATFORMS, HubError, require
from .paths import relative
from .security import (ENV, SHA, binary, check_placeholders, check_static,
                       check_stdio, check_url, decode_source, identifier, lint_text, lint_tree)


def _read_document(path):
    text = decode_source(path.read_bytes())
    if text is None:
        raise UnicodeError("Expected UTF-8")
    return text.replace("\r\n", "\n").replace("\r", "\n")


def load(path):
    try:
        raw = _read_document(path)
        lint_text(raw, document=True)
        data = tomllib.loads(raw)
        lint_tree(data)
        return data
    except (ValueError, OSError):
        raise HubError(2, "Missing or invalid TOML document") from None


def fields(table, required="", optional=""):
    require(isinstance(table, dict) and set(required.split()) <= table.keys()
            and table.keys() <= set((required + " " + optional).split()),
            2, "Unknown or missing field")


def strings(items, validator=None):
    require(isinstance(items, list))
    for item in items:
        require(isinstance(item, str))
        if validator:
            validator(item)


def env_name(value):
    require(isinstance(value, str) and ENV.fullmatch(value), 2, "Invalid variable name")


def hosts(items):
    strings(items)
    require(items and set(items) <= set(HOSTS) and len(set(items)) == len(items),
            2, "Invalid hosts")
    return items


def platforms(items):
    strings(items)
    require(items and set(items) <= set(PLATFORMS) and len(set(items)) == len(items),
            2, "Invalid platforms")
    return items


def current_platform():
    if sys.platform == "win32":
        return "windows"
    if sys.platform.startswith("linux"):
        return "linux"
    if sys.platform == "darwin":
        return "macos"
    return None


def supported(item):
    allowed = item.get("platforms")
    return allowed is None or current_platform() in allowed


def schema(data):
    require(type(data["schema_version"]) is int and data["schema_version"] == 1)


def catalog(path):
    data = load(path)
    fields(data, "schema_version capabilities", "defaults")
    schema(data)
    defaults = data.get("defaults", {"hosts": list(HOSTS)})
    fields(defaults, "hosts")
    default_hosts = hosts(defaults["hosts"])
    require(isinstance(data["capabilities"], dict))
    for name, item in data["capabilities"].items():
        identifier(name)
        fields(item, "type trust description source", "tags default_bootstrap hosts requires_cli platforms")
        require(item["type"] in ("skill", "bundle") and item["trust"] in ("own", "third_party")
                and isinstance(item["description"], str)
                and isinstance(item.get("default_bootstrap", False), bool))
        strings(item.get("tags", []))
        strings(item.get("requires_cli", []), binary)
        if "platforms" in item:
            platforms(item["platforms"])
        hosts(item.setdefault("hosts", default_hosts))
        src = item["source"]
        fields(src, "kind url", "ref commit subpath " +
               ("skill_name runtime" if item["type"] == "skill" else "manifest"))
        if "runtime" in src:
            require(relative(src["runtime"]).parts, 5, "Unsafe relative path")
            require(item["trust"] == "own", 5, "Third-party skill runtimes prohibited")
        require(src["kind"] == "git")
        check_url(src["url"], source=True)
        pinned = isinstance(src.get("commit"), str) and SHA.fullmatch(src["commit"])
        if item["trust"] == "third_party":
            require(pinned and "ref" not in src, 5, "Third-party source requires a pinned SHA")
        else:
            require("commit" not in src or (pinned and "ref" not in src))
        if "ref" in src:
            ref = src["ref"]
            require(isinstance(ref, str) and re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_./+-]*", ref)
                    and ".." not in ref, 2, "Invalid Git ref")
        for key in ("subpath", "manifest"):
            if key in src:
                relative(src[key])
        if item["type"] == "skill":
            identifier(src.get("skill_name", name), skill=True)
    return data["capabilities"]


def runtime_manifest(path):
    data = load(path)
    fields(data, "schema_version kind python lock", "verify_imports timeout_sec")
    schema(data)
    require(data["kind"] == "python-uv")
    spec = data["python"]
    require(isinstance(spec, str) and re.fullmatch(
        r"(?:(?:>=|<=|==|!=|~=|>|<)[ \t]*)?[0-9]+\.[0-9]+(?:\.[0-9]+)?"
        r"(?:,[ \t]*(?:>=|<=|==|!=|~=|>|<)[ \t]*[0-9]+\.[0-9]+(?:\.[0-9]+)?)*", spec, re.ASCII),
        2, "Invalid Python version specifier")
    require(relative(data["lock"]).parts, 5, "Unsafe relative path")
    imports = data.setdefault("verify_imports", [])
    strings(imports)
    require(len(imports) <= 32 and all(
        re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*", mod)
        for mod in imports), 2, "Invalid runtime imports")
    timeout = data.setdefault("timeout_sec", 180)
    require(type(timeout) is int and 10 <= timeout <= 600)
    return data


def manifest(path, name, trust, *, local_roots=()):
    data = load(path)
    fields(data, "schema_version name version description skills mcp_servers", "build requires")
    schema(data)
    require(data["name"] == name and isinstance(data["version"], str)
            and isinstance(data["description"], str))
    req = data.get("requires", {})
    fields(req, optional="binaries env_vars")
    strings(req.get("binaries", []), binary)
    strings(req.get("env_vars", []), env_name)
    if "build" in data:
        require(trust == "own", 5, "Third-party builds prohibited")
        build = data["build"]
        fields(build, "steps artifacts", "workdir timeout_sec venv")
        timeout = build.get("timeout_sec", 120)
        require(type(timeout) is int and 1 <= timeout <= 600)
        relative(build.get("workdir", "."))
        if "venv" in build:
            require(relative(build["venv"]).parts)
        strings(build["artifacts"], relative)
        require(isinstance(build["steps"], list))
        for step in build["steps"]:
            strings(step, check_placeholders)
            require(step and step[0])
    for key in ("skills", "mcp_servers"):
        entries = data[key]
        require(isinstance(entries, list) and entries)
        seen = set()
        for entry in entries:
            require(isinstance(entry, dict))
            label = identifier(entry.get("name"), skill=key == "skills")
            require(label not in seen, 2, "Duplicate name")
            seen.add(label)
            if key == "skills":
                fields(entry, "name path")
                relative(entry["path"])
            else:
                validate_server(entry, trust, local_roots=local_roots or (path.parent,))
    return data


def validate_server(server, trust, *, local_roots=()):
    required = "name transport "
    optional = "smoke_expect_tool "
    require(isinstance(server.get("smoke_expect_tool", ""), str))
    if server.get("transport") == "stdio":
        fields(server, required + "command args", optional + "env_vars static_env")
        require(isinstance(server["command"], str) and server["command"])
        check_placeholders(server["command"])
        strings(server["args"], check_placeholders)
        strings(server.get("env_vars", []), env_name)
        check_static(server.get("static_env", {}))
        if trust == "third_party":
            check_stdio(server, local_roots)
    else:
        require(server.get("transport") == "http")
        fields(server, required + "url", optional + "bearer_token_env_var static_headers")
        check_url(server["url"])
        if "bearer_token_env_var" in server:
            env_name(server["bearer_token_env_var"])
        check_static(server.get("static_headers", {}), headers=True)


def _scalar(value, *, description=False):
    """Parse a single-line frontmatter scalar, keeping comments out of quotes."""
    if value.startswith('"'):
        try:
            result, end = json.JSONDecoder().raw_decode(value)
        except ValueError:
            raise HubError(2, "Invalid quoted frontmatter value") from None
        require(re.fullmatch(r"(?:\s+#.*)?", value[end:]), 2, "Invalid frontmatter")
        return result
    if value.startswith("'"):
        match = re.fullmatch(r"'((?:[^']|'')*)'(?:\s+#.*)?", value)
        require(match, 2, "Invalid quoted frontmatter value")
        return match[1].replace("''", "'")
    value = re.split(r"(?:^|\s+)#", value, maxsplit=1)[0].rstrip()
    require(not re.search(r":(?:\s|$)", value) and not re.match(r"[-?](?:\s|$)|[,\]}%@]", value),
            2, "Invalid plain frontmatter scalar")
    if description:
        require(not value.startswith(("[", "{", "&", "*", "!")) and
                not re.fullmatch(r"(?i)null|~|true|false|[-+]?\d+(?:\.\d+)?", value),
                2, "Skill description must be text")
    return value


def _frontmatter(lines):
    """Validate the skill header subset (scalars, indented mappings and blocks)."""
    fields = {}
    levels = [(0, fields)]
    index = 0
    while index < len(lines):
        line = lines[index]
        index += 1
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = re.fullmatch(r"( *)([\w.-]+):(?:[ \t]+(.*))?", line)
        require(match, 2, "Malformed frontmatter field")
        indent, key, value = len(match[1]), match[2], (match[3] or "").strip()
        while levels[-1][0] > indent:
            levels.pop()
        level, mapping = levels[-1]
        require(indent == level and key not in mapping, 2, "Invalid frontmatter key or indentation")
        if value.startswith(("|", ">")):
            header = re.fullmatch(r"[|>](?:[+-]?[1-9]?|[1-9][+-])(?:\s+#.*)?", value)
            require(header, 2, "Invalid frontmatter block scalar")
            explicit = re.search("[1-9]", value.split("#", 1)[0])
            width = indent + int(explicit[0]) if explicit else None
            block = []
            while index < len(lines):
                row = lines[index]
                spaces = len(row) - len(row.lstrip(" "))
                if row.strip() and spaces <= indent:
                    break
                if row.strip():
                    width = width or spaces
                    require(spaces >= width, 2, "Invalid frontmatter block indentation")
                    block.append(row[width:])
                index += 1
            require(block, 2, "Empty frontmatter block")
            mapping[key] = "\n".join(block)
        elif not value or value.startswith("#"):
            while index < len(lines) and (not lines[index].strip()
                                          or lines[index].lstrip().startswith("#")):
                index += 1
            require(index < len(lines), 2, "Missing frontmatter value")
            sublevel = len(lines[index]) - len(lines[index].lstrip(" "))
            require(sublevel > indent, 2, "Missing frontmatter value")
            mapping[key] = {}
            levels.append((sublevel, mapping[key]))
        else:
            mapping[key] = _scalar(value, description=key == "description" and indent == 0)
    return fields


def check_skill(directory, name):
    try:
        text = _read_document(directory / "SKILL.md")
    except (OSError, UnicodeError):
        raise HubError(2, "Missing or unreadable SKILL.md") from None
    lines = text.splitlines()
    require(lines and lines[0].strip() == "---" and "---" in lines[1:], 2, "Missing frontmatter")
    header = _frontmatter(lines[1:lines.index("---", 1)])
    require(header.get("name") == identifier(name, skill=True), 2, "Skill name differs from frontmatter")
    description = header.get("description")
    require(isinstance(description, str) and description.strip(), 2, "Missing skill description")
