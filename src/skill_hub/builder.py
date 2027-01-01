"""Materialize a sanitized snapshot at its final, immutable path."""

import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

from . import config, fs_ops, git_ops, runtime
from .models import HOSTS, HubError, require
from .paths import inside, resolve_command
from .security import lint_bytes, lint_text


def dev_ignored(name):
    name = name.casefold()
    return name in (".git", "__pycache__", ".env") or name.startswith(".env.")


def _check_git_target(target):
    require(all(part.casefold() != ".git" for part in target.parts),
            5, "Symlink points to excluded metadata")


def _copy_dev_file(source, destination):
    # Lint the bytes being copied, before they reach hub storage.
    contents = Path(source).read_bytes()
    lint_bytes(contents)
    Path(destination).write_bytes(contents)
    shutil.copystat(source, destination)
    return destination


def tree_check(root, *, fingerprint=False, dev=False, lint=False, venv=None, git=False,
               link_root=None):
    """Keep one boundary for the whole walk, including links between siblings."""
    digest = hashlib.sha256() if fingerprint else None

    def visit(folder):
        for item in sorted(folder.iterdir(), key=lambda p: p.name):
            if (git and item.name.casefold() == ".git") or (dev and dev_ignored(item.name)):
                continue
            if fs_ops.indirect(item.lstat()):
                target = item.resolve(strict=True)
                require(target.is_relative_to(boundary), 5, "Unsafe source link")
                if git:
                    _check_git_target(target.relative_to(boundary))
                require(target.is_file(), 5, "Unsafe source link")
                if dev:
                    require(not any(dev_ignored(p) for p in target.relative_to(boundary).parts),
                            5, "Link to excluded development file")
            directory = item.is_dir()
            if directory and item == venv and (item / "pyvenv.cfg").is_file():
                fs_ops.plain(item, item / "pyvenv.cfg")
                continue
            if lint:
                lint_text(item.relative_to(root).as_posix(), document=True)
            if not directory:
                require(item.is_file(), 5, "Invalid source file")
                if lint:
                    lint_bytes(item.read_bytes())
            if digest is not None:
                digest.update(b"D" if directory else b"F")
                digest.update(os.fsencode(item.relative_to(root).as_posix()) + b"\0")
                if not directory:
                    with item.open("rb") as stream:
                        digest.update(hashlib.file_digest(stream, "sha256").digest())
            if directory:
                visit(item)

    try:
        boundary = (link_root or root).resolve(strict=True)
        visit(root)
    except (RuntimeError, OSError):
        raise HubError(5, "Cannot safely inspect source tree") from None
    return digest.hexdigest() if digest is not None else None


def dev_digest(directory):
    return tree_check(directory, fingerprint=True, dev=True)


def dev_root(value, paths, hosts=HOSTS, *, supplied=False):
    def check_overlap(dev):
        for root in paths.managed_roots(hosts):
            managed = root.resolve()
            require(not dev.is_relative_to(managed) and not managed.is_relative_to(dev),
                    5, "Development source overlaps hub storage or a managed host directory")

    try:
        path = Path(value).absolute()
        code = 3 if supplied else 5
        fs_ops.check_path(path.parent, code=code)
        if fs_ops.indirect(fs_ops.info(path)):
            # A direct alias into managed storage remains a security violation.
            if supplied and fs_ops.link(path):
                check_overlap(fs_ops.link_target(path))
            raise HubError(code, "Development source was redirected")
        dev = path.resolve()
        check_overlap(dev)
    except (OSError, RuntimeError, ValueError):
        raise HubError(5, "Cannot safely resolve development source") from None
    require(dev.is_dir(), 6, "Development directory does not exist")
    return dev


