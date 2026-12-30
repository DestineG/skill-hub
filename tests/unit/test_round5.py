"""Round 5 regression coverage for selection, projection, ownership and recovery."""

import json
import os
from contextlib import chdir
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import quote

from support import HTTP, Sandbox, bundle, publish, skill, write
from skill_hub import builder, fs_ops, git_ops, security, smoke, state, tx
from skill_hub.adapters import claude
from skill_hub.models import HubError
from skill_hub.paths import resolve_command
from skill_hub.toml_writer import _toml_equal


class Selection(Sandbox):
    def test_k01_bare_commands_cannot_use_cwd(self):
        real_git = Path(resolve_command("git"))
        tools = self.root / "tools"
        tools.mkdir()
        suffix = ".cmd" if os.name == "nt" else ""
        for cmd in ("decoy-mcp", "claude", "agy", "codex", "git", "taskkill"):
            write(self.root / (cmd + suffix), "decoy").chmod(0o755)
        if os.name == "nt":
            write(self.root / "git.exe", "invalid executable")
        search = os.pathsep.join(("", ".", str(tools), ""))
        with chdir(self.root), patch.dict(os.environ, PATH=search), \
                patch("shutil.which", side_effect=AssertionError("implicit CWD search")):
            self.assertIsNone(resolve_command("decoy-mcp"))
            self.assertIsNone(resolve_command("decoy-mcp", path=""))
            for host in ("agy", "claude", "codex"):
                self.assertFalse(self.paths.detected(host))
            with self.assertRaises(HubError) as error:
                claude.executable()
            self.assertEqual(error.exception.code, 7)
            with patch("subprocess.run") as run, patch("subprocess.Popen") as popen:
                with self.assertRaises(HubError):
                    git_ops.git("--version")
                with self.assertRaises(HubError):
                    builder.run_build(self.root, dict(steps=[["decoy-mcp"]], artifacts=[]), {}, os.environ)
                with self.assertRaises(HubError):
                    smoke.stdio(dict(command="decoy-mcp", args=[]), dict(os.environ), self.root, 1)
                run.assert_not_called()
                popen.assert_not_called()
            valid = write(tools / ("claude" + suffix), "real")
            valid.chmod(0o755)
            self.assertTrue(self.paths.detected("claude"))
            self.assertEqual(Path(claude.executable()), valid)
            if os.name == "nt":
                taskkill = write(tools / "taskkill.cmd", "real")
                with patch("subprocess.run") as run:
                    smoke.kill_tree(Mock(pid=1234))
                    self.assertEqual(Path(run.call_args.args[0][0]), taskkill)
            os.environ["PATH"] = str(real_git.parent)
            self.assertEqual(Path(resolve_command("git")), real_git)
            self.assertIn("git version", git_ops.git("--version", cwd=self.root))

    def test_k02_literals_in_documents_diffs_static_values_and_urls(self):
        for value in ("password=mysecret123", "api_key=abc123456", "DB_PASS=secret123",
                      'password: str = "secret123"', "APP_PWD=password123",
                      '{"password": "secret123"}', "Authorization: Bearer real_secret_token_987654321",
                      "Bearer eyJhbGciOiJIUzI1NiJ9.aaa.bbb"):
            for check in (security.lint_text, lambda v: security.lint_diff("+" + v),
                          lambda v: security.check_static({"MODE": v}),
                          lambda v: security.check_static({"X-Mode": v}, headers=True),
                          lambda v: security.check_url("https://example.org/" + quote(v, safe=""))):
                with self.subTest(value=value, check=check), self.assertRaises(HubError) as error:
                    check(value)
                self.assertEqual(error.exception.code, 5)
                self.assertNotIn(value, str(error.exception))

    def test_k02_prose_placeholders_annotations_and_expressions(self):
        for text in ("bearer tokens", "Bearer token", "Bearer <TOKEN>", "Bearer authentication",
                     "Bearer authorization", "Bearer $" + "{API_KEY}", "api_key: str",
                     "password = args.password", "token = match.group(1)", "token = token_name",
                     r'pattern = re.compile(r"password\s*=\s*(\w+)")',
                     r'prefix = r"|\bAIza[0-9a-zA-Z_-]{8,}|\bgithub_pat_[\w-]+"'):
            security.lint_text(text)
            security.lint_diff("+" + text)
        for placeholder in ("<SECRET>", "$" + "{API_KEY}", "YOUR_API_KEY", "...", '""',
                            "None", "true", "false"):
            security.lint_text("api_key=" + placeholder)
            security.lint_diff('+password: "' + placeholder + '"')

    def test_k02_initial_git_rejects_before_copy_or_host_publication(self):
        for kind in ("skill", "bundle"):
            selected = self.repo / kind
            if kind == "skill":
                skill(selected)
            else:
                bundle(selected, HTTP)
            secret = write(selected / "docs/notes", "password=mysecret123")
            pin = publish(self.repo)
            for trust in ("own", "third_party"):
                with self.subTest(kind=kind, trust=trust):
                    self.catalog(kind, pin, source=f'subpath = "{kind}"', trust=trust)
                    with patch.object(builder.shutil, "copytree", side_effect=AssertionError):
                        doc = self.install("agy,codex", code=5)
                    self.assertNotIn("mysecret123", json.dumps(doc))
                    self.assertFalse(self.paths.ledger.exists() or self.paths.installed.exists())
                    self.assertFalse(self.paths.config("skills_json").exists())
                    self.assertFalse(self.paths.config("config_toml").exists())
            secret.unlink()

    def test_k02_only_lint_bundle_subpath_in_git_dev_and_doctor(self):
        selected = self.repo / "package"
        bundle(selected, HTTP)
        write(self.repo / "tests/elsewhere", "api_key=secret123")
        write(self.repo / ".venv/dependency", "DB_PASS=secret123")
        (selected / "binary").write_bytes(b"\0password=mysecret123")
        publish(self.repo)
        self.catalog("bundle", source='subpath = "package"')
        for install in (self.install, self.dev):
            install()
            self.invoke("doctor")
            directory = Path(self.binding()["install_dir"])
            write(directory.parent / "outside", "password=mysecret123")
            self.invoke("doctor")
            write(directory / "nested/inside", "password=mysecret123")
            self.invoke("doctor", code=8)
            self.invoke("revert", "--yes")
        leak = write(selected / ".venv/dependency", "DB_PASS=secret123")
        publish(self.repo)
        self.install(code=5)
        self.dev(code=5)
        leak.unlink()
        write(selected / "notes", "password=mysecret123")
        self.dev(code=5)
        self.assertFalse(self.paths.installed.exists())

    def test_k05_preinstalled_cli_only(self):
        for command in ("my-mcp-server", "safe-cli.exe"):
            security.check_stdio(dict(command=command, args=["serve", "--port", "1234", "--mode:local"]))
        for command, arg in (("lua", "local.lua"), ("server", "local.lua"), ("server", "--file=run.jl"),
                             ("server", "entry.unknown"), ("server", "tmp/name"), ("server", r".\app"),
                             ("server", "."), ("./server", "serve"), ("server.lua", "serve"),
                             ("server", "--file:code.exs"), ("server", "file.rs")):
            with self.subTest(command=command, arg=arg), self.assertRaises(HubError) as error:
                security.check_stdio(dict(command=command, args=[arg]))
            self.assertEqual(error.exception.code, 5)
        for name in security.PLACEHOLDERS:
            variable = "$" + "{" + name + "}"
            for command, args in ((variable, []), ("server", ["--run=" + variable])):
                with self.assertRaises(HubError):
                    security.check_stdio(dict(command=command, args=args))

    def test_k05_extensionless_local_file_arguments_rejected_on_git_install(self):
        write(self.repo / "script", "local")
        write(self.repo / "sub/other", "local")
        write(self.repo / "sub/local file", "local")
        for arg in ("script", "--run=other", "other", "--input:script", "--file=local file"):
            manifest = HTTP.split('transport =')[0] + (
                f'transport = "stdio"\ncommand = "my-mcp-server"\nargs = ["{arg}"]\n')
            bundle(self.repo / "sub", manifest)
            self.catalog("bundle", publish(self.repo), source='subpath = "sub"')
            self.install(code=5)
            self.assertFalse(self.paths.installed.exists())
        bundle(self.repo / "sub", manifest.replace(f'["{arg}"]', '["--port", "1234"]'))
        self.catalog("bundle", publish(self.repo), source='subpath = "sub"')
        self.install()
        self.invoke("revert", "--yes")


