"""Round 7 regressions for isolation, review, host ownership and diagnostics."""

import contextlib
import io
import json
import os
import unittest
from pathlib import Path
from unittest.mock import patch

from support import HTTP, MANIFEST, Sandbox, bundle, publish, skill, write
from skill_hub import builder, cli, fs_ops, security, state
from skill_hub.models import HubError
from skill_hub.paths import relative, resolve_command


class SourceChecks(Sandbox):
    def test_r7_k01_runner_and_pathext_sibling_rejected_on_install(self):
        for command in ("go", "helper"):
            with self.subTest(command=command):
                bundle(self.repo, HTTP.split("transport =")[0] +
                       f'transport = "stdio"\ncommand = "{command}"\nargs = ["test"]\n')
                if command == "helper":
                    write(self.repo / "helper.cmd", "local")
                self.catalog("bundle", publish(self.repo))
                self.install("codex", code=5)
                self.assertFalse(self.paths.installed.exists() or self.paths.skills("codex").exists())

    def test_r7_k01_task_runner_variants_and_local_arguments(self):
        for command in ("go", "R.exe", "gmake", "nmake", "cmake", "ninja", "gradle", "mvn", "ant",
                        "MSBuild.exe", "bazel", "meson", "scons", "poetry", "pdm", "hatch", "tox",
                        "nox", "mix", "bundle", "bundler", "composer", "sbt"):
            with self.subTest(command=command), self.assertRaises(HubError) as error:
                security.check_stdio(dict(command=command, args=[]))
            self.assertEqual(error.exception.code, 5)
        for suffix in (".com", ".exe", ".bat", ".cmd", ".ps1", ".vbs", ".js", ".wsf"):
            candidate = write(self.repo / ("helper" + suffix), "local")
            with self.subTest(suffix=suffix), self.assertRaises(HubError) as error:
                security.check_stdio(dict(command="safe-cli", args=["--tool=helper"]), [self.repo])
            self.assertEqual(error.exception.code, 5)
            candidate.unlink()

    def test_r7_k02_review_gitlink_in_second_pin(self):
        skill(self.repo)
        first = publish(self.repo)
        self.catalog(sha=first)
        self.install("codex")
        module = self.repo / "vendor"
        module.mkdir()
        second = publish(self.repo, gitlinks={module: first})
        self.catalog(sha=second)
        before = self.paths.ledger.read_bytes()
        review, = self.invoke("update", "demo")["results"]
        self.assertEqual((review["from"], review["to"]), (first, second))
        self.assertIn("160000", review["diff"])
        self.assertIn("vendor", review["stat"])
        self.assertEqual(self.paths.ledger.read_bytes(), before)
        self.invoke("revert", "--yes")

    def test_r7_k02_double_dots_inside_a_file_are_not_traversal(self):
        for path in ("..", "../x", "a/../b", r"a\..\b", "/x", r"\x", "D:x", "D:/x"):
            with self.subTest(path=path), self.assertRaises(HubError) as error:
                relative(path)
            self.assertEqual(error.exception.code, 5)
        name = "v1..v2.md"
        self.assertEqual(relative(name), Path(name))
        skill(self.repo)
        notes = write(self.repo / name, "first\n")
        self.catalog(sha=publish(self.repo))
        self.install("codex")
        mounted = self.paths.skills("codex") / "demo" / name
        self.assertEqual(mounted.read_bytes(), b"first\n")
        write(notes, "second\n")
        second = publish(self.repo)
        self.catalog(sha=second)
        review, = self.invoke("update", "demo")["results"]
        self.assertIn(name, review["stat"])
        self.assertIn("+second", review["diff"])
        self.assertEqual(mounted.read_bytes(), b"first\n")
        self.invoke("update", "demo", "--apply-third-party", "--confirm-sha", second)
        self.assertEqual(mounted.read_bytes(), b"second\n")
        self.invoke("revert", "--yes")

    @unittest.skipUnless(os.name == "nt", "Windows file attributes")
    def test_r7_k02_missing_junction_preserves_win32_error(self):
        with self.assertRaises(FileNotFoundError) as error:
            fs_ops._remove_directory_link(self.root / "absent")
        self.assertEqual(error.exception.winerror, 2)

    def test_r7_k08_lint_file_and_directory_names_on_install_and_doctor(self):
        skill(self.repo)
        token = "ghp_example_filename"
        cases = ((token + ".txt", Path.touch, Path.unlink), (token, Path.mkdir, Path.rmdir))
        for name, create, remove in cases:
            with self.subTest(name=name):
                path = self.repo / name
                create(path)
                self.assertNotIn(token, json.dumps(self.dev("codex", code=5)))
                # Git only materializes a directory if it contains tracked files.
                if path.is_dir():
                    write(path / "notes.md", "benign")
                self.catalog(sha=publish(self.repo))
                self.assertNotIn(token, json.dumps(self.install("codex", code=5)))
                self.catalog()
                self.assertFalse(self.paths.installed.exists())
                if path.is_dir():
                    (path / "notes.md").unlink()
                remove(path)
        self.dev("codex")
        directory = Path(self.binding("codex")["install_dir"])
        for name, create, remove in cases:
            path = directory / name
            create(path)
            self.assertNotIn(token, json.dumps(self.invoke("doctor", code=8)))
            remove(path)
        self.invoke("revert", "--yes")

    def test_r7_k08_nul_does_not_mask_explicit_tokens(self):
        for value in (b"ghp_example", b"github_pat_example", b"sk-example", b"AIzaexample",
                      b"-----BEGIN RSA PRIVATE KEY-----", b"g\0hp_example"):
            with self.subTest(value=value), self.assertRaises(HubError) as error:
                security.lint_bytes(b"\xff\0" + value)
            self.assertEqual(error.exception.code, 5)
        skill(self.repo)
        blob = self.repo / "data.bin"
        contents = b"\0ghp_hidden_in_binary"
        blob.write_bytes(contents)
        self.catalog(sha=publish(self.repo))
        self.install("codex", code=5)
        self.assertFalse(self.paths.installed.exists())
        blob.write_bytes(b"\0binary")
        self.catalog(sha=publish(self.repo))
        self.install("codex")
        (Path(self.binding("codex")["install_dir"]) / blob.name).write_bytes(contents)
        self.assertNotIn("ghp_", json.dumps(self.invoke("doctor", code=8)))
        self.invoke("revert", "--yes")

    def test_r7_k09_enable_rechecks_retained_revision_before_any_mount(self):
        bundle(self.repo / "unit", HTTP)
        self.catalog("bundle", source='subpath = "unit"')
        self.dev("codex")
        self.invoke("disable", "demo")
        before = self.paths.ledger.read_bytes()
        directory = Path(self.binding("codex")["install_dir"])
        for folder in (directory, directory.parent):
            leak = write(folder / "data.txt", "password=example123")
            self.invoke("enable", "demo", code=5)
            self.dev("codex", code=5)
            self.assertEqual(self.binding("codex")["status"], "disabled")
            self.assertEqual(self.paths.ledger.read_bytes(), before)
            self.assertFalse(self.paths.skills("codex").exists() or self.paths.config("config_toml").exists())
            leak.unlink()
        self.invoke("enable", "demo")
        self.invoke("revert", "--yes")

    def test_r7_k09_enable_honors_only_the_marked_own_build_venv(self):
        bundle(self.repo, MANIFEST.replace("[build]", '[build]\nvenv = ".venv"'))
        self.catalog("bundle")

        def build(directory, build, variables, env):
            write(directory / "dist/server.py", "pass\n")
            write(directory / ".venv/pyvenv.cfg", "home = example")
            write(directory / ".venv/dependency", "password=example123")

        with patch.object(builder, "run_build", build):
            self.dev("codex", "--build")
        self.invoke("disable", "demo")
        self.invoke("enable", "demo")
        self.invoke("disable", "demo")
        (Path(self.binding("codex")["install_dir"]) / ".venv/pyvenv.cfg").unlink()
        self.invoke("enable", "demo", code=5)
        self.invoke("revert", "--yes")


