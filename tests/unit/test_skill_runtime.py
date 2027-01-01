"""Offline tests for isolated, own-skill Python runtimes."""

import json
import os
import stat
import subprocess
import sys
import venv
from pathlib import Path
from unittest.mock import patch

from support import Sandbox, publish, skill, write
from skill_hub import builder, config, doctor, fs_ops, runtime, state
from skill_hub.models import HubError
from skill_hub.paths import resolve_command


SOURCE = 'subpath = "pkg"\nruntime = "skill-runtime.toml"'
MANIFEST = '''schema_version = 1
kind = "python-uv"
python = ">=3.11, <3.14"
lock = "requirements.lock"
'''
HASH = "--hash=sha256:" + "ab12" * 16
LOCK = f'''# generated pins
example-pkg==1.0.0 ; python_version >= "3.10" \\
    {HASH} \\
    {HASH.replace("ab", "AB")}

second_pkg==1!2.0rc1.post2+local {HASH}
'''


class RuntimeInputs(Sandbox):
    def test_catalog(self):
        self.catalog(source=SOURCE)
        self.assertEqual(config.catalog(self.cat)["demo"]["source"]["runtime"], "skill-runtime.toml")
        for options, code in ((dict(sha="a" * 40), 5), (dict(kind="bundle"), 2)):
            self.catalog(source=SOURCE, **options)
            self.invoke("catalog", code=code)
        for value in ("../x", "/abs", "C:/abs", "."):
            self.catalog(source=f'runtime = "{value}"')
            self.invoke("catalog", code=5)

    def test_manifest_defaults_and_options(self):
        path = write(self.repo / "runtime.toml", MANIFEST)
        rt = config.runtime_manifest(path)
        self.assertEqual((rt["verify_imports"], rt["timeout_sec"]), ([], 180))
        for timeout in (10, 600):
            write(path, MANIFEST + f'verify_imports=["a._b2", "c"]\ntimeout_sec={timeout}')
            self.assertEqual(config.runtime_manifest(path)["verify_imports"], ["a._b2", "c"])

    def test_bad_manifest(self):
        for old, new in (("= 1", "= 2"), ("= 1", "= true"), ("python-uv", "node"),
                         ("requirements.lock", "."), ("requirements.lock", "../outside"),
                         ("requirements.lock", "C:/outside")):
            with self.subTest(value=new), self.assertRaises(HubError):
                config.runtime_manifest(write(self.cat, MANIFEST.replace(old, new)))
        for value in ("-3.11", "/bin/python", "https://x", "3.11; echo x", "3.11|cmd", "3", "3.11,*"):
            with self.subTest(value=value), self.assertRaises(HubError):
                config.runtime_manifest(write(self.cat, MANIFEST.replace(">=3.11, <3.14", value)))
        for option in ('verify_imports = ["x..y"]', 'verify_imports = ["x;cmd"]',
                       "verify_imports = [1]", 'verify_imports = "json"',
                       "verify_imports = " + json.dumps(["a"] * 33), "timeout_sec = 9",
                       "timeout_sec = 601", "timeout_sec = true", 'timeout_sec = "10"',
                       'steps = [["python"]]', 'command = "run"'):
            with self.subTest(option=option), self.assertRaises(HubError):
                config.runtime_manifest(write(self.cat, MANIFEST + option))

    def test_python_specifier_only_allows_ascii_digits_and_horizontal_spacing(self):
        for value in (r">=\n3.11", ">=٣.١١", ">=\u00a03.11", r"3.11,\n<3.14", "3.11,<３.14"):
            with self.subTest(value=value), self.assertRaises(HubError) as error:
                config.runtime_manifest(write(self.cat, MANIFEST.replace(">=3.11, <3.14", value)))
            self.assertEqual(error.exception.code, 2)
        config.runtime_manifest(write(self.cat, MANIFEST.replace(">=3.11, <3.14", r">=\t3.11, < 3.14")))

    def test_lock_hashes_continuations_and_markers(self):
        marker = """(os_name == 'nt' or sys_platform not in "darwin,linux")"""
        path = write(self.repo / "lock", LOCK + f"name==1; {marker} {HASH}\n")
        self.assertEqual(runtime.validate_lock(self.repo, path), fs_ops.digest(path.read_bytes()))

    def test_strict_physical_lines_and_continuations(self):
        pin = f"name==1 {HASH}"
        path = write(self.repo / "lock", LOCK.replace("\n", "\r\n"))
        self.assertEqual(runtime.validate_lock(self.repo, path), fs_ops.digest(path.read_bytes()))
        for char in "\r\v\f\x1f\x7f\x85\u00a0\u2028\u2029":
            with self.subTest(char=char), self.assertRaises(HubError) as error:
                runtime.validate_lock(self.repo, write(path, pin + char + pin))
            self.assertEqual(error.exception.code, 5)
        for line in (f"name==1 \\\n# skip\n{HASH}", f"name==1 \\\n \t\n{HASH}",
                     f"name==1 \\\n{HASH} # comment", f"{pin} # comment \\",
                     f"name==1 \\ # comment\n{HASH}", f"{pin} \\", f"{pin} \\\n"):
            with self.subTest(line=line), self.assertRaises(HubError) as error:
                runtime.validate_lock(self.repo, write(path, line))
            self.assertEqual(error.exception.code, 5)

    def test_conflicts_use_normalized_names_and_allow_markers(self):
        path = self.repo / "lock"
        for first, second in (("httpx", "httpx"), ("Some._-pkg", "some-PKG")):
            with self.subTest(first=first), self.assertRaises(HubError) as error:
                runtime.validate_lock(self.repo, write(path, f"{first}==1 {HASH}\n{second}==2 {HASH}"))
            self.assertEqual(error.exception.code, 5)
        valid = (f"pkg==1\t{HASH}\t# first\npkg==1 {HASH}\n"
                 f"Lib_X==1; sys_platform == 'win32' {HASH}\nlib-x==2; sys_platform == 'linux' {HASH}")
        runtime.validate_lock(self.repo, write(path, valid))

    def test_unconditional_pins_compare_zero_padded_releases(self):
        path = self.repo / "lock"
        for suffix in ("", "rc1.post2.dev3+local.0"):
            pins = [f"demo=={version}{suffix} {HASH}" for version in ("1", "1.0", "1.0.0")]
            runtime.validate_lock(self.repo, write(path, "\n".join(pins)))
        for equiv in (
            ("1-1", "1.0.post1", "1.0.rev01", "1.0.r1"),
            ("1alpha1", "1.0a1", "1.0.a01"),
            ("1.0rc", "1.0c0", "1.0.preview0"),
            ("1.0dev", "1.0.dev0"),
            ("1.0+a_01", "1.0+a.1"),
        ):
            with self.subTest(equiv=equiv):
                pins = [f"demo=={version} {HASH}" for version in equiv]
                runtime.validate_lock(self.repo, write(path, "\n".join(pins)))
        for other in ("2.0", "1.0.1", "1!1.0", "1rc1", "1.post0", "1.dev0", "1+local.0"):
            with self.subTest(other=other), self.assertRaises(HubError) as error:
                runtime.validate_lock(self.repo, write(path, f"demo==1.0 {HASH}\ndemo=={other} {HASH}"))
            self.assertEqual(error.exception.code, 5)

    def test_bad_pins_and_hashes(self):
        path = self.repo / "lock"
        for line in ("", "# only", "name==1", f"name {HASH}", f"name>=1 {HASH}",
                     f"name==1.* {HASH}", f"name==1 {HASH[:-1]}", f"name==1 {HASH}0",
                     f"name==1 {HASH} \\",
                     f"name==1 {HASH} --hash=md5:abcd", f"name==1 {HASH}\nother==1",
                     f"name==1; garbage {HASH}", f"name==1 {HASH} # api_key=secret123",
                     f"name==1 {HASH} # via https://example.org/list",
                     f"# via http://mirror.example.org/simple\nname==1 {HASH}",
                     f"name=={'9' * 4301} {HASH}",
                     f"name=={'9' * 4301}; python_version >= '3.11' {HASH}",
                     f"name==1 {HASH}\0", f"name==1; os_name=='nt' --pre {HASH}"):
            with self.subTest(line=line), self.assertRaises(HubError) as error:
                runtime.validate_lock(self.repo, write(path, line))
            self.assertEqual(error.exception.code, 5)
        path.write_bytes(b"#\xff\n" + LOCK.encode())
        with self.assertRaises(HubError) as error:
            runtime.validate_lock(self.repo, path)
        self.assertEqual(error.exception.code, 5)

    def test_no_urls_options_or_local_references(self):
        for token in ("https://host/w.whl", "git+https://host/p", "./wheel", "file:local",
                      "../pkg", "@ https://host", "-e", "--editable", "-r", "--requirement",
                      "-c", "--constraint", "--find-links", "-f", "--index-url", "-i",
                      "--extra-index-url", "--trusted-host", "--no-binary", "--pre", "--unknown"):
            for line in (f"{token} x\n{LOCK}", f"name==1 {token} {HASH}", f"name==1 {HASH} {token}"):
                with self.subTest(line=line), self.assertRaises(HubError) as error:
                    runtime.validate_lock(self.repo, write(self.repo / "lock", line))
                self.assertEqual(error.exception.code, 5)

    def test_plain_paths_only(self):
        actual = self.root / "inputs"
        write(actual / "requirements.lock", LOCK)
        write(actual / "runtime.toml", MANIFEST)
        self.repo.mkdir()
        redirect = self.repo / "redirect"
        fs_ops.make_link(redirect, actual)
        with self.assertRaises(HubError):
            runtime.validate_lock(self.repo, redirect / "requirements.lock")
        with self.assertRaises(HubError):
            runtime.inputs(self.repo, "redirect/runtime.toml")
        fs_ops.drop_link(redirect, actual)


