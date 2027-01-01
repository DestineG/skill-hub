"""Check a local folder with the rules install applies, before it is registered."""

import os
import shutil
import tempfile
from pathlib import Path

from . import builder, config, fs_ops, git_ops, runtime
from .models import HubError, Report, require
from .paths import inside
from .security import identifier, lint_bytes, lint_text, redact

# Folders that only matter on the author's computer.
LOCAL = frozenset({
    ".git", "__pycache__", ".venv", "node_modules", ".work", ".local", ".pytest_cache",
    ".ruff_cache", ".browser-tools", "credentials", "sessions",
})


def _local(name):
    return name.casefold() in LOCAL or name.casefold().startswith(".env")


def _local_part(rel):
    parts = rel.split("/")
    for number, name in enumerate(parts, 1):
        if _local(name):
            return "/".join(parts[:number])
    return None


def _listed(folder, *flags):
    names = git_ops.git("ls-files", "-z", *flags, cwd=folder, errors="surrogateescape")
    # A nested repository is listed as a directory and is never published.
    return {name for name in names.split("\0") if name and not name.endswith("/")}


def _walk(folder):
    for base, folders, files in os.walk(folder):
        # Links and local folders are named but never entered.
        stops = [name for name in folders
                 if _local(name) or fs_ops.indirect((Path(base) / name).lstat())]
        folders[:] = [name for name in folders if name not in stops]
        for name in [*files, *stops]:
            yield (Path(base) / name).relative_to(folder).as_posix()


def published(folder):
    """Return the files a Git install would receive, and the local ones left out."""
    try:
        tracked = _listed(folder)
        others = _listed(folder, "--others", "--exclude-standard")
    except HubError:
        tracked, others = set(), set()
    others = others if tracked or others else set(_walk(folder))
    # Report a local folder once, not each of its files.
    skipped = {name: _local_part(name) for name in others}
    kept = {name for name in others if skipped[name] is None}
    return sorted(tracked | kept), sorted(set(filter(None, skipped.values())))


def _copy(source, target):
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target, follow_symlinks=False)


def run(paths, args):
    report = Report()
    folder = Path(args.folder).resolve()
    require(folder.is_dir(), 2, "Folder does not exist")
    kind = args.type or ("bundle" if (folder / "skill-bundle.toml").is_file() else "skill")
    name = identifier(args.name or folder.name, skill=kind == "skill")
    item = {"type": kind, "trust": args.trust, "source": {}}
    if kind == "skill":
        item["source"]["skill_name"] = name
        if args.trust == "own" and (folder / "skill-runtime.toml").is_file():
            item["source"]["runtime"] = "skill-runtime.toml"

    def attempt(check, path, action, *values, **options):
        try:
            return action(*values, **options)
        except HubError as error:
            report.fail(error, check=check, path=redact(path))
        except (OSError, UnicodeError):
            report.fail(HubError(2, "Missing or unreadable file"), check=check, path=redact(path))

    files, skipped = published(folder)
    with tempfile.TemporaryDirectory(prefix="shub-check-") as tmp:
        root = Path(tmp).resolve()
        for rel in files:
            source = folder / rel
            if not fs_ops.exists_raw(source):
                continue
            attempt("files", rel, lint_text, rel, document=True)
            attempt("files", rel, _copy, source, root / rel)
            if (root / rel).is_file() and not (root / rel).is_symlink():
                attempt("files", rel, lambda path=root / rel: lint_bytes(path.read_bytes()))
        attempt("files", ".", builder.tree_check, root, git=True)
        if kind == "skill":
            attempt("skill", "SKILL.md", config.check_skill, root, name)
            if "runtime" in item["source"]:
                spec = attempt("runtime", "skill-runtime.toml", config.runtime_manifest,
                               root / "skill-runtime.toml")
                if spec:
                    attempt("runtime", spec["lock"], lambda: runtime.validate_lock(
                        root, inside(root, spec["lock"])))
        else:
            data = attempt("manifest", "skill-bundle.toml", builder.read_manifest,
                           root, name, item, root)
            for entry in data["skills"] if data else []:
                attempt("skill", entry["path"], lambda entry=entry: config.check_skill(
                    inside(root, entry["path"]), entry["name"]))
        if not report.errors:
            # The steps above name the file at fault. Install's own code has the last word.
            attempt("install", ".", builder.snapshot, paths, name, item, root, False)
    report.results.append(dict(name=name, type=kind, trust=args.trust,
                               status="FAIL" if report.errors else "PASS",
                               skipped=[redact(rel) for rel in skipped]))
    return report
