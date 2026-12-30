"""Regression tests for host isolation, review and recovery across the CLI boundary."""

import json
import os
from pathlib import Path
from unittest.mock import patch

from support import HTTP, Sandbox, bundle, publish, skill, write
from skill_hub import fs_ops, git_ops, security, state, tx
from skill_hub.models import HubError
from skill_hub.toml_writer import START


TOKEN = "Ab12Cd34Ef56Gh78Ij90Kl12Mn34Op56Qr78St90"


class InputAndReview(Sandbox):
    def test_r4_k01_claude_ignores_parent_config_during_add_and_rollback(self):
        self.fake_claude()
        bundle(self.repo, HTTP)
        self.catalog("bundle")
        redirect = write(self.root / "other/.claude.json", '{"external":true}')
        with patch.dict(os.environ, CLAUDE_CONFIG_DIR=str(redirect.parent)):
            self.assertNotIn("CLAUDE_CONFIG_DIR", self.paths.env())
            with patch.object(fs_ops, "make_link", side_effect=OSError):
                self.dev("claude", code=6)
            config = self.paths.config("claude")
            self.assertEqual(json.loads(config.read_bytes())["mcpServers"], {})
            self.dev("claude")
            self.assertIn("shub-demo--echo", json.loads(config.read_bytes())["mcpServers"])
            self.invoke("doctor")
            self.invoke("revert", "--yes")
            self.assertEqual(os.environ["CLAUDE_CONFIG_DIR"], str(redirect.parent))
            self.assertEqual(redirect.read_bytes(), b'{"external":true}')
            self.assertFalse((self.user / ".claude/.claude.json").exists())

    def test_r4_k02_same_manifest_new_commit_exposes_dormant_files(self):
        bundle(self.repo, HTTP)
        dormant = self.repo / "skills/dormant"
        skill(dormant, "dormant", "previously dormant")
        write(dormant / "notes/more.md", "unchanged nested file")
        old = publish(self.repo)
        self.catalog("bundle", old)
        self.install()
        manifest = self.repo / "skill-bundle.toml"
        write(manifest, HTTP.replace("demo-skill", "dormant"))
        new = publish(self.repo)
        self.catalog("bundle", new)
        review = self.invoke("update", "demo")["results"][0]
        self.assertEqual((review["from"], review["to"]), (old, new))
        for line in ("+previously dormant", "+unchanged nested file", "-marker-one"):
            self.assertIn(line, review["diff"])
        self.assertIn("more.md", review["stat"])
        self.assertEqual(self.binding()["resolved_commit"], old)
        self.invoke("update", "demo", "--apply-third-party", "--confirm-sha", new)
        self.assertTrue((self.paths.skills("agy") / "dormant/notes/more.md").is_file())
        self.invoke("revert", "--yes")

    def test_r4_k02_unchanged_secret_in_new_mount_blocks_review_and_apply(self):
        bundle(self.repo, HTTP)
        bundle(self.repo / "base", HTTP)
        dormant = self.repo / "skills/dormant"
        skill(dormant, "dormant")
        write(dormant / "docs/deep.txt", "ghp_dormant_example")
        pin = publish(self.repo)
        self.catalog("bundle", pin)
        self.install(code=5)
        self.catalog("bundle", pin, source='subpath = "base"')
        self.install()
        before = self.paths.ledger.read_bytes()
        write(self.repo / "skill-bundle.toml", HTTP + '\n[[skills]]\nname="dormant"\npath="skills/dormant"\n')
        sha = publish(self.repo)
        self.catalog("bundle", sha)
        for extra in ((), ("--apply-third-party", "--confirm-sha", sha)):
            report = self.invoke("update", "demo", *extra, code=5)
            self.assertEqual(report["results"], [])
            self.assertNotIn("ghp_", json.dumps(report))
            self.assertEqual(self.paths.ledger.read_bytes(), before)
        self.invoke("revert", "--yes")

    def test_r4_k02_changed_file_linted_outside_diff_context(self):
        bundle(self.repo, HTTP)
        file = self.repo / "skills/demo-skill/notes.txt"
        original = 'password: "hidden-example"\n' + "line\n" * 12
        write(file, original)
        before = dict(commit=publish(self.repo), url=self.repo.as_uri())
        self.catalog("bundle", before["commit"])
        self.install(code=5)
        write(file, original + "end\n")
        after = dict(before, commit=publish(self.repo))
        checkout = self.root / "review"
        checkout.mkdir()
        git_ops.checkout(after, after["commit"], checkout)
        with self.assertRaises(HubError) as error:
            git_ops.review(checkout, before, after, bundle=True)
        self.assertEqual(error.exception.code, 5)
        self.assertNotIn("hidden-example", str(error.exception))

    def test_r4_k04_index_metadata_does_not_hide_a_literal(self):
        line = "index 0000000..1111111 " + TOKEN
        security.lint_diff("index 0000000..1111111 100644\n")
        for value, check in ((line, security.lint_diff), ("+" + line, security.lint_diff),
                             (line, security.lint_document)):
            with self.subTest(value=value), self.assertRaises(HubError) as exc:
                check(value)
            self.assertEqual(exc.exception.code, 5)
        skill(self.repo, body=line)
        self.assertNotIn(TOKEN, json.dumps(self.dev(code=5)))

    def test_r4_k05_explicit_blank_values_never_select_defaults(self):
        for blank in ("", " \t "):
            for args in (("list", "--user-home"), ("list", "--hub-home"), ("catalog", "--catalog"),
                         ("install", "demo", "--dev"), ("install", "demo", "--to"),
                         ("uninstall", "demo", "--from"), ("disable", "demo", "--host"),
                         ("list", "--host"), ("doctor", "--unit"), ("bootstrap", "--select"),
                         ("catalog", "--tag")):
                with self.subTest(args=args, blank=blank):
                    self.invoke(*args, blank, code=2)
            for command in ("install", "update"):
                self.invoke(command, "demo", "--confirm-sha", blank, code=2)
                self.invoke(command, "demo", "--apply-third-party", "--confirm-sha", blank, code=5)
        self.assertFalse(self.hub.exists())

    def test_r4_k08_dev_exclusions_apply_to_copy_and_fingerprint(self):
        skill(self.repo)
        for name in (".env", ".Env.local", "lib/.ENV.PROD", ".GIT/config", "lib/__PyCache__/a.py"):
            write(self.repo / name, TOKEN)
        keep = write(self.repo / ".environment", "sample")
        binary = self.repo / "blob"
        binary.write_bytes(b"\xffghp_binary")
        self.dev(code=5)
        self.assertFalse(self.paths.installed.exists())
        binary.write_bytes(b"\xffordinary_binary")
        self.dev()
        old = self.binding()
        dest = Path(old["install_dir"])
        self.assertEqual((dest / binary.name).read_bytes(), binary.read_bytes())
        self.assertTrue((dest / keep.name).exists())
        self.assertFalse(any(TOKEN.encode() in p.read_bytes() for p in dest.rglob("*") if p.is_file()))
        write(self.repo / ".Env.local", "changed")
        self.dev()
        self.assertEqual(self.binding(), old)
        self.invoke("doctor")
        self.invoke("revert", "--yes")
        self.assertEqual((self.repo / ".env").read_text("utf-8"), TOKEN)

    def test_r4_k08_reject_dev_and_detect_installed_text_tampering(self):
        marker = skill(self.repo)
        for file in (marker, self.repo / "extra/code.py"):
            original = file.read_text("utf-8") if file.exists() else ""
            write(file, original + "ghp_private_example")
            self.assertNotIn("ghp_", json.dumps(self.dev(code=5)))
            self.assertFalse(self.paths.installed.exists())
            write(file, original)
        self.dev()
        root = Path(self.binding()["install_dir"])
        for path in (root / "extra/code.py", root / "SKILL.md"):
            original = path.read_bytes()
            path.write_bytes(original + TOKEN.encode())
            doc = self.invoke("doctor", code=8)
            self.assertEqual(doc["results"][0]["status"], "FAIL")
            self.assertNotIn(TOKEN, json.dumps(doc))
            path.write_bytes(original)
        self.invoke("doctor")
        self.invoke("revert", "--yes")

    def test_r5_k02_doctor_only_checks_selected_subpath(self):
        skill(self.repo / "package")
        self.catalog(source='subpath = "package"')
        publish(self.repo)
        self.install()
        self.invoke("doctor")
        root = self.paths.revisions("demo") / self.binding()["rev_id"]
        write(root / "docs/notes.txt", TOKEN)
        self.invoke("doctor")
        write(root / "package/docs/notes.txt", TOKEN)
        self.assertNotIn(TOKEN, json.dumps(self.invoke("doctor", code=8)))
        self.invoke("revert", "--yes")


