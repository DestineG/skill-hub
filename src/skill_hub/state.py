"""The JSON ledger is the commit point for each host switch."""

import errno
import json
import math
import os
import re
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from . import fs_ops
from .adapters import adapter
from .models import HOSTS, HubError, require
from .paths import relative
from .security import identifier

REVISION = re.compile(r"(?:[a-f0-9]{12}|dev)-[a-f0-9]{8}")
JOURNAL = re.compile(r"\.tx/[0-9a-f]{32}-(?:skills_json|mcp_config|config_toml)\.json")


def empty(paths):
    return dict(schema_version=1, hub_home=paths.hub.as_posix(), updated_at=None,
                user_home=None, host_baselines={}, units={}, pending_tx=None,
                deferred_gc=[], pending_cleanup=[])


def occupied(data):
    return data["pending_tx"] is not None or data.get("pending_mount_cleanup", False) or any(
        data[key] for key in ("units", "host_baselines", "deferred_gc", "pending_cleanup"))


def manages_host(data, host):
    return (host in data["host_baselines"] or (data["pending_tx"] or {}).get("host") == host
            or any(host in unit["hosts"] for unit in data["units"].values()))


def orphan_baselines(data):
    """Find host files that no enabled binding will check or remove on revert."""
    for host, baseline in data["host_baselines"].items():
        active = [unit["hosts"][host] for unit in data["units"].values()
                  if host in unit["hosts"] and unit["hosts"][host]["status"] == "enabled"]
        files = {"agy": ("skills_json", "mcp_config"), "codex": ("config_toml",)}.get(host, ())
        retained = [key for key in files if key in baseline]
        if not active and not retained:
            # Directory metadata or a CLI mode alone cannot identify any targets.
            yield host, None
        for key in retained:
            if not active or (key != "skills_json" and not any(b.get("mcp_servers") for b in active)):
                yield host, key


def home_matches(paths, data):
    home = data.get("user_home")
    if home is None:
        return not occupied(data)
    return isinstance(home, str) and Path(home) == paths.user


def _check_home(paths, data):
    require(home_matches(paths, data), 3, "Ledger is bound to a different or unknown user home")


def _revision_path(paths, value):
    require(isinstance(value, str), 5, "Invalid cleanup path")
    parts = value.split("/")
    require(len(parts) == 3 and parts[1] == "revisions" and REVISION.fullmatch(parts[2]),
            5, "Invalid cleanup path")
    return paths.revisions(identifier(parts[0])) / parts[2]


def journal_path(paths, name):
    require(isinstance(name, str) and JOURNAL.fullmatch(name), 5, "Invalid rollback path")
    fs_ops.plain(paths.hub, paths.journals)
    return paths.installed / name


def _validate_cleanup(paths, data):
    require(isinstance(data.get("pending_mount_cleanup", False), bool), 1, "Invalid mount cleanup")
    for value in data["deferred_gc"]:
        _revision_path(paths, value)
    for value in data["pending_cleanup"]:
        if isinstance(value, str) and value.startswith(".tx/"):
            journal_path(paths, value)
        else:
            _revision_path(paths, value)
    # Optional attribution for diagnostics only. No path here authorizes deletion.
    owners = data.get("cleanup_hosts", {})
    require(isinstance(owners, dict), 1, "Invalid cleanup owners")
    queued = set(data["pending_cleanup"] + data["deferred_gc"])
    for key, hosts in owners.items():
        require(key in queued and not JOURNAL.fullmatch(key) and isinstance(hosts, list)
                and all(host in HOSTS for host in hosts) and len(set(hosts)) == len(hosts),
                1, "Invalid cleanup owners")


