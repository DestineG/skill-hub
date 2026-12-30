"""Validate untrusted strings without interpolating them into diagnostics."""

import ipaddress
import math
import re
from collections import Counter
from urllib.parse import parse_qsl, unquote, urlsplit

from .models import HubError, require

SHA = re.compile(r"[0-9a-f]{40}")
RESERVED = re.compile(r"(?:con|prn|aux|nul|(?:com|lpt)[1-9])", re.I)
ENV = re.compile(r"[A-Z_][A-Z0-9_]*")
SENSITIVE = re.compile(r"secret|token|key|pass|auth|cookie|credential|private", re.I)
BEARER_LITERAL = re.compile(r"\bBearer\s+\S+", re.I)
EXPLICIT_TOKEN = re.compile(
    r"(?:ghp_|github_pat_|(?<![a-z0-9])sk-|AIza)[a-z0-9_-]+|-----BEGIN [A-Z0-9 ]*PRIVATE KEY", re.I,
)
ENTROPY_CANDIDATE = re.compile(r"[a-zA-Z0-9_+/-]{30,}={0,2}")
TOKEN = re.compile(
    EXPLICIT_TOKEN.pattern + "|"
    r"\bBearer[ \t]+(?!tokens?\b|auth(?:entication|orization)?\b|header\b|scheme\b|"
    r"env\b|var\b|placeholder\b|your[_-])[a-z0-9._~+/=-]{12,}|"
    r"eyJ[\w-]*\.[\w-]+\.[\w-]+",
    re.I,
)
PLACEHOLDERS = {"PYTHON", "INSTALL_DIR", "VENV_PYTHON", "VENV_BIN"}
SHELLS = {"cmd", "powershell", "pwsh", "bash", "sh", "zsh", "fish", "csh", "dash",
          "ksh", "tcsh", "ash", "wsl"}
EXECUTION_ENV = {
    "PATH", "PYTHONPATH", "PYTHONSTARTUP", "PYTHONHOME", "PYTHONUSERBASE",
    "NODE_OPTIONS", "NODE_PATH", "RUBYOPT", "PERL5OPT", "JAVA_TOOL_OPTIONS", "LD_PRELOAD",
    "LD_LIBRARY_PATH", "DYLD_INSERT_LIBRARIES", "DYLD_LIBRARY_PATH", "BASH_ENV", "ENV",
    "PATHEXT", "COMSPEC", "RUBYLIB", "PERL5LIB", "CLASSPATH", "JDK_JAVA_OPTIONS",
    "GIT_SSH_COMMAND",
}
RUNNER = re.compile(
    r"(?:pythonw?|pypyw?|pyw?|node(?:js)?|deno|bunx?|uvx?|npx|npm|pnpm|pnpx|yarn|pipx?|"
    r"ruby|perl|php|[gn]?awk|javaw?|env|wscript|cscript|mshta|rundll32|tsx|ts-node|"
    r"lua|luajit|tclsh|rscript|julia|elixir|make|rake|just|cargo|pytest|dotnet|"
    r"go|r|gmake|nmake|cmake|ninja|gradle|mvn|ant|msbuild|bazel|meson|scons|"
    r"poetry|pdm|hatch|tox|nox|mix|bundle|bundler|composer|sbt)\d*", re.I,
)
LOCAL_SUFFIXES = ("", ".com", ".exe", ".bat", ".cmd", ".ps1", ".vbs", ".js", ".wsf")
SCRIPT = re.compile(
    r"\.(?:pyw?|rb|pl|php|jar|[mc]?js|[mc]?ts|tsx|jsx|wsf|vbs|vbe|jse|sh|bat|cmd|ps1|psm1|"
    r"lua|awk|tcl|r|jl|exs|go|rs)\b", re.I,
)
URL = re.compile(r"""(?i)\b(?:file|https?)://[^\s"'<>]+""")
ANNOTATION = re.compile(
    r"str|bytes|int|float|bool|object|Any|None|(?:Optional|Union)\[.+\]|[A-Z][A-Za-z0-9]*[A-Z][a-z]\w*"
)
SECRET_ASSIGNMENT = re.compile(
    r"""(?i)(?<![a-z0-9])(?:(?:api|access|auth|bearer|refresh|github|gitlab|session|secret)[_-]?token|"""
    r"""(?:api|secret|private|access)[_-]?key|(?:aws[_-]?)?secret[_-]?access[_-]?key|"""
    r"""client[_-]?secret|password|passwd|pass|pwd|token|secret|credential|cookie)["']?"""
    r"""(?:\s*:\s*(?:str|bytes|SecretStr)\s*(?==))?"""
    r"""\s*([:=])(?!=)\s*(?:"([^"\r\n]*)"|'([^'\r\n]*)'|([^\s'"#,;}\]\x60]+))"""
)
PLACEHOLDER_VALUE = re.compile(
    r"(?i)<[^>]+>|\$\{[^}]+}|\$[A-Z_]\w*|your[_-][\w-]+|\.{3}|true|false|none|null|placeholder"
)