class HostTransactions(Sandbox):
    def setUp(self):
        super().setUp()
        bundle(self.repo, HTTP)
        self.catalog("bundle")

    def test_r4_k06_unowned_file_directory_and_junction_prevent_registration(self):
        root = self.paths.skills("agy")
        registry = write(self.paths.config("skills_json"), '{"paths":[]}')
        loose = write(root / "loose", "external")
        for kind in ("file", "directory", "link"):
            with self.subTest(kind=kind):
                if kind == "directory":
                    loose.mkdir()
                if kind == "link":
                    fs_ops.make_link(loose, self.repo)
                self.dev(code=3)
                self.dev("agy", "--dry-run", code=3)
                self.assertEqual(registry.read_bytes(), b'{"paths":[]}')
                self.assertFalse(self.paths.config("mcp_config").exists())
                self.assertEqual(self.invoke("doctor", code=8)["results"][0]["host"], "agy")
                self.invoke("doctor", "--host", "codex")
                if kind == "link":
                    fs_ops.drop_link(loose, self.repo)
                elif kind == "directory":
                    loose.rmdir()
                else:
                    loose.unlink()

    def test_r4_k06_mutations_and_read_only_revert_check_full_root(self):
        self.dev()
        stray = write(self.paths.skills("agy") / "rogue/SKILL.md", "other")
        for action in ("update", "disable", "enable", "uninstall"):
            self.invoke(action, "demo", code=3)
        self.invoke("doctor", "--host", "agy", code=8)
        self.assert_revert_blocked()
        stray.unlink()
        stray.parent.rmdir()
        self.invoke("disable", "demo")
        write(self.paths.skills("agy") / "unauthorized", "file")
        self.invoke("enable", "demo", code=3)
        self.invoke("update", "demo", code=3)
        self.invoke("disable", "demo", code=3)
        self.assertFalse(self.paths.config("skills_json").exists())
        self.invoke("doctor", code=8)
        self.assert_revert_blocked()
        (self.paths.skills("agy") / "unauthorized").unlink()
        self.invoke("revert", "--yes")

    def assert_revert_blocked(self):
        lock = self.hub / "hub.lock"
        lock.unlink(missing_ok=True)
        before = self.paths.ledger.read_bytes()
        with patch.object(state, "lock") as acquire, patch.object(tx, "recover") as recover, \
                patch.object(fs_ops, "atomic") as write_file:
            for flag in ("--yes", "--dry-run"):
                doc = self.invoke("revert", flag, code=4)
                self.assertEqual(doc["errors"][0]["kind"], "DIVERGED")
            acquire.assert_not_called()
            recover.assert_not_called()
            write_file.assert_not_called()
        self.assertFalse(lock.exists())
        self.assertEqual(before, self.paths.ledger.read_bytes())

    def interrupt_after_actions(self, *args):
        apply = tx._apply

        def crash(paths, data, step, plan=None):
            apply(paths, data, step, plan)
            if plan and step is plan.actions[-1]:
                raise KeyboardInterrupt

        with patch.object(tx, "_apply", side_effect=crash), self.assertRaises(KeyboardInterrupt):
            self.invoke(*args)
        self.assertIsNotNone(self.data()["pending_tx"])

    def test_r4_k06_only_validated_pending_links_are_exempt(self):
        self.interrupt_after_actions("install", "demo", "--dev", str(self.repo), "--to", "agy")
        self.invoke("revert", "--dry-run")
        stray = write(self.paths.skills("agy") / "stray", "other")
        self.assert_revert_blocked()
        stray.unlink()
        self.invoke("revert", "--yes")
        self.assertFalse(self.paths.skills("agy").exists())

    def assert_private(self, *secrets):
        for path in self.hub.rglob("*"):
            if path.is_file():
                raw = path.read_bytes()
                for secret in secrets:
                    self.assertNotIn(secret.encode(), raw, path)

    def test_r4_k07_surgical_crash_recovery_preserves_credentials_and_managed_entries(self):
        secrets = ("external-json-credential", "external-toml-credential", "registry-credential")
        mcp = write(self.paths.config("mcp_config"), json.dumps({
            "mcpServers": {"outside": {"env": {"PASSWORD": secrets[0]}}}
        }, indent=4))
        codex = write(self.paths.config("config_toml"), f'api_key = "{secrets[1]}"')
        registry = write(self.paths.config("skills_json"), json.dumps({
            "skillPaths": [{"path": "external", "extra": secrets[2]}]
        }, indent=4))
        files = (mcp, registry, codex)
        initial = {p: p.read_bytes() for p in files}
        for host in ("agy", "codex"):
            bundle(self.repo, HTTP)
            self.dev(host)
            old = self.binding(host)
            bundle(self.repo, HTTP.replace("18765", "18766"))
            for command in ("update", "disable"):
                with self.subTest(host=host, command=command):
                    before = {p: p.read_bytes() for p in files}
                    self.interrupt_after_actions(command, "demo")
                    journals = list(self.paths.journals.glob("*.json"))
                    kinds = {json.loads(p.read_bytes())["kind"] for p in journals}
                    expected = {"codex_toml"} if host == "codex" else {"agy_mcp"}
                    if host == "agy" and command == "disable":
                        expected.add("agy_skills")
                    self.assertEqual(kinds, expected)
                    self.assert_private(*secrets)
                    self.invoke("revert", "--dry-run")
                    self.assertIsNotNone(self.data()["pending_tx"])
                    self.invoke("enable", "demo")
                    self.assertEqual(self.binding(host), old)
                    self.assertEqual({p: p.read_bytes() for p in files}, before)
                    self.assert_private(*secrets)
                    self.assertFalse(list(self.paths.journals.glob("*.json")))
                    self.invoke("doctor")
            self.invoke("revert", "--yes")
            self.assertEqual({p: p.read_bytes() for p in files}, initial)

    def test_r4_k07_surgery_preserves_external_suffix_and_interleaved_entries(self):
        self.dev("agy,codex")
        mcp = self.paths.config("mcp_config")
        registry = self.paths.config("skills_json")
        codex = self.paths.config("config_toml")
        data = json.loads(mcp.read_bytes())
        data["mcpServers"] = {"first": {"token": TOKEN}, **data["mcpServers"], "last": {"token": TOKEN}}
        write(mcp, json.dumps(data, indent=4))
        values = json.loads(registry.read_bytes())["entries"]
        write(registry, json.dumps({"entries": [{"path": "before"}, *values, {"path": "after", "secret": TOKEN}]}))
        codex.write_bytes(codex.read_bytes() + f'\n[other]\nsecret="{TOKEN}"\n'.encode())
        files = (registry, mcp, codex)
        for host in ("agy", "codex"):
            before = {p: p.read_bytes() for p in files}
            self.interrupt_after_actions("disable", "demo", "--host", host)
            self.assert_private(TOKEN)
            self.invoke("enable", "demo", "--host", host)
            self.assertEqual({p: p.read_bytes() for p in files}, before)
        self.invoke("revert", "--yes")
        for p in files:
            self.assertIn(TOKEN.encode(), p.read_bytes())

    def test_r4_k07_damaged_journal_stops_recovery_without_writing_host(self):
        file = write(self.paths.config("config_toml"), 'external = "value"')
        self.interrupt_after_actions("install", "demo", "--dev", str(self.repo), "--to", "codex")
        journal, = self.paths.journals.glob("*.json")
        backup, active = journal.read_bytes(), file.read_bytes()
        journal.write_bytes(b"{}")
        self.invoke("revert", "--yes", code=9)
        self.assertEqual(file.read_bytes(), active)
        journal.write_bytes(backup)
        self.invoke("revert", "--yes")
        self.assertEqual(file.read_bytes(), b'external = "value"')

    def test_r4_k07_whitespace_rollback_is_idempotent_after_second_crash(self):
        mcp = write(self.paths.config("mcp_config"), " \r\n\t")
        self.interrupt_after_actions("install", "demo", "--dev", str(self.repo), "--to", "agy")
        atomic = fs_ops.atomic

        def stop_after_restore(path, contents, **kwargs):
            atomic(path, contents, **kwargs)
            if path == mcp:
                raise KeyboardInterrupt

        with patch.object(fs_ops, "atomic", side_effect=stop_after_restore), \
                self.assertRaises(KeyboardInterrupt):
            self.invoke("revert", "--yes")
        self.assertEqual(mcp.read_bytes(), b"")
        self.assertIsNotNone(self.data()["pending_tx"])
        self.invoke("revert", "--yes")
        self.assertEqual(mcp.read_bytes(), b"")
        self.assertFalse(list(self.paths.journals.glob("*.json")))

    def test_r4_k09_non_json_constants_fail_closed(self):
        for name in ("skills_json", "mcp_config"):
            for token in ("Infinity", "-Infinity", "NaN"):
                with self.subTest(name=name, token=token):
                    path = write(self.paths.config(name), '{"outside":' + token + '}')
                    original = path.read_bytes()
                    self.dev(code=7)
                    self.assertEqual(path.read_bytes(), original)
                    path.unlink()

    def test_r4_k09_exact_number_lexemes_in_both_json_files(self):
        numbers = "[1e400,-2.40E+800,1e-9999,1.200,123456789012345678901234567890]"
        registry = write(self.paths.config("skills_json"), '{"skills":[],"settings":' + numbers + '}')
        mcp = write(self.paths.config("mcp_config"), '{"mcpServers":{"ext":{"timeout":1e400}}}')
        original = registry.read_bytes(), mcp.read_bytes()
        self.dev()
        self.assertIn(numbers.encode(), registry.read_bytes())
        self.assertIn(b"1e400", mcp.read_bytes())
        self.assertNotIn(b"Infinity", registry.read_bytes() + mcp.read_bytes())
        self.invoke("doctor")
        self.invoke("revert", "--yes")
        self.assertEqual((registry.read_bytes(), mcp.read_bytes()), original)

    def test_r4_k10_comment_ending_in_crlf_before_block(self):
        path = write(self.paths.config("config_toml"), "foo = 1")
        self.dev("codex")
        marker = START.encode()
        path.write_bytes(path.read_bytes().replace(marker, b"# external\r\n" + marker))
        self.invoke("doctor")
        self.invoke("revert", "--yes")
        self.assertEqual(path.read_bytes(), b"foo = 1\n# external")

    def test_r4_k11_edit_after_fsync_prevents_replace_and_undoes_prior_step(self):
        registry = write(self.paths.config("skills_json"), '{"skills":[]}')
        mcp = self.paths.config("mcp_config")
        external = b'{"paths":["external"]}'
        sync, replace = os.fsync, os.replace
        injected = False

        def interfere(fd):
            nonlocal injected
            sync(fd)
            if not injected and mcp.exists() and list(registry.parent.glob(".shub-*")):
                injected = True
                registry.write_bytes(external)

        with patch.object(os, "fsync", side_effect=interfere), patch.object(os, "replace", wraps=replace) as move:
            error = self.dev(code=4)["errors"][0]
            self.assertEqual(error["message"], "Host changed during transaction")
            self.assertFalse(any(call.args[1] == registry for call in move.call_args_list))
        self.assertTrue(injected)
        self.assertEqual(registry.read_bytes(), external)
        self.assertFalse(mcp.exists())
        self.assertFalse(list(registry.parent.glob(".shub-*")))
        self.assertFalse(list(self.paths.journals.glob("*.json")))
        self.assertIsNone(self.data()["pending_tx"])

    def test_r4_k11_create_and_delete_guards_distinguish_absence(self):
        path = write(self.user / "external", "concurrent")
        for expected, contents in ((None, b"create"), (fs_ops.digest(b"before"), None)):
            with self.assertRaises(HubError) as exc:
                fs_ops.atomic(path, contents, expected_before=expected)
            self.assertEqual(exc.exception.code, 4)
            self.assertEqual(path.read_bytes(), b"concurrent")
            self.assertFalse(list(self.user.glob(".shub-*")))
