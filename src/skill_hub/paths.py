"""Keep all host-specific locations below the selected user and hub homes."""

import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath

from . import fs_ops
from .models import require


def resolve_command(cmd, path=None):
    """Search only the specified directory or explicit PATH entries, even on Windows."""
    cmd = os.fspath(cmd)
    directory, name = os.path.split(cmd)
    if not name:
        return None
    suffixes = [""]
    if os.name == "nt":
        extensions = os.getenv("PATHEXT", "").split(";")
        extensions = [ext.strip() for ext in extensions if re.fullmatch(r"\.[\w.-]+", ext.strip())]
        if not extensions:
            extensions = [".COM", ".EXE", ".BAT", ".CMD"]
        if "." in name:
            if not name.lower().endswith(tuple(ext.lower() for ext in extensions)):
                suffixes.extend(extensions)
        else:
            suffixes = extensions + ([""] if directory else [])
    if path is None:
        path = os.environ.get("PATH", "")
    folders = path.split(os.pathsep)
    if os.name == "nt":
        folders = [entry.strip('"') for entry in folders]
    candidates = [cmd] if directory else (
        os.path.abspath(os.path.join(folder, name))
        for folder in folders if folder and os.path.normpath(folder) != os.curdir
    )
    for base in candidates:
        for suffix in suffixes:
            candidate = base + suffix
            if os.path.isfile(candidate) and (os.name == "nt" or os.access(candidate, os.X_OK)):
                return os.path.abspath(candidate) if os.name == "nt" else candidate
    return None


def relative(value):
    require(isinstance(value, str) and value)
    win = PureWindowsPath(value)
    require(not win.anchor and ".." not in win.parts and ":" not in value
            and not any(re.fullmatch(r"(?i)(?:con|nul|prn|aux|com[1-9]|lpt[1-9])(?:\..*)?", part)
                        for part in win.parts)
            and not any(ord(c) < 32 for c in value)
            and all(part.rstrip(" .") == part for part in win.parts),
            5, "Unsafe relative path")
    return Path(*win.parts)


def inside(root, value):
    path = root / relative(value)
    try:
        require(path.resolve().is_relative_to(root.resolve()), 5, "Path escapes installation")
    except (OSError, RuntimeError):
        require(False, 5, "Cannot safely resolve path")
    return path


@dataclass(frozen=True)
class Paths:
    user: Path
    hub: Path
    catalog: Path
    catalog_explicit: bool = False

    def __post_init__(self):
        for root in (self.skills("agents"), self.skills("codex"), self.skills("claude"),
                     self.config("skills_json").parent):
            # A host may already expose the selected hub through a directory link.
            for location in {root, root.resolve()}:
                require(not self.hub.is_relative_to(location) and not location.is_relative_to(self.hub),
                        3, "Hub home overlaps a host directory")

    @classmethod
    def from_args(cls, args):
        user = Path(args.user_home) if args.user_home is not None else Path.home()
        fs_ops.check_path(user)
        override = args.hub_home if args.hub_home is not None else os.getenv("SKILL_HUB_HOME")
        require(not override or override.strip(), 2, "Empty hub home")
        hub = Path(override) if override else user / ".skill-hub"
        fs_ops.check_path(hub)
        default = Path(__file__).resolve().parents[2] / "catalog.toml"
        if not default.exists():
            default = Path(sys.prefix) / "share/skill-hub/catalog.toml"
        catalog = Path(args.catalog) if args.catalog is not None else default
        return cls(user.resolve(), hub.resolve(), catalog.resolve(), args.catalog is not None)

    @property
    def installed(self):
        return self.hub / "installed"

    @property
    def journals(self):
        return self.installed / ".tx"

    @property
    def ledger(self):
        return self.hub / "state.json"

    def revisions(self, unit):
        return self.installed / unit / "revisions"

    def skills(self, host):
        if host == "agy":
            return self.hub / "mounts/agy/skills"
        return self.user / f".{host}/skills"

    def config(self, key):
        return self.user / {
            "skills_json": ".gemini/config/skills.json",
            "mcp_config": ".gemini/config/mcp_config.json",
            "config_toml": ".codex/config.toml",
            "claude": ".claude.json",
        }[key]

    def host_dirs(self, host):
        leaf = self.config("skills_json").parent if host == "agy" else self.skills(host)
        return (leaf, leaf.parent)

    def managed_roots(self, hosts):
        yield self.hub
        for host in hosts:
            _, root = self.host_dirs(host)
            yield root
            if host == "codex":
                yield self.user / ".agents"

    def detected(self, host):
        _, root = self.host_dirs(host)
        return root.is_dir() or bool(resolve_command(host))

    def env(self):
        env = dict(os.environ, HOME=str(self.user), USERPROFILE=str(self.user),
                   CODEX_HOME=str(self.user / ".codex"), SKILL_HUB_HOME=str(self.hub),
                   PYTHONDONTWRITEBYTECODE="1")
        env.pop("CLAUDE_CONFIG_DIR", None)
        return env
