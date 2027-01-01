"""Pure inspection of the committed ledger and host projections."""

import os
from pathlib import Path

from . import builder, config, fs_ops, runtime, smoke, state
from .adapters import adapter
from .models import HubError, Report, require
from .paths import inside, resolve_command


def check_skills(directory, spec):
    for skill in spec["skills"]:
        folder = inside(directory, skill["path"])
        inside(directory, (folder / "SKILL.md").relative_to(directory).as_posix())
        config.check_skill(folder, skill["name"])


def inspect(paths, data, unit, host, binding):
    require(state.home_matches(paths, data), 4, "Ledger is bound to a different user home")
    state.validate_binding(paths, unit, host, binding, bundle=data["units"][unit]["type"] == "bundle")
    client = adapter(paths, data, unit, host)
    directory = Path(binding["install_dir"])
    spec = binding["spec_snapshot"]
    fs_ops.plain(paths.hub, directory)
    if binding["status"] == "enabled":
        for skill in binding["skills"]:
            path = Path(skill["link_path"])
            require(fs_ops.info(path) is not None, 6, f"Missing skill link at {path.as_posix()}")
        client.plan(binding)
    else:
        client.entries(binding)
        if host == "agy":
            client.check_mounts()
        check_skills(directory, spec)
    for path in spec["artifacts"]:
        require(inside(directory, path).exists(), 8, f"Missing build artifact {path}")
    if spec.get("runtime"):
        revision = paths.revisions(unit) / binding["rev_id"]
        check_revision(revision, directory, unit, data["units"][unit], binding)


def status(paths, data, unit, host, binding):
    try:
        inspect(paths, data, unit, host, binding)
        return binding["status"]
    except HubError as exc:
        return "diverged" if exc.code == 4 else "broken"
    except (OSError, RuntimeError):
        return "broken"


def orphan_error(paths, data, host, key, view=None):
    """A matching fingerprint cannot restore ownership of lost links or revisions."""
    try:
        if key is not None:
            adapter(paths, data, None, host, view).check_baseline(key)
    except (HubError, OSError, UnicodeError):
        return HubError(4, f"Missing or changed orphaned {host} {key} baseline")
    return HubError(9, f"Orphaned {host} {key or 'baseline'} has no owning binding")


def dependencies(spec, install_dir):
    req = spec["requires"]
    binaries = spec["requires_cli"] + req.get("binaries", [])
    if spec.get("runtime") and "uv" not in binaries:
        binaries.append("uv")
    for binary in binaries:
        require(resolve_command(binary), 8, f"Required binary missing: {binary}")
    names = list(req.get("env_vars", []))
    for server in spec["mcp_servers"]:
        names.extend(server.get("env_vars", []))
        if "bearer_token_env_var" in server:
            names.append(server["bearer_token_env_var"])
        if server["transport"] == "stdio":
            search_path = server.get("static_env", {}).get("PATH")
            command = server["command"]
            if os.path.dirname(command) and not os.path.isabs(command):
                command = str(install_dir / command)
            require(resolve_command(command, path=search_path), 8, "Missing MCP executable")
    for name in names:
        require(name in os.environ, 8, "Required variable missing: " + name)