def _validate_pending(pending, home):
    if pending is None:
        return
    message = "Invalid pending transaction"
    require(isinstance(pending, dict) and re.fullmatch(r"[0-9a-f]{32}", pending["id"])
            and pending["host"] in HOSTS and isinstance(pending["user_home"], str)
            and Path(pending["user_home"]).is_absolute() and pending["user_home"] == home
            and isinstance(pending["actions"], list) and type(pending["started"]) is int
            and 0 <= pending["started"] <= len(pending["actions"]), 1, message)
    try:
        identifier(pending["unit"])
    except HubError:
        raise HubError(1, message) from None
    for step in pending["actions"]:
        require(isinstance(step, dict) and step["op"] in ("file", "link", "claude"), 1, message)
        if step["op"] == "file":
            require(step["key"] in ("config_toml", "mcp_config", "skills_json")
                    and all(step[k] is None or re.fullmatch(r"[0-9a-f]{64}", step[k])
                            for k in ("before", "after")), 1, message)
        else:
            require(isinstance(step["add"], bool) and isinstance(step["name"], str), 1, message)
            if step["op"] == "link":
                require(all(isinstance(step[k], str) for k in ("link_path", "target_path")), 1, message)
            else:
                require(pending["host"] == "claude" and isinstance(step["entry"], dict), 1, message)


def _legacy_source(record, binding, subpath):
    """Use the binding's own snapshot where old v1 ledgers only stored a unit source."""
    source = dict(record["source"])
    if record["mode"] != "dev" and "commit" in source:
        source["commit"] = binding["resolved_commit"]
    spec = binding["spec_snapshot"]
    if spec.get("runtime"):
        # The fixed skill/ mount does not encode the original repository subpath.
        source["runtime"] = spec["runtime"]["manifest"]
    else:
        source.pop("runtime", None)
        if subpath.parts or (record["mode"] != "dev" and "subpath" in source):
            source["subpath"] = subpath.as_posix()
    manifest = spec.get("manifest")
    if manifest and ("manifest" in source or manifest != "skill-bundle.toml"):
        source["manifest"] = manifest
    if record["type"] == "skill" and "skill_name" in source:
        source["skill_name"] = spec["skills"][0]["name"]
    return source


def validate_binding(paths, unit, host, binding, *, bundle):
    """A projection is valid only if it accounts for the whole snapshot, even when disabled."""
    try:
        spec = binding["spec_snapshot"]
        directory = Path(binding["install_dir"])
        if spec.get("runtime") or "runtime" in binding["source"]:
            require(not bundle and spec["runtime"]["manifest"] == binding["source"]["runtime"]
                    and directory == paths.revisions(unit) / binding["rev_id"] / "skill"
                    and len(spec["skills"]) == 1 and spec["skills"][0]["path"] == ".")
        skills = {identifier(s["name"], skill=True): directory / relative(s["path"])
                  for s in spec["skills"]}
        links = {s["name"]: s for s in binding["skills"]}
        require(skills and len(skills) == len(spec["skills"]) == len(binding["skills"])
                and skills.keys() == links.keys())
        for name, target in skills.items():
            require(Path(links[name]["link_path"]) == paths.skills(host) / name
                    and Path(links[name]["target_path"]) == target)

        servers = {s["id"]: s["transport"] for s in binding["mcp_servers"]}
        require(bool(servers) == bundle
                and len(servers) == len(spec["mcp_servers"]) == len(binding["mcp_servers"])
                and len({s["id"] for s in spec["mcp_servers"]}) == len(servers))
        for server in spec["mcp_servers"]:
            require(server["id"] == f"shub-{unit}--" + identifier(server["name"])
                    and server["transport"] in ("stdio", "http")
                    and servers[server["id"]] == server["transport"])
        if host == "claude":
            for server in binding["mcp_servers"]:
                require(re.fullmatch(r"[0-9a-fA-F]{64}", server["entry_sha256"]))
    except (HubError, KeyError, TypeError, ValueError, AttributeError):
        raise HubError(4, f"Changed skill or MCP binding for {unit}/{host}") from None


def _validate_previous(paths, unit, binding):
    """Check only what cleanup relies on. Rollback inspects the rest before switching."""
    require(type(binding.get("rolled_back", False)) is bool, 1, "Invalid host binding")
    previous = binding.get("previous")
    if previous is None:
        require(not binding.get("rolled_back"), 1, "Invalid host binding")
        return
    require("previous" not in previous and REVISION.fullmatch(previous["rev_id"])
            and isinstance(previous["source"], dict), 1, "Invalid previous binding")
    directory = Path(previous["install_dir"])
    require(directory.is_relative_to(paths.revisions(unit) / previous["rev_id"])
            and ".." not in directory.parts, 5, "Unsafe revision path")