class RealUv(Sandbox):
    def test_poisoned_parent_no_home_or_cache_writes(self):
        if not resolve_command("uv"):
            self.skipTest("uv is not installed")
        revision = self.root / "revision"
        directory = revision / "skill"
        write(directory / "runtime.toml", MANIFEST.replace(">=3.11, <3.14", ">=3.11"))
        # A false marker exercises real uv pip install without consulting an index.
        write(directory / "requirements.lock", f"example==1; python_version < '3' {HASH}\n")
        spec, lock, timeout = runtime.inputs(directory, "runtime.toml")
        local = self.user / "AppData/Local"
        roaming = self.user / "AppData/Roaming"
        local.mkdir(parents=True)
        roaming.mkdir()
        before = set(self.user.rglob("*"))
        with patch.dict(os.environ, APPDATA=str(roaming), LOCALAPPDATA=str(local),
                        PATH=str(Path(sys._base_executable).parent) + os.pathsep + os.environ["PATH"],
                        UV_OVERRIDE=str(self.user / "missing.txt"), UV_VENV_SEED="1",
                        UV_CONFIG_FILE=str(self.user / "invalid.toml"),
                        UV_CACHE_DIR=str(self.user / "uv-cache"), XDG_CACHE_HOME=str(self.user / "xdg")):
            digest = runtime.provision(self.paths, revision, directory, spec, lock, timeout)
        raw = (revision / ".runtime/receipt.json").read_bytes()
        self.assertEqual(digest, fs_ops.digest(raw))
        self.assertEqual(json.loads(raw)["verified_files"], {})
        version = json.loads(raw)["python_version"]
        self.assertGreaterEqual(tuple(map(int, version.split(".")[:2])), (3, 11))
        self.assertEqual(set(self.user.rglob("*")), before)


