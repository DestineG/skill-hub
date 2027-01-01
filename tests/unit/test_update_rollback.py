"""Visible own updates and returning to the previous version (docs/更新和退回.md)."""

import contextlib
import io
import json
import unittest
from pathlib import Path
from unittest.mock import patch

from support import HTTP, MANIFEST, Sandbox, bundle, publish, skill, write
from skill_hub import builder, cli, fs_ops, git_ops, state
from skill_hub.models import HubError

SECRET = "ghp_mustneverbeprinted"


class Base(Sandbox):
    def setUp(self):
        super().setUp()
        skill(self.repo)
        self.first = publish(self.repo)

    def edit(self, body="marker-two", **files):
        skill(self.repo, body=body)
        for name, text in files.items():
            write(self.repo / name, text)
        return publish(self.repo)

    def update(self, *args, **kw):
        return self.invoke("update", "demo", *args, **kw)["results"]

    def rollback(self, *args, **kw):
        return self.invoke("rollback", "demo", *args, **kw)["results"]

    def revisions(self):
        folder = self.paths.revisions("demo")
        return sorted(p.name for p in folder.iterdir()) if folder.exists() else []

    def text(self, host="agy"):
        return (Path(self.binding(host)["skills"][0]["link_path"]) / "SKILL.md").read_text("utf-8")

    def nested(self):
        """Move the unit into a repository shared with other units."""
        (self.repo / "SKILL.md").unlink()
        skill(self.repo / "demo")
        write(self.repo / "other/notes.md", "one\n")
        self.first = publish(self.repo)
        self.catalog(source='subpath = "demo"')

    def unrelated(self, text="two\n"):
        write(self.repo / "other/notes.md", text)
        return publish(self.repo)

    def one_failed_link(self):
        """Fail the forward switch only, so that its compensation can succeed."""
        real, calls = fs_ops.make_link, []

        def make_link(*args, **kw):
            calls.append(args)
            if len(calls) == 1:
                raise OSError
            return real(*args, **kw)

        return patch.object(fs_ops, "make_link", make_link)

    def human(self, *args, code=0):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.main([*self.flags[1:], *args]), code)
        return out.getvalue()


