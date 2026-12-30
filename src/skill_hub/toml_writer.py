"""Small TOML encoder for the closed set of Codex MCP fields."""

import json
import math
import tomllib
from io import StringIO

from .fs_ops import digest
from .models import HubError, require

START = "# >>> skill-hub:managed:start"
END = "# <<< skill-hub:managed:end"


def quote(text):
    return json.dumps(text, ensure_ascii=False).replace("\x7f", "\\u007f")


def literal(value):
    if isinstance(value, list):
        return "[" + ", ".join(map(quote, value)) + "]"
    if isinstance(value, dict):
        return "{ " + ", ".join(f"{quote(k)} = {quote(v)}" for k, v in value.items()) + " }"
    return "true" if value is True else quote(value)


def encode(servers):
    if not servers:
        return ""
    lines = [START]
    for name, fields in sorted(servers.items()):
        lines.append(f"[mcp_servers.{name}]")
        lines.extend(f"{k} = {literal(v)}" for k, v in fields.items())
        lines.append("")
    return "\n".join([*lines, END, ""])


def parse(text, code=7):
    if not text.strip():
        return {}
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        raise HubError(code, "Invalid host TOML") from None
    require(isinstance(data.get("mcp_servers", {}), dict), code, "Invalid MCP table")
    return data


def _check_extensible(text, data):
    if "mcp_servers" not in data:
        return
    # A valid TOML document can extend a normal table with a fresh subtable.
    # Ask the parser so quoted keys, comments and multiline strings work too.
    probe = "shub-probe"
    while probe in data["mcp_servers"]:
        probe += "-"
    try:
        tomllib.loads(f"{text}\n[mcp_servers.{probe}]\n")
    except tomllib.TOMLDecodeError:
        raise HubError(7, "Codex config.toml defines mcp_servers as an inline table; "
                       "convert it to a standard [mcp_servers.<name>] table before managing "
                       "MCP servers") from None


def _markers(lines):
    """Locate standalone marker comments outside strings and arrays."""
    markers = []
    brackets = []
    delimiter = ""
    for index, line in enumerate(lines):
        pos = 0
        while pos < len(line):
            char = line[pos]
            if not delimiter:
                if char == "#":
                    comment = line.strip(" \t\r\n")
                    if comment in (START, END):
                        markers.append((index, comment))
                    break
                if char == "[":
                    brackets.append(len(markers))
                elif char == "]" and brackets:
                    # Only discard markers once the array closes. An unclosed
                    # external array must still be diagnosed by the TOML parser.
                    del markers[brackets.pop():]
                if char in ("'", '"'):
                    delimiter = char * 3 if line.startswith(char * 3, pos) else char
                    pos += len(delimiter)
                    continue
            elif char == "\\" and delimiter[0] == '"':
                pos += 2
                continue
            elif line.startswith(delimiter, pos):
                pos += len(delimiter)
                if len(delimiter) == 3:
                    # A closing run of four or five includes literal quotes.
                    while pos < len(line) and line[pos] == char:
                        pos += 1
                delimiter = ""
                continue
            pos += 1
        if len(delimiter) == 1:
            delimiter = ""
    return ([i for i, marker in markers if marker == START],
            [i for i, marker in markers if marker == END])


def split(text, managed, baseline):
    """Validate both TOML scopes. A marker in a string is never an editing boundary.

    An empty mapping means no block is owned. None is for read-only inspection
    of a retained block whose server bindings are missing.
    """
    # TOML lines end at LF or CRLF, never at Unicode separators in user text.
    lines = list(StringIO(text))
    start, end = _markers(lines)
    if managed == {}:
        whole = parse(text)
        _check_extensible(text, whole)
        require(not start and not end, 3, "Unowned Codex managed block")
        return text, whole, len(text)
    require(len(start) == len(end) == 1 and start[0] < end[0], 4,
            f"Changed Codex markers {START} / {END}")
    block = "".join(lines[start[0]:end[0]+1])
    prefix, suffix = "".join(lines[:start[0]]), "".join(lines[end[0]+1:])
    if baseline.get("added_newline") and (not suffix or suffix.startswith(("\n", "\r\n"))):
        prefix = prefix.removesuffix("\r\n" if prefix.endswith("\r\n") else "\n")
    external = prefix + suffix
    try:
        actual = parse(block, 4)
    except HubError:
        raise HubError(4, f"Malformed Codex block at {START}") from None
    if managed is None:
        managed = actual.get("mcp_servers")
        require(managed, 4, f"Missing Codex servers at {START}")
    for key, entry in managed.items():
        require(actual.get("mcp_servers", {}).get(key) == entry, 4,
                f"Changed Codex block [mcp_servers.{key}]")
    require(actual == {"mcp_servers": managed}, 4, f"Changed Codex block contents at {START}")
    # Even a whitespace-only edit to the owned block outranks external syntax errors.
    require(digest(block.encode()) == baseline.get("managed_block_sha256"),
            4, f"Codex block fingerprint changed at {START}")
    original = parse(external)
    verify(parse(text), original, managed, 4)
    return external, original, len(prefix)


def _toml_equal(left, right):
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(_toml_equal(v, right[k]) for k, v in left.items())
    if isinstance(left, list):
        return len(left) == len(right) and all(_toml_equal(a, b) for a, b in zip(left, right))
    if isinstance(left, float) and math.isnan(left):
        return math.isnan(right)
    return left == right


def verify(whole, external, managed, code=7):
    expected = external.copy()
    if managed:
        servers = external.get("mcp_servers", {})
        require(not servers.keys() & managed.keys(), 3, "Occupied Codex server")
        expected["mcp_servers"] = {**servers, **managed}
    require(_toml_equal(whole, expected), code, "External TOML structure would change")