class PathChecks(Sandbox):
    def test_r7_k04_whitespace_environment_rejected_and_flag_takes_precedence(self):
        self.flags = self.flags[:-2]
        with patch.dict(os.environ, SKILL_HUB_HOME="   "), patch.object(state, "lock") as lock:
            self.invoke("uninstall", "missing", code=2)
            lock.assert_not_called()
            self.invoke("list", "--hub-home", str(self.hub))
        with patch.dict(os.environ, SKILL_HUB_HOME=""):
            self.invoke("list")
        self.assertFalse(self.hub.exists())

    @unittest.skipUnless(os.name == "nt", "Windows PATHEXT resolution")
    def test_r7_k05_exact_dotted_name_and_empty_pathext(self):
        exact = write(self.root / "tool.cmd", "explicit")
        write(self.root / "tool.cmd.exe", "appended")
        with patch.dict(os.environ, PATHEXT=".EXE"):
            self.assertEqual(Path(resolve_command("tool.cmd", path=str(self.root))), exact)
        with patch.dict(os.environ, PATHEXT=";"):
            self.assertEqual(Path(resolve_command("tool", path=str(self.root))), exact)

    def test_r7_k06_redirects_are_rejected_before_lock_or_writes(self):
        skill(self.repo)
        target = self.root / "target"
        skill(target / "project")
        alias = self.root / "alias"
        fs_ops.make_link(alias, target)
        self.addCleanup(fs_ops.drop_link, alias, target)
        before = set(self.root.rglob("*"))
        for option, path in (("--user-home", alias), ("--user-home", alias / "home"),
                             ("--hub-home", alias / "nested/hub"), ("--dev", alias / "project"),
                             ("--dev", alias)):
            with self.subTest(option=option, path=path), patch.object(state, "lock") as lock:
                doc = self.dev("codex", option, str(path), code=3)
                self.assertEqual(doc["errors"][0]["kind"], "CONFLICT")
                lock.assert_not_called()
                self.assertEqual(set(self.root.rglob("*")), before)
        self.assertFalse(self.hub.exists())

    def test_r7_k07_hub_must_be_disjoint_from_host_roots(self):
        skill(self.repo)
        for name in (".agents/skills", ".codex/skills", ".claude/skills", ".gemini/config"):
            root = self.user / name
            for hub in (root, root / "child", root.parent):
                with self.subTest(hub=hub), patch.object(state, "lock") as lock:
                    self.dev("codex", "--hub-home", str(hub), code=3)
                    lock.assert_not_called()
                    self.assertEqual(list(self.user.iterdir()), [])
        self.dev("codex", "--hub-home", str(self.user / ".skill-hub"))
        self.invoke("revert", "--yes", "--hub-home", str(self.user / ".skill-hub"))

    def test_r7_k07_host_alias_of_hub_is_also_protected(self):
        root = self.user / ".agents/skills"
        self.hub.mkdir()
        fs_ops.make_link(root, self.hub)
        self.addCleanup(fs_ops.drop_link, root, self.hub)
        self.invoke("uninstall", "missing", code=3)
        self.assertEqual(list(self.hub.iterdir()), [])

    def test_r7_k10_codex_only_leaves_unrelated_agy_junction_alone(self):
        skill(self.repo)
        target = self.root / "outside"
        marker = write(target / "skills/other", "external")
        junction = self.hub / "mounts/agy"
        fs_ops.make_link(junction, target)
        self.addCleanup(fs_ops.drop_link, junction, target)
        publish(self.repo)
        self.install("codex")
        self.invoke("bootstrap", "--all-default", "--to", "codex", "--yes")
        self.invoke("update", "demo")
        self.invoke("disable", "demo", "--host", "codex")
        self.invoke("enable", "demo", "--host", "codex")
        self.invoke("revert", "--yes")
        self.assertTrue(fs_ops.matches(junction, target))
        self.assertEqual(marker.read_bytes(), b"external")

    def test_r7_k10_missing_uninstall_cannot_prune_empty_agy_directory(self):
        mount = self.hub / "mounts/agy"
        mount.mkdir(parents=True)
        self.invoke("uninstall", "missing", code=2)
        self.assertEqual(list(mount.iterdir()), [])
        self.invoke("revert", "--yes")
        self.assertEqual(list(mount.iterdir()), [])


