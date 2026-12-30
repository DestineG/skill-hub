"""Static inputs, provisioning and read-only checks for own Python skills."""

import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from . import config, fs_ops
from .models import HubError, require
from .paths import inside, resolve_command
from .security import lint_bytes


_PIN = re.compile(
    r"(?P<name>[a-z0-9](?:[a-z0-9._-]*[a-z0-9])?)==v?(?:(?P<epoch>[0-9]+)!)?"
    r"(?P<release>[0-9]+(?:\.[0-9]+)*)"
    r"(?:[-_.]?(?P<pre_l>alpha|a|beta|b|preview|pre|c|rc)[-_.]?(?P<pre_n>[0-9]*))?"
    r"(?:-(?P<post_n1>[0-9]+)|[-_.]?(?P<post_l>post|rev|r)[-_.]?(?P<post_n2>[0-9]*))?"
    r"(?:[-_.]?(?P<dev_l>dev)[-_.]?(?P<dev_n>[0-9]*))?"
    r"(?:\+(?P<local>[a-z0-9]+(?:[-_.][a-z0-9]+)*))?", re.I | re.ASCII)
_PRE_CANON = {"alpha": "a", "a": "a", "beta": "b", "b": "b",
              "preview": "rc", "pre": "rc", "c": "rc", "rc": "rc"}
_HASH = re.compile(r"--hash=sha256:[a-fA-F0-9]{64}")
_OPERAND = (r"(?:python_version|python_full_version|os_name|sys_platform|platform_release|"
            r"platform_system|platform_version|platform_machine|platform_python_implementation|"
            r"""implementation_name|implementation_version|extra|"[a-zA-Z0-9 ._*,+!-]*"|'[a-zA-Z0-9 ._*,+!-]*')""")
_COMPARISON = re.compile(
    rf"{_OPERAND}[ \t]*(?:===|==|!=|~=|>=|<=|<|>|\b(?:not[ \t]+)?in\b)[ \t]*{_OPERAND}")
_COMMENT = re.compile(r"(?:^|[ \t]+)#", re.ASCII)


def _valid_marker(marker):
    """Accept comparisons joined by and/or, including balanced groups."""
    depth = 0
    while True:
        marker = marker.lstrip()
        while marker.startswith("("):
            depth += 1
            marker = marker[1:].lstrip()
        match = _COMPARISON.match(marker)
        if not match:
            return False
        marker = marker[match.end():].lstrip()
        while marker.startswith(")"):
            depth -= 1
            if depth < 0:
                return False
            marker = marker[1:].lstrip()
        if not marker:
            return depth == 0
        join = re.match(r"(?:and|or)\b", marker)
        if not join:
            return False
        marker = marker[join.end():]


def _bounded_int(text):
    require(len(text) <= 18, 5, "Invalid runtime lockfile version")
    return int(text)


def _version_key(match):
    # Canonicalize PEP 440 epoch, release, pre/post/dev, and local segments.
    release = [_bounded_int(part) for part in match["release"].split(".")]
    while len(release) > 1 and release[-1] == 0:
        release.pop()
    pre = (_PRE_CANON[match["pre_l"].lower()], _bounded_int(match["pre_n"] or "0")) if match["pre_l"] else None
    if match["post_n1"] is not None:
        post = _bounded_int(match["post_n1"])
    elif match["post_l"]:
        post = _bounded_int(match["post_n2"] or "0")
    else:
        post = None
    dev = _bounded_int(match["dev_n"] or "0") if match["dev_l"] else None
    local = (tuple(_bounded_int(seg) if seg.isdigit() else seg.lower()
                   for seg in re.split(r"[-_.]", match["local"]))
             if match["local"] else None)
    return (_bounded_int(match["epoch"] or "0"), tuple(release), pre, post, dev, local)


def validate_lock(skill_dir, lock_path):
    fs_ops.plain(skill_dir, lock_path)
    require(lock_path.is_file(), 5, "Missing runtime lockfile")
    try:
        raw = lock_path.read_bytes()
        lint_bytes(raw)
        text = raw.decode("utf-8").replace("\r\n", "\n")
    except (OSError, UnicodeError):
        raise HubError(5, "Unreadable runtime lockfile") from None
    require(not any(c not in " \t\n" and (c.isspace() or ord(c) < 32 or 127 <= ord(c) <= 159)
                    for c in text), 5, "Invalid runtime lockfile character")
    require(not re.search(r"https?://", text, re.I | re.ASCII), 5, "URLs prohibited in runtime lockfile")
    pins = {}
    pending = ""
    found = False
    for row in text.split("\n"):
        continued = row.endswith("\\")
        if pending or continued:
            require(not _COMMENT.search(row) and (row[:-1] if continued else row).strip(" \t"),
                    5, "Invalid runtime lockfile continuation")
        if continued:
            pending += row[:-1] + " "
            continue
        line = (pending + _COMMENT.split(row, maxsplit=1)[0]).strip(" \t")
        pending = ""
        if not line:
            continue
        requirement, *hashes = re.split(r"[ \t]+(?=--hash=)", line)
        pin, sep, marker = requirement.partition(";")
        pin = pin.strip(" \t")
        match = _PIN.fullmatch(pin)
        require(match and (not sep or _valid_marker(marker))
                and hashes and all(_HASH.fullmatch(token) for token in hashes)
                and "git+" not in line.lower() and not re.search(r"(?:^|[ \t])-(?!-hash=)", line),
                5, "Expected a hash-pinned runtime requirement")
        version = _version_key(match)
        if not sep:
            name = re.sub(r"[-_.]+", "-", match["name"]).lower()
            require(pins.setdefault(name, version) == version, 5, "Conflicting runtime pins")
        found = True
    require(found and not pending, 5, "Empty or incomplete runtime lockfile")
    return fs_ops.digest(raw)