def run(paths, data, unit=None, hosts=None, live=False, timeout=5):
    report = Report()

    def fail(name, host, message):
        report.fail(HubError(8, message), unit=name, host=host)
        report.results.append(dict(unit=name, host=host, status="FAIL"))

    pending = data["pending_tx"]
    if data.get("pending_mount_cleanup"):
        report.fail(HubError(8, "Unresolved AGY mount cleanup"), host="agy", step="rmdir")
    if pending is not None:
        number = pending.get("started", 0)
        actions = pending.get("actions", [])
        action = actions[number-1] if 0 < number <= len(actions) else {}
        detail = action.get("op", "prepare") + " " + action.get("key", action.get("name", ""))
        name, host = pending.get("unit", "unknown"), pending.get("host", "unknown")
        step = f"{number}/{len(actions)} {detail}".strip()
        report.fail(HubError(8, f"Unresolved pending_tx {name}/{host} step {step}"),
                    unit=name, host=host, step=step)
    for key in data["pending_cleanup"]:
        if state.JOURNAL.fullmatch(key):
            report.fail(HubError(8, f"Unresolved pending_cleanup rollback journal {key}"),
                        step="unlink")
            continue
        name = key.split("/", 1)[0]
        owners = data.get("cleanup_hosts", {}).get(key) or ["unknown"]
        for host in owners:
            report.fail(HubError(8, f"Unresolved pending_cleanup {name}/{host} step remove_tree {key}"),
                        unit=name, host=host, step="remove_tree")
    catalog_items = {}
    try:
        if paths.catalog_explicit or paths.catalog.exists():
            catalog_items = config.catalog(paths.catalog)
    except HubError as exc:
        report.fail(HubError(8, str(exc)))
    if unit and unit not in data["units"]:
        for host in hosts or [None]:
            fail(unit, host, "Unit not installed")
        return report
    if not unit:
        for host, key in state.orphan_baselines(data):
            if hosts is None or host in hosts:
                fail(None, host, str(orphan_error(paths, data, host, key)))
    if (not unit and (hosts is None or "agy" in hosts)
            and not any("agy" in record["hosts"] for record in data["units"].values())):
        try:
            adapter(paths, data, None, "agy").check_mounts()
        except (HubError, OSError):
            fail(None, "agy", "Unowned or inaccessible AGY skill root")
    scanned = set()
    for name, record in data["units"].items():
        if unit and name != unit:
            continue
        for host in (hosts if unit and hosts else record["hosts"]):
            if hosts is not None and host not in hosts:
                continue
            binding = record["hosts"].get(host)
            if binding is None:
                fail(name, host, "Unit not bound to host")
                continue
            if name in catalog_items and not config.supported(catalog_items[name]):
                fail(name, host, "Unsupported platform; uninstall")
                continue
            try:
                inspect(paths, data, name, host, binding)
                directory = Path(binding["install_dir"])
                spec = binding["spec_snapshot"]
                revision = paths.revisions(name) / binding["rev_id"]
                if not spec.get("runtime") and directory not in scanned:
                    check_revision(revision, directory, name, record, binding)
                    scanned.add(directory)
                dependencies(spec, directory)
                if (live and binding["status"] == "enabled"
                        and pending is None and not data["pending_cleanup"]):
                    cwd = directory if record["trust"] == "own" else None
                    for server in spec["mcp_servers"]:
                        smoke.check(server, paths.env(), cwd, timeout)
                report.results.append(dict(unit=name, host=host, status="PASS"))
            except (HubError, OSError, RuntimeError, KeyError, TypeError, AttributeError) as exc:
                message = str(exc) if isinstance(exc, HubError) else "Cannot inspect installation"
                fail(name, host, message)
    if not report.results and not state.home_matches(paths, data):
        report.fail(HubError(8, "Ledger is bound to a different user home"))
    return report


def check_revision(revision, directory, name, record, binding, *, full=False):
    """Inspect the selection for doctor and the entire retained revision before activation."""
    if binding["spec_snapshot"].get("runtime"):
        runtime.check(revision, directory, record, binding)
        builder.tree_check(directory, lint=True, link_root=directory)
        return
    venv = None
    if record["type"] == "bundle":
        manifest = binding["spec_snapshot"].get("manifest") or binding["source"].get(
            "manifest", "skill-bundle.toml")
        path = inside(directory, manifest)
        parsed = config.manifest(path, name, record["trust"],
                                 local_roots={directory, revision, path.parent})
        virtual = binding["spec_snapshot"].get("venv")
        if virtual and virtual == parsed.get("build", {}).get("venv"):
            venv = builder.built_venv(directory, parsed, record["trust"])
    builder.tree_check(revision if full else directory, lint=True, venv=venv, link_root=directory)