class Reporting(Sandbox):
    def test_r7_k11_review_success_and_failed_own_fetch_are_partial(self):
        skill(self.repo)
        own = self.root / "own"
        skill(own, "other")
        publish(own)

        def catalog(url):
            self.catalog(sha=publish(self.repo))
            write(self.cat, self.cat.read_text("utf-8") + f'''
[capabilities.other]
type = "skill"
trust = "own"
description = "Other"
[capabilities.other.source]
kind = "git"
url = "{url}"
ref = "main"
''')

        catalog(own.as_uri())
        self.invoke("bootstrap", "--select", "demo,other", "--to", "codex", "--yes")
        before = self.paths.ledger.read_bytes()
        skill(self.repo, body="second")
        catalog((self.root / "missing").as_uri())
        report = self.invoke("update", "--all", code=12)
        self.assertIn("+second", report["results"][0]["diff"])
        self.assertEqual([(e["unit"], e["code"]) for e in report["errors"]], [("other", 6)])
        self.assertEqual(self.paths.ledger.read_bytes(), before)
        self.invoke("revert", "--yes")

    def test_r7_k11_user_path_secrets_redacted_in_json_and_stderr(self):
        skill(self.repo)
        self.assertEqual(security.redact("value abcdefghijklmno/0123456789ABCDEFGH"), "value [REDACTED]")
        for token in ("ghp_example", "github_pat_example", "sk-example", "AIzaexample",
                      "Bearer example123", "abcdefghijklmno0123456789ABCDEFGH"):
            with self.subTest(token=token):
                user = self.root / token
                (user / ".agents/skills/demo").mkdir(parents=True)
                args = ["install", "demo", "--dev", str(self.repo), "--to", "codex",
                        "--user-home", str(user), "--hub-home", str(user / ".skill-hub")]
                doc = self.invoke(*args, code=3)
                self.assertNotIn(token, json.dumps(doc))
                self.assertIn("[REDACTED]", doc["errors"][0]["message"])
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    self.assertEqual(cli.main([*self.flags[1:], *args]), 3)
                self.assertNotIn(token, err.getvalue())
                self.assertIn("[REDACTED]", err.getvalue())