def inputs(directory, manifest_rel):
    require(not any(fs_ops.exists_raw(directory / p) for p in (".venv", ".runtime")),
            5, "Runtime must be outside the mounted skill")
    manifest = inside(directory, manifest_rel)
    fs_ops.plain(directory, manifest)
    require(manifest.is_file(), 5, "Missing runtime manifest")
    rt = config.runtime_manifest(manifest)
    lock = inside(directory, rt["lock"])
    spec = dict(manifest=manifest_rel, manifest_sha256=fs_ops.digest(manifest.read_bytes()),
                kind=rt["kind"], lock=rt["lock"], lock_sha256=validate_lock(directory, lock),
                python=rt["python"], verify_imports=rt["verify_imports"])
    return spec, lock, rt["timeout_sec"]


def check_inputs(directory, expected):
    try:
        current, _, _ = inputs(directory, expected["manifest"])
    except (HubError, OSError) as exc:
        raise HubError(5, "Invalid runtime inputs") from exc
    require(current == expected, 6, "Runtime inputs changed")


_PYTHON = "Scripts/python.exe" if os.name == "nt" else "bin/python"
_VENV = ".runtime/venv"
_PROBE = """import contextlib, importlib, json, platform, sys
origins = []
with contextlib.redirect_stdout(sys.stderr):
    for name in %r:
        mod = importlib.import_module(name)
        origins.append(mod.__spec__.origin or getattr(mod, "__file__", None))
print(json.dumps(dict(python_version=platform.python_version(), platform=sys.platform,
                      machine=platform.machine(), origins=origins)))
"""


def _verified_files(revision, imports, origins):
    require(isinstance(origins, list) and len(origins) == len(imports), 6, "Invalid runtime probe")
    venv = revision / _VENV
    fs_ops.plain(revision, venv)
    files = {}
    try:
        root = venv.resolve(strict=True)
        for origin in origins:
            if origin == "built-in":
                continue
            require(isinstance(origin, str), 6, "Missing runtime module origin")
            target = Path(origin)
            require(target.is_absolute() and target.is_relative_to(venv),
                    6, "Runtime module outside venv")
            fs_ops.plain(venv, target)
            require(target.resolve(strict=True).is_relative_to(root) and target.is_file(),
                    6, "Invalid runtime module file")
            files[target.relative_to(revision).as_posix()] = fs_ops.digest(target.read_bytes())
    except (OSError, RuntimeError, ValueError) as exc:
        raise HubError(6, "Invalid runtime module file") from exc
    require(files or not imports, 6, "No verifiable runtime modules")
    return dict(sorted(files.items()))


def _receipt_fields(spec):
    return dict(schema_version=1, kind=spec["kind"], manifest_path=spec["manifest"],
                manifest_sha256=spec["manifest_sha256"], lock_path=spec["lock"],
                lock_sha256=spec["lock_sha256"], python_spec=spec["python"],
                verified_imports=spec["verify_imports"], venv_rel=_VENV,
                python_rel=f"{_VENV}/{_PYTHON}", platform=sys.platform)


def _interpreter(venv):
    # POSIX venv interpreters commonly point outside the venv. Only the leaf may do so.
    python = venv / _PYTHON
    fs_ops.plain(venv, python if os.name == "nt" else python.parent)
    require(python.is_file() and python.stat().st_size > 0
            and (os.name == "nt" or os.access(python, os.X_OK)), 6, "Invalid runtime interpreter")
    return python


def _integrity(revision):
    venv = revision / _VENV
    cfg = venv / "pyvenv.cfg"
    fs_ops.plain(revision.parent, cfg)
    require(cfg.is_file(), 6, "Missing runtime configuration")
    raw = cfg.read_bytes()
    require(raw.strip(), 6, "Empty runtime configuration")
    for line in raw.splitlines():
        key, _, value = line.partition(b"=")
        require(key.strip().lower() != b"include-system-site-packages" or value.strip().lower() != b"true",
                6, "System site packages enabled")
    python = _interpreter(venv)
    fields = dict(pyvenv_cfg_sha256=fs_ops.digest(raw))
    if os.name != "nt":
        python = python.resolve(strict=True)
        fields["python_realpath"] = str(python)
    fields["python_sha256"] = fs_ops.digest(python.read_bytes())
    return fields