def keep_previous(binding, replaced):
    """Retain the version being replaced, and never more than one."""
    previous = {k: v for k, v in replaced.items() if k not in ("previous", "rolled_back")}
    return dict(binding, previous=previous)


def load(paths, *, mutation=False):
    fs_ops.check_path(paths.hub)
    fs_ops.plain(paths.hub, paths.ledger)
    if not paths.ledger.exists():
        return empty(paths)
    try:
        data = json.loads(paths.ledger.read_text("utf-8"))
        require(type(data.get("schema_version")) is int and data["schema_version"] == 1
                and Path(data["hub_home"]) == paths.hub
                and isinstance(data["host_baselines"], dict),
                1, "Invalid ledger or changed hub location")
        data.setdefault("user_home", None)
        _validate_pending(data["pending_tx"], data["user_home"])
        for key in ("deferred_gc", "pending_cleanup"):
            require(isinstance(data.setdefault(key, []), list), 1, "Invalid cleanup ledger")
        if mutation:
            _check_home(paths, data)
        _validate_cleanup(paths, data)
        for unit, record in data["units"].items():
            identifier(unit)
            for host, b in record["hosts"].items():
                require(host in HOSTS and b["status"] in ("enabled", "disabled")
                        and REVISION.fullmatch(b["rev_id"]), 1, "Invalid host binding")
                root = paths.revisions(unit) / b["rev_id"]
                directory = Path(b["install_dir"])
                require(directory.is_relative_to(root) and ".." not in directory.parts,
                        5, "Unsafe revision path")
                if "source" not in b:
                    b["source"] = _legacy_source(record, b, directory.relative_to(root))
                require(isinstance(b["source"], dict), 1, "Invalid binding source")
                _validate_previous(paths, unit, b)
                if mutation:
                    validate_binding(paths, unit, host, b, bundle=record["type"] == "bundle")
                    if host == "claude":
                        # Disabled entries have no live projection to check during removal.
                        adapter(paths, data, unit, host).entries(b)
        return data
    except (ValueError, KeyError, AttributeError, TypeError):
        raise HubError(1, "Corrupt hub ledger") from None


def save(paths, data):
    if occupied(data) and data.get("user_home") is None:
        data["user_home"] = paths.user.as_posix()
    _check_home(paths, data)
    data["updated_at"] = datetime.now(timezone.utc).isoformat()
    fs_ops.atomic(paths.ledger, (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode())


def _windows_lock(handle, crt):
    try:
        timeout = float(os.getenv("SKILL_HUB_LOCK_TIMEOUT_SEC", "120"))
    except ValueError:
        raise HubError(2, "Invalid lock timeout") from None
    require(math.isfinite(timeout) and timeout >= 0, 2, "Invalid lock timeout")
    deadline = time.monotonic() + timeout
    while True:
        try:
            crt.locking(handle.fileno(), crt.LK_NBLCK, 1)
            return
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise
            remaining = deadline - time.monotonic()
            require(remaining > 0, 1, "Timed out waiting for hub.lock")
            time.sleep(min(0.05, remaining))


@contextmanager
def lock(paths):
    fs_ops.check_path(paths.hub)
    paths.hub.mkdir(parents=True, exist_ok=True)
    file = paths.hub / "hub.lock"
    fs_ops.plain(paths.hub, file)
    with file.open("a+b") as handle:
        handle.seek(0)
        if os.name == "nt":
            import msvcrt
            _windows_lock(handle, msvcrt)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.name == "nt":
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle, fcntl.LOCK_UN)


def revision_hosts(data):
    owners = {}
    for unit, record in data["units"].items():
        for host, binding in record["hosts"].items():
            for kept in (binding, binding.get("previous")):
                if kept:
                    key = f"{unit}/revisions/{kept['rev_id']}"
                    owners.setdefault(key, []).append(host)
    return owners