class RuntimeLifecycle(Sandbox):
    def setUp(self):
        super().setUp()
        self.catalog(source=SOURCE)
        self.pkg = self.repo / "pkg"
        skill(self.pkg)
        self.manifest = write(self.pkg / "skill-runtime.toml", MANIFEST +
                              'verify_imports = ["example_pkg.client", "example_pkg"]\ntimeout_sec = 30\n')
        self.lock = write(self.pkg / "requirements.lock", LOCK)
        self.commands = []
        # Stub only uv. Execute the isolated probe with a real, unseeded Python venv.
        self.run_process = subprocess.run
        self.enterContext(patch.object(runtime, "resolve_command", return_value="fake-uv"))
        self.enterContext(patch.object(doctor, "resolve_command", return_value="fake-uv"))
        self.enterContext(patch.object(runtime.subprocess, "run", self.fake_uv))

    def fake_uv(self, args, **kw):
        if args[0] != "fake-uv" and args[1:4] != ["-I", "-B", "-c"]:
            return self.run_process(args, **kw)
        self.commands.append(args)
        self.assertFalse(kw["shell"])
        self.assertEqual(kw["stdin"], subprocess.DEVNULL)
        self.assertEqual(kw["timeout"], 30)
        env = kw["env"]
        cache = Path(env["UV_CACHE_DIR"])
        self.assertTrue(cache.is_dir() and cache.name.startswith("shub-uv-cache-"))
        controlled = {k: v for k, v in env.items() if k.upper().startswith(("UV_", "PIP_", "PYTHON"))
                      or k.upper() in {"VIRTUAL_ENV", "XDG_CACHE_HOME", "CONDA_PREFIX", "POETRY_ACTIVE"}}
        self.assertEqual(controlled, dict(UV_NO_PROJECT="1", UV_NO_CONFIG="1", UV_NO_CACHE="1",
                                          UV_PYTHON_DOWNLOADS="never", PYTHONDONTWRITEBYTECODE="1",
                                          UV_CACHE_DIR=str(cache), XDG_CACHE_HOME=str(cache)))
        self.cache = cache
        if args[0] != "fake-uv":
            return self.run_process(args, **kw)
        if args[1] == "venv":
            venv.EnvBuilder(symlinks=os.name != "nt").create(args[-1])
        else:
            self.assertEqual(args[1:3], ["pip", "install"])
            self.site = next((kw["cwd"] / "venv").rglob("site-packages"))
            write(self.site / "example_pkg/__init__.py", "from . import client\n")
            write(self.site / "example_pkg/client.py", "version = 1\n")
        return subprocess.CompletedProcess(args, 0)

    def layout(self):
        directory = Path(self.binding()["install_dir"])
        return directory, directory.parent / ".runtime"

    def assert_broken(self):
        self.invoke("doctor", code=8)
        self.assertEqual(self.invoke("list")["results"][0]["hosts"]["agy"]["status"], "broken")

    def test_verified_files_are_checked_without_running_python_and_force_rebuild(self):
        self.dev("agy", "--build")
        directory, folder = self.layout()
        revision = directory.parent
        spec = self.binding()["spec_snapshot"]
        raw = (folder / "receipt.json").read_bytes()
        self.assertEqual(fs_ops.digest(raw), spec["runtime_receipt_sha256"])
        package = self.site / "example_pkg"
        files = [package / "__init__.py", package / "client.py"]
        self.assertEqual(json.loads(raw)["verified_files"], {
            path.relative_to(revision).as_posix(): fs_ops.digest(path.read_bytes()) for path in files})
        with patch.object(subprocess, "Popen", side_effect=AssertionError):
            self.assertTrue(runtime.runtime_ready(revision, directory, spec))
            for path in files:
                original = path.read_bytes()
                for change in ("tamper", "delete"):
                    with self.subTest(path=path.name, change=change):
                        if change == "tamper":
                            path.write_bytes(b"pass\n")
                        else:
                            path.unlink()
                        self.assert_broken()
                        self.assertFalse(runtime.runtime_ready(revision, directory, spec))
                        path.write_bytes(original)
            self.site.rename(self.root / "removed")
            self.assert_broken()
            self.assertFalse(runtime.runtime_ready(revision, directory, spec))
        self.dev("agy", "--build")
        self.assertEqual(len(self.commands), 6)
        self.assertFalse(revision.exists())
        self.invoke("doctor")
        self.invoke("revert", "--yes")

    def test_probe_requires_verifiable_venv_origins(self):
        for imports in (["sys"], ["example_pkg", "json.decoder"]):
            with self.subTest(imports=imports):
                write(self.manifest, MANIFEST + f"verify_imports={json.dumps(imports)}\ntimeout_sec=30\n")
                self.dev("agy", "--build", code=6)
                self.assertFalse(self.paths.installed.exists())

    def test_static_integrity_and_exact_layout(self):
        self.dev("agy", "--build")
        directory, folder = self.layout()
        cfg = folder / "venv/pyvenv.cfg"
        original = cfg.read_bytes()
        receipt = json.loads((folder / "receipt.json").read_bytes())
        python = directory.parent / receipt["python_rel"]
        self.assertEqual(receipt["pyvenv_cfg_sha256"], fs_ops.digest(original))
        self.assertEqual(receipt["python_sha256"], fs_ops.digest(python.read_bytes()))
        if os.name != "nt":
            self.assertEqual(receipt["python_realpath"], str(python.resolve(strict=True)))
        with patch.object(subprocess, "Popen", side_effect=AssertionError):
            for content in (b"", original[:10], original + b"\nInclude-System-Site-Packages = TRUE\n"):
                with self.subTest(content=content):
                    cfg.write_bytes(content)
                    self.assert_broken()
            cfg.write_bytes(original)
            for parent in (directory.parent, folder):
                rogue = write(parent / "rogue.py", "pass\n")
                self.assert_broken()
                rogue.unlink()
            # Move the leaf first so writes never follow a system interpreter symlink.
            saved = python.rename(python.with_name("saved"))
            for content in (b"", b"replacement"):
                python.write_bytes(content)
                self.assert_broken()
            if os.name != "nt":
                python.write_bytes(saved.read_bytes())
                python.chmod(0o644)
                with self.assertRaises(HubError):
                    runtime._interpreter(folder / "venv")
                self.assert_broken()
                python.chmod(0o755)
                self.assert_broken()
            python.unlink()
            saved.rename(python)
            folder.rename(self.root / "removed")
            self.assert_broken()
            (self.root / "removed").rename(folder)
            self.invoke("doctor")
            self.assertEqual(self.invoke("list")["results"][0]["hosts"]["agy"]["status"], "enabled")
        self.invoke("revert", "--yes")

    def test_provision_rejects_unsafe_configuration_before_install(self):
        def unsafe_venv(args, **kwargs):
            result = self.fake_uv(args, **kwargs)
            if args[:2] == ["fake-uv", "venv"]:
                write(Path(args[-1]) / "pyvenv.cfg", "  INCLUDE-system-SITE-packages\t= TrUe \n")
            return result

        with patch.object(runtime.subprocess, "run", unsafe_venv):
            self.dev("agy", "--build", code=6)
        self.assertEqual(len(self.commands), 1)
        self.assertFalse(self.cache.exists() or self.paths.installed.exists())

    def test_provision_rejects_rogue_files_before_returning(self):
        for location, code in ((".", 5), (".runtime", 6)):
            with self.subTest(location=location):
                revision = self.root / f"revision-{code}"
                directory = revision / "skill"
                write(directory / "runtime.toml", MANIFEST + "timeout_sec = 30")
                write(directory / "requirements.lock", LOCK)
                args = runtime.inputs(directory, "runtime.toml")

                def add_file(command, **kwargs):
                    result = self.fake_uv(command, **kwargs)
                    if command[1:4] == ["-I", "-B", "-c"]:
                        write(revision / location / "rogue.py", "pass")
                    return result

                with patch.object(runtime.subprocess, "run", add_file), self.assertRaises(HubError) as error:
                    runtime.provision(self.paths, revision, directory, *args)
                self.assertEqual(error.exception.code, code)
                self.assertFalse(self.cache.exists())

    def test_built_dev_is_rechecked_before_first_publication(self):
        snapshot = builder.snapshot

        def tamper(*args, **kwargs):
            spec = snapshot(*args, **kwargs)
            (kwargs["revision"] / ".runtime/venv/pyvenv.cfg").write_bytes(b"")
            return spec

        with patch.object(builder, "snapshot", tamper):
            self.dev("agy", "--build", code=6)
        self.assertFalse(self.data()["units"] or self.paths.skills("agy").exists())
        self.assertFalse(self.paths.installed.exists())

    def test_install_doctor_update_and_cleanup(self):
        publish(self.repo)
        with patch.dict(os.environ, UV_INDEX="untrusted", PIP_INDEX_URL="untrusted",
                        PYTHONSTARTUP="untrusted", UV_PYTHON_PREFERENCE="only-managed",
                        uv_override="x", UV_CONFIG_FILE="x", UV_VENV_SEED="1", pip_other="x",
                        pythonother="x", XDG_CACHE_HOME="x", CONDA_PREFIX="x", POETRY_ACTIVE="x"):
            self.install()
        self.assertFalse(self.cache.exists())
        directory, folder = self.layout()
        self.assertEqual(directory, self.paths.revisions("demo") / self.binding()["rev_id"] / "skill")
        self.assertEqual(self.paths.skills("agy").joinpath("demo").resolve(), directory)
        self.assertEqual({p.name for p in directory.iterdir()},
                         {"SKILL.md", "skill-runtime.toml", "requirements.lock"})
        builder.tree_check(directory, lint=True, link_root=directory)
        receipt = json.loads((folder / "receipt.json").read_bytes())
        spec = self.binding()["spec_snapshot"]["runtime"]
        self.assertEqual(spec["lock_sha256"], fs_ops.digest(self.lock.read_bytes()))
        self.assertEqual(spec["manifest_sha256"], fs_ops.digest(self.manifest.read_bytes()))
        self.assertEqual(receipt["verified_imports"], ["example_pkg.client", "example_pkg"])
        self.assertEqual(receipt["platform"], sys.platform)
        python = directory.parent / receipt["python_rel"]
        self.assertTrue(python.is_file())
        create, install, probe = self.commands
        self.assertEqual(create, ["fake-uv", "venv", "--no-project", "--no-config", "--no-cache",
                                  "--python", spec["python"], str(folder / "venv")])
        self.assertEqual(install, ["fake-uv", "pip", "install", "--no-config", "--no-cache",
                                   "--python", str(python),
                                   "--require-hashes", "--only-binary", ":all:", "--no-deps", "-r",
                                   str(directory / "requirements.lock")])
        self.assertEqual(probe[:4], [str(python), "-I", "-B", "-c"])
        self.invoke("doctor")
        self.invoke("disable", "demo")
        self.invoke("doctor")
        self.invoke("enable", "demo")
        self.install()
        self.assertEqual(len(self.commands), 3)
        write(self.lock, LOCK.replace("1.0.0", "1.0.1"))
        publish(self.repo)
        self.invoke("update", "demo")
        self.invoke("doctor")
        self.assertNotEqual(spec["lock_sha256"], self.binding()["spec_snapshot"]["runtime"]["lock_sha256"])
        # The previous version keeps its own runtime, so returning to it builds nothing.
        self.assertTrue(directory.parent.exists())
        built = len(self.commands)
        self.invoke("rollback", "demo")
        self.invoke("doctor")
        self.assertEqual(spec["lock_sha256"], self.binding()["spec_snapshot"]["runtime"]["lock_sha256"])
        self.invoke("rollback", "demo")
        self.assertEqual(len(self.commands), built)
        _, folder = self.layout()
        write(folder / "venv/readonly", "test").chmod(stat.S_IREAD)
        self.invoke("uninstall", "demo")
        self.assertFalse(self.paths.installed.exists())
        self.install()
        self.invoke("revert", "--yes")
        self.assertFalse(self.paths.installed.exists() or self.paths.ledger.exists())

    def test_doctor_is_static_and_detects_tampering(self):
        self.dev("agy", "--build")
        directory, folder = self.layout()
        receipt = folder / "receipt.json"
        raw = receipt.read_bytes()
        data = json.loads(raw)
        ledger = self.paths.ledger.read_bytes()
        with patch.object(subprocess, "Popen", side_effect=AssertionError):
            self.invoke("doctor")
            for key, value in (("schema_version", True), ("platform", "wrong"), ("kind", "bad"),
                               ("manifest_sha256", "0" * 64), ("lock_sha256", "a" * 64),
                               ("python_rel", "skill/SKILL.md"), ("python_rel", "../python"),
                               ("python_version", "1.0"), ("verified_imports", [])):
                with self.subTest(key=key):
                    write(receipt, json.dumps({**data, key: value}))
                    self.invoke("doctor", code=8)
            write(receipt, "{")
            self.invoke("doctor", code=8)
            receipt.write_bytes(raw)
            for path in (receipt, folder / "venv/pyvenv.cfg", directory.parent / data["python_rel"],
                         folder / "venv"):
                parked = self.root / "parked"
                path.rename(parked)
                self.invoke("doctor", code=8)
                parked.rename(path)
            for path in (directory / "requirements.lock", directory / "skill-runtime.toml"):
                old = path.read_bytes()
                path.write_bytes(old + b"\n# drift\n")
                self.invoke("doctor", code=8)
                path.write_bytes(old)
            extra = write(folder / "unexpected", "x")
            self.invoke("doctor", code=8)
            extra.unlink()
            leak = write(directory / ".venv/secret", "api_key=secret123")
            self.invoke("doctor", code=8)
            leak.unlink()
            leak.parent.rmdir()
            self.invoke("doctor")
        self.assertEqual(ledger, self.paths.ledger.read_bytes())
        self.invoke("revert", "--yes")

    def test_redirected_venv_is_never_followed_or_collected(self):
        self.dev("agy", "--build")
        _, folder = self.layout()
        external = self.root / "other"
        (folder / "venv").rename(external)
        fs_ops.make_link(folder / "venv", external)
        self.invoke("doctor", code=8)
        self.invoke("revert", "--yes")
        self.assertTrue((external / "pyvenv.cfg").is_file())
        self.assertFalse(folder.exists())

    def test_enable_checks_whole_revision_and_runtime(self):
        publish(self.repo)
        self.install()
        directory, folder = self.layout()
        self.invoke("disable", "demo")
        extra = write(directory.parent / "extra", "x")
        self.invoke("enable", "demo", code=5)
        extra.unlink()
        (folder / "receipt.json").unlink()
        self.invoke("enable", "demo", code=6)
        self.assertEqual(self.binding()["status"], "disabled")
        self.install()
        self.assertFalse(folder.exists())
        self.assertEqual(len(self.commands), 6)
        self.invoke("doctor")
        self.invoke("revert", "--yes")

    def test_unbuilt_dev_enable_revalidates_snapshot_inputs(self):
        self.dev()
        directory, folder = self.layout()
        self.invoke("disable", "demo")
        lock = directory / "requirements.lock"
        manifest = directory / "skill-runtime.toml"
        for path, replacement, code in ((lock, "demo==1", 5), (lock, f"demo==1 {HASH}", 6),
                                        (manifest, "invalid", 5), (manifest, MANIFEST, 6)):
            with self.subTest(path=path.name, code=code):
                original = path.read_bytes()
                write(path, replacement)
                self.invoke("enable", "demo", code=code)
                self.assertEqual(self.binding()["status"], "disabled")
                self.assertFalse(self.paths.skills("agy").joinpath("demo").exists())
                path.write_bytes(original)
        self.invoke("enable", "demo")
        self.assertFalse(folder.exists() or self.commands)
        self.invoke("revert", "--yes")

    def test_dev_validates_before_build_and_reuses_only_ready(self):
        self.dev()
        directory, folder = self.layout()
        spec = self.binding()["spec_snapshot"]["runtime"]
        self.assertEqual(spec["lock_sha256"], fs_ops.digest(self.lock.read_bytes()))
        self.assertEqual(spec["manifest_sha256"], fs_ops.digest(self.manifest.read_bytes()))
        self.assertFalse(folder.exists() or self.commands)
        self.assert_broken()
        self.invoke("disable", "demo")
        self.invoke("enable", "demo")
        self.dev("agy", "--build")
        self.assertFalse(directory.parent.exists())
        self.invoke("doctor")
        self.dev("agy", "--build")
        self.assertEqual(len(self.commands), 3)
        _, folder = self.layout()
        (folder / "venv/pyvenv.cfg").unlink()
        self.dev("agy", "--build")
        self.assertEqual(len(self.commands), 6)
        self.assertFalse(folder.exists())
        before = self.binding()
        result = self.invoke("update", "demo", code=6)
        self.assertIn("Development update missing runtime", result["errors"][0]["message"])
        self.assertEqual(self.binding(), before)
        self.invoke("doctor")
        self.invoke("revert", "--yes")

    def test_bad_inputs_never_build_or_publish(self):
        write(self.lock, "pkg==1")
        self.dev(code=5)
        publish(self.repo)
        self.install(code=5)
        write(self.lock, LOCK)
        write(self.manifest, MANIFEST + "timeout_sec = false")
        self.dev(code=2)
        self.assertFalse(self.commands or self.paths.installed.exists())

    def test_invalid_git_lock_never_stages_on_empty_hub(self):
        write(self.lock, f"pkg==1 {HASH}\npkg==2 {HASH}\n")
        publish(self.repo)
        with patch.object(state, "stage", side_effect=AssertionError):
            self.install(code=5)
        self.assertFalse(self.paths.ledger.exists() or self.paths.installed.exists() or self.commands)

    def test_failed_probe_discards_staged_revision(self):
        write(self.manifest, MANIFEST + 'verify_imports=["_shub_missing_module"]\ntimeout_sec=30\n')
        publish(self.repo)
        self.install(code=6)
        self.assertEqual(len(self.commands), 3)
        self.assertFalse(self.data()["units"] or self.data()["pending_cleanup"])
        self.assertFalse(self.paths.installed.exists() or self.paths.skills("agy").exists())

    def test_timed_out_update_keeps_previous_revision(self):
        publish(self.repo)
        self.install()
        original = self.binding()
        write(self.lock, LOCK.replace("1.0.0", "1.0.1"))
        publish(self.repo)

        def timeout(args, **kwargs):
            if args[:3] == ["fake-uv", "pip", "install"]:
                raise subprocess.TimeoutExpired(args, kwargs["timeout"])
            return self.fake_uv(args, **kwargs)

        with patch.object(runtime.subprocess, "run", timeout):
            self.invoke("update", "demo", code=6)
        self.assertEqual(self.binding(), original)
        self.assertEqual([p.name for p in self.paths.revisions("demo").iterdir()], [original["rev_id"]])
        self.assertFalse(self.data()["pending_cleanup"])
        self.invoke("doctor")
        self.invoke("revert", "--yes")

    def test_build_cannot_change_mounted_files(self):
        def change_skill(args, **kwargs):
            result = self.fake_uv(args, **kwargs)
            if args[1:4] == ["-I", "-B", "-c"]:
                write(kwargs["cwd"].parent / "skill/extra.txt", "benign change")
            return result

        with patch.object(runtime.subprocess, "run", change_skill):
            self.dev("agy", "--build", code=5)
        self.assertFalse(self.paths.installed.exists() or self.data()["units"])

    def test_deleted_built_runtime_is_not_unbuilt_dev(self):
        self.dev("agy", "--build")
        directory, folder = self.layout()
        self.invoke("disable", "demo")
        folder.rename(self.root / "removed")
        self.invoke("doctor", code=8)
        self.invoke("enable", "demo", code=5)
        self.dev("agy", "--build")
        self.assertFalse(directory.parent.exists())
        self.invoke("doctor")
        self.invoke("revert", "--yes")

    def test_runtime_implicitly_requires_uv(self):
        self.dev("agy", "--build")
        with patch.object(doctor, "resolve_command", return_value=None) as resolve:
            self.invoke("doctor", code=8)
            resolve.assert_called_once_with("uv")
        self.invoke("revert", "--yes")

    def test_missing_uv_and_dependencies(self):
        with patch.object(runtime, "resolve_command", return_value=None):
            result = self.dev("agy", "--build", code=6)
            self.assertEqual(result["errors"][0]["message"], "Required binary missing: uv")
        self.catalog(source=SOURCE, extra='requires_cli = ["uv"]')
        self.dev("agy", "--build")
        with patch.object(doctor, "resolve_command", return_value="uv") as resolve:
            self.invoke("doctor")
            resolve.assert_called_once_with("uv")
        with patch.object(doctor, "resolve_command", return_value=None):
            self.invoke("doctor", code=8)
        self.invoke("revert", "--yes")

    def test_legacy_source_keeps_repository_subpath(self):
        self.dev("agy", "--build")
        ledger = self.data()
        binding = ledger["units"]["demo"]["hosts"]["agy"]
        original = binding.pop("source")
        state.save(self.paths, ledger)
        restored = state.load(self.paths, mutation=True)["units"]["demo"]["hosts"]["agy"]
        self.assertEqual(restored["source"], original)
        self.invoke("doctor")
        self.invoke("revert", "--yes")

    def test_legacy_mixed_generations_do_not_inherit_runtime(self):
        self.catalog(source='subpath = "pkg"')
        publish(self.repo)
        self.install("agy")
        self.catalog(source=SOURCE)
        self.install("codex")
        ledger = self.data()
        record = ledger["units"]["demo"]
        self.assertIn("runtime", record["source"])
        old = record["hosts"]["agy"]
        original = old.pop("source")
        for missing in (False, True):
            if missing:
                old["spec_snapshot"].pop("runtime")
            state.save(self.paths, ledger)
            hosts = state.load(self.paths, mutation=True)["units"]["demo"]["hosts"]
            self.assertEqual(hosts["agy"]["source"], original)
            self.assertIn("runtime", hosts["codex"]["source"])
            self.invoke("doctor")
        self.invoke("revert", "--yes")