def provision(paths, revision, directory, spec, lock, timeout):
    require(revision is not None and directory == revision / "skill", 5, "Invalid runtime layout")
    env = {k: v for k, v in paths.env().items()
           if not k.upper().startswith(("UV_", "PIP_", "PYTHON"))
           and k.upper() not in {"VIRTUAL_ENV", "XDG_CACHE_HOME", "CONDA_PREFIX", "POETRY_ACTIVE"}}
    uv = resolve_command("uv", path=env.get("PATH"))
    require(uv, 6, "Required binary missing: uv")
    folder = revision / ".runtime"
    require(not fs_ops.exists_raw(folder), 5, "Runtime directory must be new")
    folder.mkdir()

    def run(args, *, capture=False):
        try:
            return subprocess.run(args, shell=False, env=env, cwd=folder, timeout=timeout,
                                  stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
                                  check=True).stdout
        except (OSError, subprocess.SubprocessError):
            raise HubError(6, "Runtime provisioning failed") from None

    with tempfile.TemporaryDirectory(prefix="shub-uv-cache-") as cache_dir:
        env.update(UV_NO_PROJECT="1", UV_NO_CONFIG="1", UV_PYTHON_DOWNLOADS="never",
                   UV_NO_CACHE="1", UV_CACHE_DIR=cache_dir, XDG_CACHE_HOME=cache_dir,
                   PYTHONDONTWRITEBYTECODE="1")
        venv = folder / "venv"
        run([uv, "venv", "--no-project", "--no-config", "--no-cache", "--python",
             spec["python"], str(venv)])
        integrity = _integrity(revision)
        python = str(venv / _PYTHON)
        run([uv, "pip", "install", "--no-config", "--no-cache", "--python", python,
             "--require-hashes", "--only-binary", ":all:", "--no-deps", "-r", str(lock)])
        output = run([python, "-I", "-B", "-c", _PROBE % spec["verify_imports"]], capture=True)
    try:
        probe = json.loads(output)
    except (ValueError, RecursionError):
        raise HubError(6, "Invalid runtime probe") from None
    require(isinstance(probe, dict) and probe.get("platform") == sys.platform and
            all(isinstance(probe.get(k), str) for k in ("python_version", "machine")),
            6, "Invalid runtime probe")
    files = _verified_files(revision, spec["verify_imports"], probe.get("origins"))
    receipt = dict(_receipt_fields(spec), **integrity, verified_files=files,
                   python_version=probe["python_version"],
                   machine=probe["machine"], built_at=datetime.now(timezone.utc).isoformat())
    raw = (json.dumps(receipt, indent=2) + "\n").encode()
    fs_ops.plain(revision, folder)
    fs_ops.atomic(folder / "receipt.json", raw)
    digest = fs_ops.digest(raw)
    _verify(revision, directory, dict(runtime=spec, runtime_receipt_sha256=digest))
    return digest


def _verify(revision, directory, spec):
    require(directory == revision / "skill", 5, "Invalid runtime layout")
    fs_ops.plain(revision.parent, directory)
    require(directory.is_dir() and {p.name for p in revision.iterdir()} == {"skill", ".runtime"},
            5, "Invalid runtime revision")
    folder = revision / ".runtime"
    venv = folder / "venv"
    path = folder / "receipt.json"
    for entry in (venv, path):
        fs_ops.plain(revision, entry)
    require(folder.is_dir() and {p.name for p in folder.iterdir()} == {"venv", "receipt.json"}
            and venv.is_dir() and path.is_file(), 6, "Invalid runtime directory")
    rt = spec["runtime"]
    check_inputs(directory, rt)
    raw = path.read_bytes()
    receipt = json.loads(raw.decode("utf-8"))
    require(isinstance(receipt, dict) and type(receipt.get("schema_version")) is int
            and all(receipt.get(k) == v for k, v in _receipt_fields(rt).items())
            and fs_ops.digest(raw) == spec.get("runtime_receipt_sha256"),
            6, "Runtime receipt changed")
    require(all(receipt.get(k) == v for k, v in _integrity(revision).items()),
            6, "Runtime configuration or interpreter changed")
    files = receipt.get("verified_files")
    require(isinstance(files, dict) and bool(files) == bool(rt["verify_imports"]),
            6, "Invalid verified runtime files")
    for rel, digest in files.items():
        require(rel.startswith(_VENV + "/"), 6, "Invalid runtime module path")
        target = inside(venv, rel.removeprefix(_VENV + "/"))
        fs_ops.plain(venv, target)
        require(target.relative_to(revision).as_posix() == rel and target.is_file()
                and fs_ops.digest(target.read_bytes()) == digest, 6, "Runtime module changed")


def check(revision, directory, record, binding):
    require(record["type"] == "skill" and record["trust"] == "own", 5, "Invalid runtime owner")
    try:
        _verify(revision, directory, binding["spec_snapshot"])
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        raise HubError(6, "Invalid runtime installation") from None


def runtime_ready(revision, directory, spec):
    try:
        _verify(revision, directory, spec)
        return True
    except (HubError, OSError, ValueError, TypeError, KeyError, RecursionError):
        return False