def unstage(data, key):
    if key in data["pending_cleanup"]:
        data["pending_cleanup"].remove(key)
        owners = data.get("cleanup_hosts", {})
        owners.pop(key, None)
        if not owners:
            data.pop("cleanup_hosts", None)


def stage(paths, data, unit, sha, hosts):
    """Under hub.lock, persist cleanup ownership before creating the revision."""
    rev = (sha[:12] if sha else "dev") + "-" + uuid.uuid4().hex[:8]
    key = f"{unit}/revisions/{rev}"
    root = _revision_path(paths, key)
    fs_ops.plain(paths.hub, root)
    require(not fs_ops.exists_raw(root) and key not in revision_hosts(data)
            and key not in data["pending_cleanup"] and key not in data["deferred_gc"],
            3, "Occupied revision path")
    data["pending_cleanup"].append(key)
    data.setdefault("cleanup_hosts", {})[key] = list(hosts)
    save(paths, data)
    try:
        root.mkdir(parents=True)
    except FileExistsError:
        # A concurrent occupant is never ours to collect.
        unstage(data, key)
        save(paths, data)
        raise HubError(3, "Occupied revision path") from None
    return root


def collect(paths, data, command, *, owners=None, uninstalled=None):
    """Only ledger references authorize cleanup, including unpublished revisions."""
    if data["pending_tx"] is not None:
        return
    pending = [key for key in data["pending_cleanup"] if JOURNAL.fullmatch(key)]
    queued = set(data["pending_cleanup"] + data["deferred_gc"]) - set(pending)
    if not queued and not pending:
        return
    fs_ops.plain(paths.hub, paths.installed)
    live = revision_hosts(data)
    folders = set()
    deferred = []
    previous = data.get("cleanup_hosts", {})
    failed_hosts = {}
    # A previous collection may have released a path during this command.
    # Owners supply diagnostics only, never fresh authority to remove it.
    for key in sorted(queued - live.keys()):
        path = _revision_path(paths, key)
        folders.add(path.parent)
        try:
            fs_ops.remove_tree(paths.installed, path)
            if fs_ops.info(path) is not None:
                raise OSError("Revision remains")
        except OSError:
            # Only update may defer a new failure. A partial uninstall can
            # release its own revision while another host still owns the unit.
            final_cleanup = command == "revert" or key.split("/", 1)[0] == uninstalled
            if (not final_cleanup and key not in data["pending_cleanup"]
                    and (command == "update" or key in data["deferred_gc"])):
                deferred.append(key)
            else:
                pending.append(key)
            # Retain attribution after the last binding has been removed.
            hosts = (owners or {}).get(key, previous.get(key, []))
            if hosts:
                failed_hosts[key] = hosts
    for folder in folders:
        fs_ops.plain(paths.hub, folder)
        fs_ops.prune(folder, paths.installed)
    if (deferred, pending, failed_hosts) != (data["deferred_gc"], data["pending_cleanup"], previous):
        data.update(deferred_gc=deferred, pending_cleanup=pending)
        if failed_hosts:
            data["cleanup_hosts"] = failed_hosts
        else:
            data.pop("cleanup_hosts", None)
        save(paths, data)
    if pending:
        raise HubError(9, f"Cleanup incomplete for {pending[0]}")


def prune_mounts(paths, data, *, required=False):
    """Retry only a managed AGY root. A bare mounts/ directory is not proof of ownership."""
    root = paths.hub / "mounts"
    try:
        fs_ops.plain(paths.hub, paths.skills("agy"))
        # A mandatory retry may have already removed the child of a locked parent.
        fs_ops.prune(paths.skills("agy"), root, skip_missing=required)
        remains = fs_ops.exists_raw(root)
    except OSError:
        remains = True
    if required and remains:
        # pending_cleanup is exclusively for paths relative to installed/.
        if not data.get("pending_mount_cleanup"):
            data["pending_mount_cleanup"] = True
            save(paths, data)
        raise HubError(9, "AGY mount cleanup incomplete, retry revert")
    if not remains and data.pop("pending_mount_cleanup", False):
        save(paths, data)