class VisibleUpdates(Base):
    def test_u1_preview_shows_changes_without_building_or_writing(self):
        self.install("agy,codex")
        second = self.edit(body="marker-two\nmore", extra="x\n")
        ledger, before = self.paths.ledger.read_bytes(), self.revisions()
        with patch.object(builder, "populate") as populate, \
                patch.object(builder, "run_build") as build, patch.object(state, "lock") as lock:
            rows = self.update("--dry-run")
            populate.assert_not_called()
            build.assert_not_called()
            lock.assert_not_called()
        self.assertEqual([(r["host"], r["action"], r["preview"]) for r in rows[:2]],
                         [("agy", "update", True), ("codex", "update", True)])
        change, = rows[2:]
        self.assertEqual((change["from"], change["to"]), (self.first, second))
        self.assertIn("SKILL.md", change["stat"])
        self.assertIn("extra", change["stat"])
        self.assertIn("-marker-one", change["diff"])
        self.assertIn("+marker-two", change["diff"])
        self.assertEqual((ledger, before), (self.paths.ledger.read_bytes(), self.revisions()))

    def test_u1_preview_reports_a_version_that_cannot_be_installed(self):
        self.install()
        write(self.repo / "SKILL.md", "no header\n")
        publish(self.repo)
        before = self.paths.ledger.read_bytes()
        self.update("--dry-run", code=2)
        self.assertEqual(before, self.paths.ledger.read_bytes())

    def test_u2_other_units_in_the_repository_are_not_changes(self):
        self.nested()
        self.install()
        before = self.paths.ledger.read_bytes()
        self.unrelated()
        for args in ((), ("--dry-run",)):
            row, = self.update(*args)
            self.assertEqual(row["action"], "unchanged")
        binding = json.loads(before)["units"]["demo"]
        self.assertEqual(binding, self.data()["units"]["demo"])

    def test_u3_unchanged_units_are_skipped(self):
        self.install("agy,codex")
        before = self.revisions()
        with patch.object(builder, "populate") as populate:
            rows = self.invoke("update", "--all")["results"]
            populate.assert_not_called()
        self.assertEqual([r["action"] for r in rows], ["unchanged"] * 2)
        self.assertEqual(before, self.revisions())

    def test_u3_damaged_copies_are_reinstalled_and_never_kept(self):
        write(self.repo / "guide.md", "guide\n")
        self.first = publish(self.repo)
        self.install()
        self.edit()
        self.update()
        good = self.binding()["previous"]["rev_id"]
        for damage in (lambda p: p.unlink(), lambda p: p.write_text("edited\n", "utf-8")):
            damaged = self.binding()
            damage(Path(damaged["install_dir"]) / "guide.md")
            row, = self.update("--dry-run")
            self.assertEqual(row["action"], "update")
            self.assertEqual(self.update()[0]["action"], "update")
            binding = self.binding()
            self.assertNotEqual(binding["rev_id"], damaged["rev_id"])
            self.assertEqual(binding["previous"]["rev_id"], good)
            self.assertEqual(self.revisions(), sorted([binding["rev_id"], good]))
            self.assertEqual((Path(binding["install_dir"]) / "guide.md").read_text("utf-8"), "guide\n")

    def test_u3_files_written_at_run_time_are_not_damage(self):
        self.install()
        write(Path(self.binding()["install_dir"]) / "cache/state.txt", "local\n")
        self.assertEqual(self.update()[0]["action"], "unchanged")

    def test_u3_missing_build_artifact_is_rebuilt(self):
        (self.repo / "SKILL.md").unlink()
        bundle(self.repo, MANIFEST)
        publish(self.repo)
        self.catalog("bundle")
        self.install()
        self.assertEqual(self.update()[0]["action"], "unchanged")
        artifact = Path(self.binding()["install_dir"]) / "dist/server.py"
        artifact.unlink()
        self.assertEqual(self.update()[0]["action"], "update")
        self.assertTrue((Path(self.binding()["install_dir"]) / "dist/server.py").is_file())

    def test_u3_catalog_requirement_change_is_applied(self):
        self.install()
        self.catalog(extra='requires_cli = ["git"]')
        rows = self.update()
        self.assertEqual(rows[0]["action"], "update")
        self.assertIn("requires_cli", rows[1]["stat"])
        self.assertEqual(self.binding()["spec_snapshot"]["requires_cli"], ["git"])
        self.assertEqual(self.update()[0]["action"], "unchanged")

    def test_u3_one_repository_is_resolved_and_downloaded_once(self):
        self.nested()
        skill(self.repo / "two", "two")
        publish(self.repo)
        text = self.cat.read_text("utf-8")
        entry = text[text.index("[capabilities.demo]"):]
        write(self.cat, text + entry.replace("capabilities.demo", "capabilities.two")
              .replace('subpath = "demo"', 'subpath = "two"'))
        self.install()
        self.invoke("install", "two", "--to", "agy")
        with patch.object(git_ops, "resolve", wraps=git_ops.resolve) as resolve, \
                patch.object(git_ops, "checkout", wraps=git_ops.checkout) as checkout:
            rows = self.invoke("update", "--all")["results"]
        self.assertEqual([r["action"] for r in rows], ["unchanged"] * 2)
        self.assertEqual((resolve.call_count, checkout.call_count), (1, 1))

    def test_u4_update_summarizes_what_changed(self):
        self.install("agy,codex")
        second = self.edit()
        change = self.update()[2]
        self.assertEqual((change["from"], change["to"]), (self.first, second))
        self.assertIn("1 file changed", change["stat"])
        self.assertNotIn("diff", change)

    def test_u4_human_output(self):
        self.install()
        second = self.edit()
        preview = self.human("update", "demo", "--dry-run")
        self.assertIn(f"demo {self.first} -> {second}", preview)
        self.assertIn("+marker-two", preview)
        done = self.human("update", "demo")
        self.assertIn("SKILL.md", done)
        self.assertNotIn("+marker-two", done)

    def test_u4_failed_switch_is_not_described_as_done(self):
        self.install()
        self.edit()
        with self.one_failed_link():
            rows = self.update(code=6)
        self.assertFalse([r for r in rows if "stat" in r])
        self.assertEqual(self.binding()["resolved_commit"], self.first)
        self.assertNotIn("previous", self.binding())
        self.assertEqual(self.revisions(), [self.binding()["rev_id"]])

    def test_u5_confirm_sha_installs_only_the_reviewed_version(self):
        self.install()
        second = self.edit()
        third = self.edit(body="marker-three")
        before = self.paths.ledger.read_bytes()
        for args in (("--confirm-sha", second), ("--confirm-sha", second, "--dry-run")):
            self.update(*args, code=5)
        self.assertEqual(before, self.paths.ledger.read_bytes())
        self.update("--confirm-sha", "abc", code=2)
        self.invoke("update", "--all", "--confirm-sha", third, code=2)
        self.update("--confirm-sha", third)
        self.assertEqual(self.binding()["resolved_commit"], third)

    def test_u5_development_units_have_no_version_to_confirm(self):
        self.dev()
        self.update("--confirm-sha", self.first, code=2)

    def test_u6_unavailable_history_is_reported_and_does_not_block(self):
        self.install()
        second = self.edit()
        real = git_ops.git

        def rewritten(*args, **kw):
            if args[0] == "fetch" and args[-1] == self.first:
                raise HubError(6, "Git operation failed")
            return real(*args, **kw)

        with patch.object(git_ops, "git", rewritten):
            for args in (("--dry-run",), ()):
                rows = self.update(*args)
                self.assertEqual(rows[0]["action"], "update")
                self.assertIn("Cannot compare", rows[1]["stat"])
        self.assertEqual(self.binding()["resolved_commit"], second)

    def test_u7_secret_removed_by_an_update_is_not_printed(self):
        self.install()
        real = git_ops.git

        def leaked(*args, **kw):
            out = real(*args, **kw)
            return out + f"-{SECRET}\n" if "diff" in args and "--stat=160,120" not in args else out

        self.edit()
        with patch.object(git_ops, "git", leaked):
            doc = self.invoke("update", "demo", "--dry-run")
        change = doc["results"][1]
        self.assertIn("SKILL.md", change["stat"])
        self.assertEqual(change["diff"], "")
        self.assertIn("secret", change["withheld"])
        self.assertNotIn(SECRET, json.dumps(doc))

    def test_u7_secret_added_by_an_update_is_rejected(self):
        self.install()
        self.edit(body=SECRET)
        for args in (("--dry-run",), ()):
            doc = self.invoke("update", "demo", *args, code=5)
            self.assertNotIn(SECRET, json.dumps(doc))
        self.assertEqual(self.binding()["resolved_commit"], self.first)

    def test_u8_third_party_preview_points_to_the_review(self):
        self.catalog(sha=self.first)
        self.install()
        with patch("skill_hub.engine.tempfile.TemporaryDirectory") as temporary:
            self.assertEqual([r["action"] for r in self.update("--dry-run")], ["unchanged"])
            self.catalog(sha=self.edit())
            rows = self.update("--dry-run")
            temporary.assert_not_called()
        self.assertEqual(rows[0]["action"], "update")
        self.assertIn("update demo", rows[1]["guidance"])