def dev_directory(dev, item, paths, hosts=HOSTS):
    require(dev_root(dev, paths, hosts) == dev, 5, "Development source was redirected")
    src = item["source"]
    directory = inside(dev, src.get("subpath", "."))
    if not directory.is_dir():
        # --dev may point directly at the unit inside a monorepo.
        marker = "SKILL.md" if item["type"] == "skill" else src.get("manifest", "skill-bundle.toml")
        require(inside(dev, marker).is_file(), 6, "Missing source subpath")
        return dev
    directory = dev_root(directory, paths, hosts)
    require(directory.is_relative_to(dev), 5, "Development subpath was redirected")
    return directory


def checkout(root, item, sha):
    git_ops.checkout(item["source"], sha, root)
    return selected(root, item)


def selected(root, item):
    """Check and return the unit's own subtree of an existing checkout."""
    src = item["source"]
    directory = inside(root, src.get("subpath", "."))
    fs_ops.plain(root, directory)
    require(all(part.casefold() != ".git" for part in directory.relative_to(root).parts),
            5, "Git metadata cannot be installed")
    require(directory.is_dir(), 6, "Missing source subpath")
    tree_check(directory, lint=True, git=True)
    for target in git_ops.flattened_link_targets(directory):
        _check_git_target(target)
    return directory


@contextmanager
def prepared_source(paths, name, item, sha, dev, hosts):
    """Finish isolated source checks before reserving permanent storage."""
    if dev is not None:
        source = dev_directory(dev, item, paths, hosts)
        tree_check(source, dev=True, lint=True)
        if "runtime" in item["source"]:
            # Check the original paths before copytree flattens development links.
            runtime.inputs(source, item["source"]["runtime"])
        yield dev, source
        return
    with tempfile.TemporaryDirectory(prefix="shub-source-") as tmp:
        base = Path(tmp)
        source = checkout(base, item, sha)
        if item["type"] == "skill" and "runtime" in item["source"]:
            runtime.inputs(source, item["source"]["runtime"])
        if source != base and item["trust"] == "third_party" and item["type"] == "bundle":
            # Check launcher references to repository-local files before discarding siblings.
            read_manifest(source, name, item, base)
        yield base, source


def same_files(source, directory, *, contents):
    """Whether every source file is still installed. Files added at run time are fine."""
    for path in source.rglob("*"):
        rel = path.relative_to(source)
        if rel.parts[0].casefold() == ".git" or path.is_dir():
            continue
        target = directory / rel
        if not target.is_file() or (contents and target.read_bytes() != path.read_bytes()):
            return False
    return True


def populate(root, base, source, *, dev, target_subdir=None):
    require(target_subdir in (None, "skill"), 5, "Invalid runtime layout")
    directory = root / (source.relative_to(base) if target_subdir is None else target_subdir)
    if dev:
        shutil.copytree(source, directory, dirs_exist_ok=True, copy_function=_copy_dev_file,
                        ignore=lambda _, names: {name for name in names if dev_ignored(name)})
    else:
        shutil.copytree(source, directory, dirs_exist_ok=True, symlinks=True,
                        ignore=lambda _, names: {name for name in names if name.casefold() == ".git"})
    require(directory.is_dir(), 6, "Missing source subpath")
    return directory


def run_build(directory, build, variables, env):
    cwd = inside(directory, build.get("workdir", "."))
    require(cwd.is_dir(), 6, "Missing build directory")
    steps = []
    if "venv" in build:
        venv = inside(directory, build["venv"])
        require(not venv.exists(), 5, "Build venv must be new")
        steps.append([sys.executable, "-B", "-m", "venv", str(venv)])
    steps.extend([expand(s, variables) for s in step] for step in build["steps"])
    for cmd in steps:
        try:
            program = cwd / cmd[0] if os.path.dirname(cmd[0]) else cmd[0]
            cmd[0] = resolve_command(program, path=env.get("PATH"))
            require(cmd[0], 6, "Build executable missing")
            subprocess.run(cmd, shell=False, cwd=cwd, env=env,
                           timeout=build.get("timeout_sec", 120),
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, check=True)
        except (subprocess.SubprocessError, OSError):
            raise HubError(6, "Build step failed") from None
    for path in build["artifacts"]:
        require(inside(directory, path).exists(), 6, "Missing build artifact")