def _code_expression(match, value):
    if match[1] == ":":
        # Allow type annotations, including a parameter in a multiline signature.
        if (ANNOTATION.fullmatch(value) or value.endswith(("):", ")"))
                or match.string[match.end():].startswith(",") and value.isidentifier()
                and "_" in value and not any(c.isdigit() for c in value)):
            return True
    if value in ("lambda", "lambda:") or any(c in value for c in "([\\"):
        return True
    if re.fullmatch(r"[a-zA-Z_]\w*(?:\.[a-zA-Z_]\w*)+", value):
        return True
    # Distinguish ordinary variable references from unquoted key=value literals.
    return (match[1] == "=" and (" " in match[0] or "_" in value)
            and bool(re.fullmatch(r"[A-Za-z_]+", value)))


def _lint_assignments(text):
    for line in text.splitlines():
        for match in SECRET_ASSIGNMENT.finditer(line):
            _, double, single, plain = match.groups()
            value = (double or single or plain or "").strip()
            if len(value) < 5 or PLACEHOLDER_VALUE.fullmatch(value):
                continue
            if plain and (_code_expression(match, plain) or plain.startswith("$")):
                continue
            raise HubError(5, "Sensitive assignment")


def identifier(value, skill=False):
    pattern = r"[a-z0-9][a-z0-9_-]{0,62}" if skill else r"[a-z0-9]+(?:-[a-z0-9]+)*"
    require(isinstance(value, str) and len(value) <= 64 and re.fullmatch(pattern, value)
            and not RESERVED.fullmatch(value), 2, "Invalid identifier")
    return value


def binary(value):
    require(isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_][\w.+-]*", value)
            and value.lower().split(".")[0] not in SHELLS,
            2, "Expected a CLI name")


def _entropy(token):
    size = len(token)
    return sum(n * math.log2(size / n) for n in Counter(token).values()) / size


def _high_entropy(value):
    return len(value) >= 32 and _entropy(value) >= 4.4


def _path_like(token):
    if "/" not in token or token.endswith("=") or "+" in token:
        return False
    # Require recognizable directory components. A short Base64 fragment on
    # either side of a slash is insufficient evidence of a path.
    parts = token.strip("/").split("/")
    ordinary = sum(bool(re.fullmatch(r"[A-Z]?[a-z]+(?:[-_][a-z]+)*\d{0,3}", p)) for p in parts)
    mixed = re.search("[a-z]", token) and re.search("[A-Z]", token) and re.search("[0-9]", token)
    if mixed and ordinary < 3:
        return False
    return ordinary >= 2 and ordinary >= len(parts) - 2


def _high_entropy_literal(part):
    return ((_high_entropy(part) and not _path_like(part))
            or ("/" in part and any(_high_entropy(word) for word in part.split("/"))))


def redact(message):
    """Apply the same token and entropy checks to diagnostics, including user paths."""
    message = BEARER_LITERAL.sub("[REDACTED]", message)
    message = TOKEN.sub("[REDACTED]", message)
    return ENTROPY_CANDIDATE.sub(lambda m: "[REDACTED]" if _high_entropy_literal(m[0]) else m[0],
                                 message)


def _check_url_literals(parts, decoded):
    query = parse_qsl(parts.query, keep_blank_values=True)
    require(not BEARER_LITERAL.search(decoded)
            and not any(BEARER_LITERAL.search(value) for _, value in query),
            5, "Possible secret literal")
    _lint_assignments(decoded)
    require(parts.username is None and not TOKEN.search(decoded)
            and not any(SENSITIVE.search(k) for k, _ in query)
            and not re.search(r"(?i)(?:secret|token|key|pass(?:word)?|auth|cookie|credential|private)=",
                              decoded), 5, "Unsafe URL")
    for path in {parts.path, unquote(parts.path)}:
        for segment in path.split("/"):
            require(not _high_entropy(segment), 5, "High entropy URL segment")


def _without_url_path(match):
    """Score path segments independently, keeping the query and fragment for lint."""
    value = match[0]
    try:
        parts = urlsplit(value)
        host = parts.hostname
        _ = parts.port
    except ValueError:
        return value
    decoded = unquote(value)
    _check_url_literals(parts, decoded)
    if "\\" in decoded or "%" in parts.netloc:
        return value
    if parts.scheme in ("http", "https"):
        if not host:
            return value
    elif host not in (None, "localhost") or not parts.path.startswith("/") or parts.path.startswith("//"):
        return value
    return f" {parts.netloc} {unquote(parts.query)} {unquote(parts.fragment)} "


def lint_text(value, *, document=True):
    require(not TOKEN.search(value), 5, "Possible secret literal")
    _lint_assignments(value)
    value = URL.sub(_without_url_path, value)
    if document:
        value = re.sub(r"""(?m)^[-+ ]*\s*commit\s*=\s*["'][0-9a-fA-F]{40}["']""", "", value)
    else:
        value = re.sub(r"(?m)^index [0-9a-f]+\.\.[0-9a-f]+(?: [0-7]{6})?$", "", value)
    for part in ENTROPY_CANDIDATE.findall(value):
        require(not _high_entropy_literal(part), 5, "High entropy literal")