class Rollback(Base):
    def two(self, hosts="agy"):
        self.install(hosts)
        self.second = self.edit()
        self.update()

    def test_r1_only_one_previous_version_is_kept_per_host(self):
        self.two("agy,codex")
        for host in ("agy", "codex"):
            previous = self.binding(host)["previous"]
            self.assertEqual(previous["resolved_commit"], self.first)
            self.assertNotIn("previous", previous)
        self.assertEqual(len(self.revisions()), 2)
        self.edit(body="marker-three")
        self.update()
        self.assertEqual(self.binding()["previous"]["resolved_commit"], self.second)
        self.assertEqual(len(self.revisions()), 2)
        self.invoke("doctor")

    def test_r1_disabled_host_keeps_its_own_version(self):
        self.install("agy,codex")
        self.invoke("disable", "demo", "--host", "codex")
        self.edit()
        self.update()
        self.assertNotIn("previous", self.binding("codex"))
        rows = self.rollback()
        self.assertEqual([(r["host"], r["action"]) for r in rows],
                         [("agy", "rollback"), ("codex", "skip")])
        self.assertEqual(self.binding("codex")["status"], "disabled")

    def test_r1_development_snapshots_are_not_kept(self):
        self.dev()
        self.edit()
        self.update()
        self.assertNotIn("previous", self.binding())
        self.assertEqual(len(self.revisions()), 1)
        self.rollback(code=2)

    def test_r2_rollback_is_offline_and_selects_hosts(self):
        self.two("agy,codex")
        before = self.paths.ledger.read_bytes()
        self.assertEqual(self.rollback("--dry-run")[0]["preview"], True)
        self.assertEqual(before, self.paths.ledger.read_bytes())
        self.cat.unlink()
        with patch.object(git_ops, "git", side_effect=AssertionError), \
                patch.object(builder, "populate", side_effect=AssertionError):
            row, = self.rollback("--host", "agy")
        self.assertEqual((row["from"], row["to"]), (self.second, self.first))
        self.assertIn("marker-one", self.text())
        self.assertIn("marker-two", self.text("codex"))

    def test_r2_bundle_servers_follow_the_rollback(self):
        (self.repo / "SKILL.md").unlink()
        bundle(self.repo, HTTP)
        publish(self.repo)
        self.fake_claude()
        self.catalog("bundle")
        self.install("agy,codex,claude")
        keys = ("mcp_config", "config_toml", "claude")
        original = {k: self.paths.config(k).read_bytes() for k in keys}
        bundle(self.repo, HTTP.replace("18765", "18766").replace('"echo"', '"renamed"'))
        publish(self.repo)
        self.update()
        self.assertNotEqual(original, {k: self.paths.config(k).read_bytes() for k in keys})
        self.rollback()
        self.assertEqual(original, {k: self.paths.config(k).read_bytes() for k in keys})
        self.rollback()
        self.assertIn(b"18766", self.paths.config("config_toml").read_bytes())
        self.invoke("revert", "--yes")
        self.assertFalse(self.paths.ledger.exists())

    def test_r3_second_rollback_returns_to_the_newer_version(self):
        self.two()
        newer = self.binding()
        self.rollback()
        self.assertTrue(self.binding()["rolled_back"])
        self.rollback()
        self.assertEqual(self.binding(), newer)
        self.assertEqual(self.update()[0]["action"], "unchanged")

    def test_r4_rejected_version_is_held_until_a_newer_one(self):
        self.two()
        self.rollback()
        for args in ((), ("--dry-run",)):
            row, = self.update(*args)
            self.assertEqual(row["action"], "held")
            self.assertIn("newer", row["reason"])
        third = self.edit(body="marker-three")
        self.update()
        binding = self.binding()
        self.assertEqual(binding["resolved_commit"], third)
        self.assertNotIn("rolled_back", binding)
        self.assertEqual(binding["previous"]["resolved_commit"], self.first)
        self.assertEqual(len(self.revisions()), 2)

    def test_r4_unrelated_commits_do_not_release_the_rejected_version(self):
        self.nested()
        self.install()
        skill(self.repo / "demo", body="marker-two")
        publish(self.repo)
        self.update()
        self.rollback()
        self.unrelated()
        self.assertEqual(self.update()[0]["action"], "held")
        self.assertIn("marker-one", self.text())

    def test_r4_status_changes_and_reinstall_keep_the_choice(self):
        self.two()
        self.rollback()
        expected = self.binding()
        self.invoke("disable", "demo")
        self.invoke("enable", "demo")
        self.install()
        self.assertEqual(self.binding(), expected)

    def test_r4_third_party_needs_an_explicit_confirmation_again(self):
        self.catalog(sha=self.first)
        self.install()
        second = self.edit()
        self.catalog(sha=second)
        apply = "--apply-third-party", "--confirm-sha", second
        self.update(*apply)
        self.rollback()
        self.assertIn("+marker-two", self.update()[0]["diff"])
        self.install(code=5)
        self.assertEqual(self.binding()["resolved_commit"], self.first)
        self.update(*apply)
        self.assertEqual(self.binding()["resolved_commit"], second)

    def test_r5_damaged_previous_version_is_refused(self):
        self.two()
        target = Path(self.binding()["previous"]["install_dir"]) / "SKILL.md"
        before = self.paths.ledger.read_bytes()
        for status in ("enable", "disable"):
            self.invoke(status, "demo")
            before = self.data()["units"]
            content = target.read_bytes()
            write(target, content.decode("utf-8") + SECRET)
            self.rollback(code=5)
            target.unlink()
            self.rollback(code=2)
            target.write_bytes(content)
            self.assertEqual(before, self.data()["units"])
        self.invoke("enable", "demo")
        self.assertIn("marker-two", self.text())

    def test_r5_disabled_host_rolls_back_without_mounting(self):
        self.two()
        self.invoke("disable", "demo")
        self.rollback()
        binding = self.binding()
        self.assertEqual((binding["status"], binding["resolved_commit"]), ("disabled", self.first))
        self.assertFalse(fs_ops.exists_raw(Path(binding["skills"][0]["link_path"])))
        self.invoke("enable", "demo")
        self.assertIn("marker-one", self.text())

    def test_r6_failure_and_interruption_keep_the_current_version(self):
        self.two()
        binding, text = self.binding(), self.text()
        with self.one_failed_link():
            self.rollback(code=6)
        self.assertEqual((binding, text), (self.binding(), self.text()))
        with patch.object(fs_ops, "make_link", side_effect=KeyboardInterrupt), \
                patch("skill_hub.tx.recover"), self.assertRaises(KeyboardInterrupt):
            self.rollback()
        self.assertIsNotNone(self.data()["pending_tx"])
        self.invoke("enable", "demo")
        self.assertEqual((binding, text), (self.binding(), self.text()))
        self.assertEqual(len(self.revisions()), 2)
        self.rollback()
        self.assertIn("marker-one", self.text())

    def test_r6_external_changes_are_not_overwritten(self):
        self.two()
        link = self.binding()["skills"][0]
        fs_ops.drop_link(Path(link["link_path"]), Path(link["target_path"]))
        write(Path(link["link_path"]) / "SKILL.md", "mine\n")
        before = self.data()["units"]
        self.rollback(code=4)
        self.assertEqual(before, self.data()["units"])
        self.assertEqual((Path(link["link_path"]) / "SKILL.md").read_text("utf-8"), "mine\n")

    def test_r7_missing_previous_version_changes_nothing(self):
        self.rollback(code=2)
        self.install("agy,codex")
        self.edit()
        self.invoke("disable", "demo", "--host", "codex")
        before = self.data()["units"]
        self.assertIn("No previous", self.invoke("rollback", "demo", code=2)["errors"][0]["message"])
        self.assertEqual(before, self.data()["units"])
        self.update()
        before = self.data()["units"]
        self.rollback("--host", "agy,codex", code=2)
        self.assertEqual(before, self.data()["units"])

    def test_r8_uninstall_and_revert_remove_both_versions(self):
        self.two("agy,codex")
        self.invoke("uninstall", "demo", "--from", "agy")
        self.assertEqual(len(self.revisions()), 2)
        self.invoke("uninstall", "demo")
        self.assertEqual(self.revisions(), [])
        self.edit(body="marker-one")
        self.two()
        self.invoke("revert", "--yes")
        self.assertEqual(sorted(p.name for p in self.hub.iterdir()), ["hub.lock"])

    def test_r8_locked_previous_version_is_retried(self):
        self.two()
        with patch.object(fs_ops, "remove_tree", side_effect=PermissionError):
            self.invoke("uninstall", "demo", code=9)
        self.assertEqual(len(self.data()["pending_cleanup"]), 2)
        self.invoke("revert", "--yes")
        self.assertEqual(self.revisions(), [])

    def test_r9_list_names_the_previous_version(self):
        self.install()
        self.assertNotIn("previous", self.invoke("list")["results"][0]["hosts"]["agy"])
        self.edit()
        self.update()
        view = self.invoke("list")["results"][0]["hosts"]["agy"]
        self.assertEqual((view["previous"], view["rolled_back"]), (self.first[:12], False))
        self.rollback()
        self.assertTrue(self.invoke("list")["results"][0]["hosts"]["agy"]["rolled_back"])

    def test_ledger_rejects_an_unsafe_previous_path(self):
        self.two()
        data = self.data()
        previous = data["units"]["demo"]["hosts"]["agy"]["previous"]
        for field, value, code in (("install_dir", self.user.as_posix(), 5), ("rev_id", "../x", 1)):
            saved = previous[field]
            previous[field] = value
            write(self.paths.ledger, json.dumps(data))
            self.invoke("rollback", "demo", code=code)
            previous[field] = saved


if __name__ == "__main__":
    unittest.main()