class Transactions(Sandbox):
    def setUp(self):
        super().setUp()
        bundle(self.repo, HTTP)
        self.catalog("bundle")

    def test_k03_claude_precondition_failure_restores_unlinked_skill(self):
        self.fake_claude()
        self.dev("claude")
        config = self.paths.config("claude")
        saved = config.read_bytes()
        link = self.binding("claude")["skills"][0]
        drop = fs_ops.drop_link

        def drift(path, target, **kwargs):
            drop(path, target, **kwargs)
            config.write_bytes(changed)

        for changed, code in ((saved.replace(b"18765", b"18766"), 4), (b"{", 7)):
            with patch.object(fs_ops, "drop_link", drift), patch.object(claude, "invoke") as invoke:
                self.invoke("disable", "demo", "--host", "claude", code=code)
                invoke.assert_not_called()
            self.assertEqual(config.read_bytes(), changed)
            self.assertIsNone(self.data()["pending_tx"])
            self.assertTrue(fs_ops.matches(Path(link["link_path"]), link["target_path"]))
            config.write_bytes(saved)
        self.invoke("revert", "--yes")

    def test_k03_replaced_junction_before_first_step(self):
        self.dev()
        link = self.binding()["skills"][0]
        path = Path(link["link_path"])
        drop = fs_ops.drop_link

        def replace(path, target, **kwargs):
            drop(path, target)
            write(path / "personal", "preserve")
            drop(path, target, **kwargs)

        with patch.object(fs_ops, "drop_link", replace):
            self.invoke("disable", "demo", "--host", "agy", code=4)
        self.assertIsNone(self.data()["pending_tx"])
        self.assertEqual((path / "personal").read_bytes(), b"preserve")
        self.assertFalse(self.paths.journals.exists())
        (path / "personal").unlink()
        path.rmdir()
        fs_ops.make_link(path, Path(link["target_path"]))
        self.invoke("revert", "--yes")

    def test_k03_file_replaced_by_directory_before_write(self):
        self.dev("codex")
        config = self.paths.config("config_toml")
        saved = config.read_bytes()
        drop = fs_ops.drop_link

        def corrupt(path, target, **kwargs):
            drop(path, target, **kwargs)
            config.unlink()
            config.mkdir()

        with patch.object(fs_ops, "drop_link", corrupt):
            self.invoke("disable", "demo", "--host", "codex", code=7)
        self.assertIsNone(self.data()["pending_tx"])
        self.assertTrue(config.is_dir())
        self.assertTrue(fs_ops.link(self.paths.skills("codex") / "demo-skill"))
        config.rmdir()
        config.write_bytes(saved)
        self.invoke("revert", "--yes")

    def test_k03_failed_verification_retains_pending_until_removal_verified(self):
        link = self.paths.skills("agy") / "demo-skill"
        with patch.object(fs_ops, "matches", return_value=False):
            doc = self.dev(code=9)
            self.assertEqual(doc["errors"][0]["kind"], "RECOVERY_REQUIRED")
        self.assertTrue(fs_ops.exists_raw(link))
        self.assertEqual(self.data()["pending_tx"]["started"], 3)
        self.invoke("doctor", code=8)
        self.invoke("revert", "--yes")
        self.assertFalse(fs_ops.exists_raw(link) or self.paths.installed.exists())

    def test_k04_empty_positional_never_locks_or_recovers(self):
        for command in ("install", "uninstall", "update", "disable", "enable"):
            self.invoke(command, "", code=2)
        self.assertFalse(self.hub.exists())
        with patch.object(fs_ops, "make_link", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            self.dev()
        (self.hub / "hub.lock").unlink()
        before = self.paths.ledger.read_bytes()
        with patch.object(tx, "recover") as recover, patch.object(state, "collect") as collect:
            self.invoke("uninstall", "", code=2)
            recover.assert_not_called()
            collect.assert_not_called()
        self.assertFalse((self.hub / "hub.lock").exists())
        self.assertEqual(before, self.paths.ledger.read_bytes())
        self.invoke("revert", "--yes")

    def assert_invalid_binding(self, host, corrupt):
        original = self.paths.ledger.read_bytes()
        data = self.data()
        corrupt(data["units"]["demo"]["hosts"][host])
        write(self.paths.ledger, json.dumps(data))
        damaged = self.paths.ledger.read_bytes()
        with patch.object(state, "lock") as lock:
            result = self.invoke("doctor", "--host", host, code=8)
            self.assertEqual(result["results"][0]["status"], "FAIL")
            self.invoke("enable", "demo", "--host", host, code=4)
            self.invoke("uninstall", "demo", code=4)
            lock.assert_not_called()
        self.assertEqual(self.paths.ledger.read_bytes(), damaged)
        self.paths.ledger.write_bytes(original)

    def test_k06_snapshot_must_account_for_all_links_and_servers(self):
        self.dev()
        for status in ("enabled", "disabled"):
            if status == "disabled":
                self.invoke("disable", "demo")
            for key in ("skills", "mcp_servers"):
                for change in (lambda b: b[key].clear(), lambda b: b.pop(key),
                               lambda b: b[key].append(b[key][0])):
                    self.assert_invalid_binding("agy", change)
            self.assert_invalid_binding("agy", lambda b: b["skills"][0].update(target_path=b["install_dir"]))
            self.assert_invalid_binding("agy", lambda b: b["mcp_servers"][0].update(id="shub-demo--other"))
        self.assertFalse(self.paths.config("mcp_config").exists())
        self.assertFalse(fs_ops.exists_raw(self.paths.skills("agy") / "demo-skill"))
        self.invoke("revert", "--yes")

    def test_k06_claude_hash_required_even_when_disabled(self):
        self.fake_claude()
        self.dev("claude")
        for status in ("enabled", "disabled"):
            if status == "disabled":
                self.invoke("disable", "demo")
            self.assert_invalid_binding("claude", lambda b: b["mcp_servers"][0].pop("entry_sha256"))
            for invalid in (None, "a" * 63, "g" * 64):
                self.assert_invalid_binding("claude", lambda b: b["mcp_servers"][0].update(entry_sha256=invalid))
        self.invoke("revert", "--yes")

    def test_k07_unrecorded_files_and_revision_shaped_trees_are_never_collected(self):
        keep = [self.hub / ".rollback-personal", self.hub / (".rollback-" + "b"*32 + "-mcp_config.json"),
                self.paths.journals / ("c"*32 + "-skills_json.json"),
                self.paths.revisions("other") / "rev-1/sentinel.txt",
                self.paths.revisions("other") / "dev-12345678/sentinel.txt",
                self.paths.revisions("demo") / "123456abcdef-12345678/sentinel.txt"]
        for file in keep:
            write(file, "personal")
        before = [(f.stat().st_mtime_ns, f.read_bytes()) for f in keep]
        self.invoke("uninstall", "missing", code=2)
        self.dev()
        owned = Path(self.binding()["install_dir"])
        self.invoke("uninstall", "demo")
        self.assertFalse(owned.exists())
        self.invoke("revert", "--yes")
        self.assertEqual([(f.stat().st_mtime_ns, f.read_bytes()) for f in keep], before)

    def test_k08_locked_journal_uses_relative_installed_path(self):
        self.dev("codex")
        unlink = Path.unlink

        def locked(path, *args, **kwargs):
            if path.parent == self.paths.journals and path.suffix == ".json":
                raise PermissionError
            return unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", locked):
            self.invoke("revert", "--yes", code=9)
            key, = self.data()["pending_cleanup"]
            self.assertRegex(key, r"^\.tx/[a-f0-9]{32}-config_toml\.json$")
            self.assertTrue((self.paths.installed / key).is_file())
            self.assertFalse(list(self.hub.glob(".rollback-*")))
        self.invoke("revert", "--yes")
        self.assertFalse(self.paths.journals.exists() or self.paths.installed.exists())

    def test_k09_unicode_whitespace_is_an_existing_empty_file(self):
        for host, key in (("agy", "skills_json"), ("agy", "mcp_config"), ("codex", "config_toml")):
            write(self.paths.config(key), "\u3000\n")
        self.dev("agy,codex")
        self.invoke("doctor")
        baselines = self.data()["host_baselines"]
        for host, key in (("agy", "skills_json"), ("agy", "mcp_config"), ("codex", "config_toml")):
            self.assertTrue(baselines[host][key]["existed_before"])
            self.assertTrue(baselines[host][key]["existed_empty"])
        self.invoke("revert", "--yes")
        for key in ("skills_json", "mcp_config", "config_toml"):
            self.assertEqual(self.paths.config(key).read_bytes(), b"")

    def test_k10_external_nan_survives_install_doctor_revert(self):
        self.assertTrue(_toml_equal({"n": [float("nan")]}, {"n": [float("nan")]}))
        self.assertFalse(_toml_equal(float("nan"), 1.0))
        self.assertFalse(_toml_equal([1], [True]))
        external = "x = nan\nother = [{v = -nan}, {v = +nan}]\n[mcp_servers.external]\ntimeout = nan"
        path = write(self.paths.config("config_toml"), external)
        self.dev("codex")
        self.invoke("doctor")
        self.invoke("revert", "--yes")
        self.assertEqual(path.read_bytes(), external.encode())

    def test_k12_registry_container_is_part_of_ownership(self):
        registry = self.paths.config("skills_json")
        write(registry, "[]")
        self.dev(code=7)
        self.assertEqual(registry.read_bytes(), b"[]")
        for key in ("entries", "skills", "paths", "skillPaths"):
            prior = json.dumps({key: []})
            write(registry, prior)
            self.dev()
            self.assertEqual(self.data()["host_baselines"]["agy"]["skills_json"]["container_key"], "entries")
            original = registry.read_bytes()
            locations = json.loads(original)["entries"]
            write(registry, json.dumps({"paths": locations}))
            moved = registry.read_bytes()
            before = self.paths.ledger.read_bytes()
            self.invoke("doctor", code=8)
            self.invoke("disable", "demo", code=4)
            self.invoke("revert", "--yes", code=4)
            self.assertEqual((registry.read_bytes(), self.paths.ledger.read_bytes()), (moved, before))
            registry.write_bytes(original)
            self.invoke("revert", "--yes")
            self.assertEqual(registry.read_bytes(), prior.encode())

    def test_k13_damaged_journal_does_not_hide_other_pending_or_committed_drift(self):
        self.dev("agy,codex")
        apply = tx._apply

        def interrupt(paths, data, step, plan=None):
            apply(paths, data, step, plan)
            if plan and step is plan.actions[-1]:
                raise KeyboardInterrupt

        with patch.object(tx, "_apply", interrupt), self.assertRaises(KeyboardInterrupt):
            self.invoke("disable", "demo", "--host", "agy")
        journal, = self.paths.journals.glob("*-skills_json.json")
        saved = journal.read_bytes()
        codex = self.paths.config("config_toml")
        mcp = self.paths.config("mcp_config")
        self.assertFalse(mcp.exists())
        original = codex.read_bytes()
        (self.hub / "hub.lock").unlink()
        for damage in (None, b"{}"):
            if damage is None:
                journal.unlink()
            else:
                journal.write_bytes(damage)
            self.invoke("revert", "--dry-run", code=9)
            write(mcp, "{}")
            codex.write_bytes(original.replace(b"18765", b"18766"))
            files = [codex, mcp, self.paths.ledger]
            before = [(p.stat().st_mtime_ns, p.read_bytes()) for p in files]
            with patch.object(state, "lock") as lock, patch.object(tx, "recover") as recover:
                for flag in ("--dry-run", "--yes"):
                    errors = self.invoke("revert", flag, code=4)["errors"]
                    self.assertEqual([e["code"] for e in errors], [4, 4, 9])
                    self.assertEqual({e["host"] for e in errors[:2]}, {"agy", "codex"})
                lock.assert_not_called()
                recover.assert_not_called()
            self.assertFalse((self.hub / "hub.lock").exists())
            self.assertEqual([(p.stat().st_mtime_ns, p.read_bytes()) for p in files], before)
            codex.write_bytes(original)
            mcp.unlink()
            journal.write_bytes(saved)
        self.invoke("revert", "--yes")