def expand(value, variables):
    def lookup(match):
        require(match[1] in variables, 2, "Undefined build variable")
        return variables[match[1]]
    return re.sub(r"\$\{(\w+)\}", lookup, value)


def read_manifest(directory, name, item, revision):
    manifest = inside(directory, item["source"].get("manifest", "skill-bundle.toml"))
    return config.manifest(manifest, name, item["trust"],
                           local_roots={directory, revision, manifest.parent})


def built_venv(directory, data, trust):
    virtual = data.get("build", {}).get("venv")
    if trust != "own" or not virtual:
        return None
    candidate = inside(directory, virtual)
    # Mounted skill contents must always be inspected.
    if candidate.is_relative_to(directory / "skills"):
        return None
    for skill in data["skills"]:
        folder = inside(directory, skill["path"])
        if candidate.is_relative_to(folder) or folder.is_relative_to(candidate):
            return None
    return candidate


def snapshot(paths, name, item, directory, build_allowed, *, revision=None):
    src = item["source"]
    if item["type"] == "skill":
        data = {"skills": [{"name": src.get("skill_name", name), "path": "."}], "mcp_servers": []}
    else:
        data = read_manifest(directory, name, item, revision or directory)
    variables = {"PYTHON": sys.executable, "INSTALL_DIR": directory.as_posix()}
    build = data.get("build", {})
    if "venv" in build:
        folder = inside(directory, build["venv"]) / ("Scripts" if os.name == "nt" else "bin")
        variables.update(VENV_BIN=folder.as_posix(),
                         VENV_PYTHON=(folder / ("python.exe" if os.name == "nt" else "python")).as_posix())
    for entry in data["skills"]:
        inside(directory, entry["path"])
    for artifact in build.get("artifacts", []):
        inside(directory, artifact)
    venv = None
    if build and build_allowed:
        run_build(directory, build, variables, paths.env())
        venv = built_venv(directory, data, item["trust"])
        # Scan all output, keeping link targets inside the selected subtree.
        tree_check(revision or directory, lint=True, venv=venv, link_root=directory)
    for entry in data["skills"]:
        folder = inside(directory, entry["path"])
        inside(directory, (folder / "SKILL.md").relative_to(directory).as_posix())
        config.check_skill(folder, entry["name"])
    for server in data["mcp_servers"]:
        server["id"] = f"shub-{name}--{server['name']}"
        if server["transport"] == "stdio":
            for value in [server["command"], *server["args"]]:
                if any(p in value for p in ("${INSTALL_DIR}", "${VENV_BIN}", "${VENV_PYTHON}")):
                    require(".." not in re.split(r"[/\\]", value), 5, "Unsafe command path")
            server["command"] = expand(server["command"], variables)
            server["args"] = [expand(arg, variables) for arg in server["args"]]
    spec = {"skills": data["skills"], "mcp_servers": data["mcp_servers"],
            "venv": build["venv"] if venv else None, "runtime": None,
            "manifest": src.get("manifest", "skill-bundle.toml") if item["type"] == "bundle" else None,
            "requires": data.get("requires", {}), "requires_cli": item.get("requires_cli", []),
            "artifacts": build.get("artifacts", [])}
    if "runtime" in src:
        require(item["type"] == "skill" and item["trust"] == "own", 5, "Invalid runtime owner")
        rt, lock, timeout = runtime.inputs(directory, src["runtime"])
        spec["runtime"] = rt
        if build_allowed:
            before = tree_check(directory, fingerprint=True, lint=True, link_root=directory)
            spec["runtime_receipt_sha256"] = runtime.provision(
                paths, revision, directory, rt, lock, timeout)
            require(tree_check(directory, fingerprint=True, lint=True, link_root=directory) == before,
                    5, "Runtime build modified the mounted skill")
    return spec