def lint_tree(data):
    if isinstance(data, dict):
        for key, value in data.items():
            lint_text(key)
            if key != "commit" or not isinstance(value, str) or not SHA.fullmatch(value):
                lint_tree(value)
    elif isinstance(data, list):
        for value in data:
            lint_tree(value)
    elif isinstance(data, str):
        lint_text(data)


def lint_document(text, *, document=True):
    lint_text(text, document=document)
    require(not re.search(r"https?://[^/?#\s]+@", text, re.I), 5, "URL credentials")


def lint_diff(text):
    # Only a diff can have unprefixed Git metadata lines.
    lint_document(text, document=False)


class BinarySecret(HubError):
    """A token signature in binary or non-UTF-8 content is a security rejection."""


def _lint_binary(text):
    # NUL separates runs of text and can also occur between ASCII characters.
    # Binary entropy and assignment-like bytes alone are not token signatures.
    if TOKEN.search(text) or ("\0" in text and TOKEN.search(text.replace("\0", ""))):
        raise BinarySecret(5, "Possible secret literal")


def decode_source(raw):
    """Check binary signatures even if a metadata parser runs before the tree scan."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        _lint_binary(raw.decode("utf-8", errors="replace"))
        return None
    if "\0" in text:
        _lint_binary(text)
    return text


def lint_bytes(raw):
    text = decode_source(raw)
    if text is not None and "\0" not in text:
        lint_document(text)


def check_url(value, *, source=False):
    require(isinstance(value, str) and value)
    try:
        parts = urlsplit(value)
        host = parts.hostname
        _ = parts.port
        checked = unquote(value)
        _check_url_literals(parts, checked)
        lint_text(value)
        require(not any(c.isspace() or ord(c) < 32 for c in value)
                and "\\" not in checked and not parts.fragment, 5, "Unsafe URL")
        if source and parts.scheme == "file":
            require(value.lower().startswith("file://") and host in (None, "localhost")
                    and parts.path.startswith("/")
                    and not parts.path.startswith("//") and "?" not in value,
                    5, "Expected a local file URL")
            return
        require(host and "%" not in parts.netloc and (not source or "?" not in value),
                5, "Unsafe URL")
        if not source and parts.scheme == "http":
            require(host == "localhost" or ipaddress.ip_address(host).is_loopback,
                    5, "Plain HTTP requires loopback")
        else:
            require(parts.scheme == "https", 5, "HTTPS required")
    except ValueError:
        raise HubError(5, "Unsafe URL") from None


def check_static(data, *, headers=False):
    require(isinstance(data, dict))
    for key, value in data.items():
        require(not SENSITIVE.search(key), 5, "Sensitive static key")
        pattern = r"[A-Za-z0-9!#$%&'*+.^_`|~-]+" if headers else ENV
        require(re.fullmatch(pattern, key) and isinstance(value, str))
        require(not BEARER_LITERAL.search(value), 5, "Possible secret literal")
        require(not any(c in value for c in "\r\n\0"), 5, "Unsafe literal")
        lint_text(value)


def check_stdio(server, local_roots=()):
    """Third-party manifests may reference a CLI but may not supply executable code."""
    def executable(value):
        if SCRIPT.search(value):
            return True
        for word in re.split(r"[\s=:]+", value.lower()):
            name = word.split(".")[0]
            if name in SHELLS or RUNNER.fullmatch(name):
                return True
        return False

    def local_file(word):
        return any((root / (word + suffix)).is_file()
                   for root in local_roots for suffix in LOCAL_SUFFIXES)

    def unsafe_argument(arg):
        if re.search(r"[/\\]|\$\{", arg) or executable(arg):
            return True
        # Also check an option's complete value: filenames may contain spaces.
        words = re.split(r"[\s=:]+", arg) + re.split(r"[=:]", arg)
        return any("." in word or local_file(word) or (word.startswith("@") and local_file(word[1:]))
                   for word in words if word)

    command = server["command"]
    require(re.fullmatch(r"[A-Za-z0-9_][\w+-]*(?:\.exe)?", command, re.I)
            and not executable(command) and not local_file(command)
            and not any(unsafe_argument(arg) for arg in server["args"])
            and not EXECUTION_ENV.intersection(key.upper() for key in server.get("static_env", {}))
            and not EXECUTION_ENV.intersection(server.get("env_vars", [])),
            5, "Third-party local execution prohibited")


def check_placeholders(value):
    names = re.findall(r"\$\{([^}]*)\}", value)
    require(all(name in PLACEHOLDERS for name in names)
            and "${" not in re.sub(r"\$\{[^}]*\}", "", value)
            and "\0" not in value, 2, "Invalid placeholder")
