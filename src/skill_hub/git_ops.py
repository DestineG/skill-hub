"""Git transport. Never forward raw git diagnostics, hooks or external diff drivers."""

import json
import os
import subprocess
import tomllib
from pathlib import Path

from .models import HubError, require
from .paths import inside, relative, resolve_command
from .security import SHA, check_url, lint_diff, lint_document, lint_text


def git(*args, cwd=None, errors="strict"):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")
           or k in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM")}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_ALLOW_PROTOCOL="file:https")
    program = resolve_command("git")
    require(program, 6, "Git executable missing")
    try:
        return subprocess.run(
            [program, "-c", f"core.hooksPath={os.devnull}", "-c", "core.autocrlf=false",
             "-c", "fetch.recurseSubmodules=false", *args],
            cwd=cwd, env=env, check=True, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=120,
        ).stdout.decode("utf-8", errors=errors)
    except (OSError, UnicodeError, subprocess.SubprocessError):
        raise HubError(6, "Git operation failed") from None


def resolve(source):
    if "commit" in source:
        return source["commit"]
    ref = source.get("ref", "HEAD")
    refs = [f"refs/heads/{ref}", f"refs/tags/{ref}^{{}}", f"refs/tags/{ref}", ref]
    lines = git("ls-remote", "--exit-code", "--", source["url"], *refs).splitlines()
    found = {key: sha for sha, key in (line.split("\t") for line in lines)}
    for key in refs:
        if key in found and SHA.fullmatch(found[key]):
            return found[key]
    raise HubError(6, "Cannot resolve Git reference")


def checkout(source, sha, directory):
    git("init", "--quiet", cwd=directory)
    git("fetch", "--quiet", "--no-tags", "--depth=1", "--", source["url"], sha, cwd=directory)
    git("checkout", "--quiet", "--detach", sha, cwd=directory)
    require(git("rev-parse", "HEAD", cwd=directory).strip() == sha, 6, "Revision mismatch")


def flattened_link_targets(directory):
    """With core.symlinks=false, only the index distinguishes links from text files."""
    entries = git("ls-files", "--stage", "-z", cwd=directory, errors="surrogateescape")
    for entry in entries.split("\0"):
        if entry.startswith("120000 "):
            path = directory / entry.split("\t", 1)[1]
            if not path.is_symlink():
                yield Path(os.fsdecode(path.read_bytes()))


def _object(sha, source, *, manifest=False):
    path = relative(source.get("subpath", "."))
    if manifest:
        path /= relative(source.get("manifest", "skill-bundle.toml"))
    return f"{sha}:{path.as_posix()}" if path.parts else f"{sha}^{{tree}}"


def _skill_paths(directory, source, bundle):
    """Read the pinned manifest, independent of the installed working copy."""
    base = relative(source.get("subpath", "."))
    if not bundle:
        return {base.as_posix()}
    obj = _object(source["commit"], source, manifest=True)
    try:
        manifest = tomllib.loads(git("cat-file", "blob", obj, cwd=directory))
        return {(base / relative(skill["path"])).as_posix() for skill in manifest["skills"]}
    except (ValueError, KeyError, TypeError):
        raise HubError(2, "Invalid manifest for review") from None


def _mount_changes(directory, before, after, bundle):
    """A change to a selector or to manifest contents can expose unchanged blobs."""
    old = _skill_paths(directory, before, bundle)
    new = _skill_paths(directory, after, bundle)
    # Read the actual checkout independently of Git diff heuristics, attributes
    # and hunk boundaries. Include unchanged files in newly selected trees.
    targets = set(new)
    if bundle:
        base = relative(after.get("subpath", "."))
        targets.add((base / relative(after.get("manifest", "skill-bundle.toml"))).as_posix())
    entries = git("--literal-pathspecs", "ls-files", "-s", "-z", "--", *sorted(targets), cwd=directory)
    for entry in entries.split("\0"):
        if not entry:
            continue
        metadata, name = entry.split("\t", 1)
        lint_text(name, document=True)
        if metadata.startswith("160000 "):  # Uninitialized submodule, no blob to read.
            continue
        lint_document(inside(directory, name).read_bytes().decode("utf-8", errors="replace"))
    if old == new:
        return
    empty = git("mktree", cwd=directory).strip()
    if old - new:
        yield before["commit"], empty, sorted(old - new)
    if new - old:
        yield empty, after["commit"], sorted(new - old)


def _fetch_previous(directory, before, after):
    old, new = before["commit"], after["commit"]
    require(SHA.fullmatch(old) and SHA.fullmatch(new), 5, "Invalid review revision")
    check_url(before["url"], source=True)
    if old != new:
        # Installed revisions contain no Git objects. Compare the two recorded
        # pins in the isolated review checkout, even if the source URL changed.
        git("fetch", "--quiet", "--no-tags", "--depth=1", "--", before["url"], old,
            cwd=directory)


def _selector_changes(before, after, fields):
    """Changing a selector can change the installed code without changing HEAD."""
    diff = stat = ""
    for field in fields:
        if before.get(field) != after.get(field):
            stat += f"source.{field} changed\n"
            for sign, source in (("-", before), ("+", after)):
                if field in source:
                    diff += f"{sign}source.{field} = {json.dumps(source[field], ensure_ascii=False)}\n"
    return stat, diff


def compare(directory, before, after):
    """Describe an own update. Its content is trusted, so nothing here blocks the update.

    Returns None when the installed commit can no longer be fetched or read.
    """
    stat, diff = _selector_changes(before, after, ("url", "ref", "subpath", "manifest",
                                                   "skill_name", "runtime"))
    left, right = _object(before["commit"], before), _object(after["commit"], after)
    command = ["-c", f"core.attributesfile={os.devnull}", "-c", "core.quotepath=false", "diff",
               "--no-color", "--no-ext-diff", "--no-textconv"]
    try:
        _fetch_previous(directory, before, after)
        if left != right:
            diff += git(*command, left, right, "--", cwd=directory, errors="replace")
            stat += git(*command, "--stat=160,120", left, right, "--", cwd=directory, errors="replace")
    except HubError:
        return None
    result = {"from": before["commit"], "to": after["commit"], "stat": stat, "diff": diff}
    try:
        lint_diff(diff)
    except HubError:
        # The installed side may hold a literal that the new version removes.
        result.update(diff="", withheld="Possible secret literal, showing file names only")
    try:
        lint_text(stat, document=True)
    except HubError:
        result.update(stat="File names withheld\n", diff="", withheld="Possible secret literal")
    return result


def review(directory, before, after, *, bundle):
    old, new = before["commit"], after["commit"]
    _fetch_previous(directory, before, after)
    stat, diff = _selector_changes(before, after, ("url", "subpath", "manifest", "skill_name"))
    comparisons = [(_object(old, before), _object(new, after), [])]
    if bundle and before.get("manifest") != after.get("manifest"):
        comparisons.append((_object(old, before, manifest=True), _object(new, after, manifest=True), []))
    comparisons.extend(_mount_changes(directory, before, after, bundle))
    command = ["-c", f"core.attributesfile={os.devnull}", "--literal-pathspecs", "diff",
               "--text", "--no-color", "--no-ext-diff", "--no-textconv"]
    for left, right, paths in comparisons:
        if left != right:
            args = [left, right, "--", *paths]
            diff += git(*command, *args, cwd=directory, errors="replace")
            stat += git(*command, "--stat", *args, cwd=directory, errors="replace")
    lint_diff(diff)
    lint_text(stat, document=True)
    return {"from": old, "to": new, "stat": stat, "diff": diff}
