import errno
import hashlib
import json
import os
import stat
import subprocess
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

from support import HTTP, Sandbox, bundle, skill, write
from skill_hub import fs_ops, state, tx
from skill_hub.adapters import adapter, claude
from skill_hub.models import HubError, Report
from skill_hub.paths import resolve_command


class Transactions(Sandbox):
    def setUp(self):
        super().setUp()
        bundle(self.repo, HTTP)
        self.catalog("bundle")

    def test_r3_k05_partial_uninstall_requires_newly_freed_revision_cleanup(self):
        self.dev("agy,codex")
        self.invoke("disable", "demo", "--host", "codex")
        old = Path(self.binding("codex")["install_dir"])
        key = old.relative_to(self.paths.installed).as_posix()
        self.invoke("update", "demo")
        active = self.binding()
        self.assertNotEqual(active["rev_id"], old.name)
        with patch.object(fs_ops, "remove_tree", side_effect=PermissionError):
            result = self.invoke("uninstall", "demo", "--from", "codex", code=9)
            self.assertEqual(result["errors"][0]["kind"], "RECOVERY_REQUIRED")
            self.assertEqual(result["results"][0]["host"], "codex")
            self.assertEqual(self.data()["units"]["demo"]["hosts"], {"agy": active})
            self.assertEqual(self.data()["pending_cleanup"], [key])
            self.assertEqual(self.data()["deferred_gc"], [])
            self.assertEqual(self.data()["cleanup_hosts"], {key: ["codex"]})
            self.assertEqual(self.invoke("doctor", code=8)["errors"][0]["host"], "codex")
            self.invoke("update", "demo", code=9)
        self.invoke("enable", "demo")
        self.assertFalse(old.exists())
        self.assertEqual(self.data()["pending_cleanup"], [])
        self.invoke("doctor")
        self.invoke("revert", "--yes")

    def test_r3_k05_only_update_can_create_deferred_gc(self):
        self.dev()
        before = Path(self.binding()["install_dir"])
        bundle(self.repo, HTTP.replace("18765", "18766"))
        with patch.object(fs_ops, "remove_tree", side_effect=PermissionError):
            self.dev(code=9)
        key = before.relative_to(self.paths.installed).as_posix()
        self.assertEqual(self.data()["pending_cleanup"], [key])
        self.assertEqual(self.data()["deferred_gc"], [])
        self.invoke("revert", "--yes")

    def test_r3_k08_bad_registry_does_not_mask_mcp_drift(self):
        self.dev("agy,codex")
        registry = self.paths.config("skills_json")
        mcp = self.paths.config("mcp_config")
        original = registry.read_bytes(), mcp.read_bytes()
        write(registry, "{")
        self.invoke("revert", "--dry-run", code=7)
        mcp.write_bytes(original[1].replace(b"18765", b"18766"))
        files = (registry, mcp, self.paths.ledger, self.paths.config("config_toml"))
        before = {p: p.read_bytes() for p in files}
        with patch.object(state, "lock") as lock, patch.object(tx, "recover") as recover:
            for option in ("--dry-run", "--yes"):
                result = self.invoke("revert", option, code=4)
                self.assertEqual([e["code"] for e in result["errors"]], [4, 7])
                self.assertIn("mcpServers", result["errors"][0]["message"])
                self.assertEqual(result["results"], [])
            lock.assert_not_called()
            recover.assert_not_called()
        self.assertEqual(before, {p: p.read_bytes() for p in before})
        registry.write_bytes(original[0])
        mcp.write_bytes(original[1])
        self.invoke("revert", "--yes")

    def test_r3_k08_report_link_and_file_errors_across_hosts(self):
        self.fake_claude()
        self.dev("agy,codex,claude")
        keys = ("skills_json", "mcp_config", "config_toml", "claude")
        saved = {self.paths.config(k): self.paths.config(k).read_bytes() for k in keys}
        for path in saved:
            write(path, "{")
        links = []
        for host in ("agy", "codex", "claude"):
            item = self.binding(host)["skills"][0]
            link = Path(item["link_path"]), Path(item["target_path"])
            fs_ops.drop_link(*link)
            links.append(link)
        errors = self.invoke("revert", "--yes", code=4)["errors"]
        self.assertCountEqual([(e["host"], e["code"]) for e in errors],
                              [("agy", 4), ("agy", 7), ("agy", 7), ("codex", 4),
                               ("codex", 4), ("claude", 4), ("claude", 7)])
        for path, data in saved.items():
            path.write_bytes(data)
        for link in links:
            fs_ops.make_link(*link)
        self.invoke("revert", "--yes")

    def test_r3_k08_pending_host_error_does_not_mask_later_target(self):
        with patch.object(fs_ops, "make_link", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            self.dev("agy")
        ledger = self.paths.ledger.read_bytes()
        mcp = self.paths.config("mcp_config")
        registry = self.paths.config("skills_json")
        original = mcp.read_bytes(), registry.read_bytes()
        mcp.unlink()
        mcp.mkdir()
        write(registry, "{}")
        with patch.object(tx, "recover") as recover:
            errors = self.invoke("revert", "--yes", code=4)["errors"]
            self.assertEqual([e["code"] for e in errors], [4, 7])
            self.assertIn("skills_json", errors[0]["message"])
            recover.assert_not_called()
        self.assertEqual(ledger, self.paths.ledger.read_bytes())
        mcp.rmdir()
        mcp.write_bytes(original[0])
        registry.write_bytes(original[1])
        self.invoke("revert", "--yes")

    def test_r2_k01_unrelated_last_uninstall_does_not_promote_deferred_gc(self):
        self.dev()
        previous = Path(self.binding()["install_dir"])
        key = previous.relative_to(self.paths.installed).as_posix()
        other = self.root / "other"
        skill(other, "other")
        catalog = self.cat.read_text("utf-8")
        write(self.cat, catalog + '\n[capabilities.other]\ntype = "skill"\ntrust = "own"\n'
              'description = "Other"\n[capabilities.other.source]\nkind = "git"\n'
              f'url = "{other.as_uri()}"\n')
        remove_tree = fs_ops.remove_tree

        def locked(root, path):
            if path == previous:
                raise PermissionError
            remove_tree(root, path)

        with patch.object(fs_ops, "remove_tree", locked):
            self.invoke("update", "demo")
            self.invoke("install", "other", "--dev", str(other), "--to", "codex")
            self.invoke("uninstall", "other")
            self.assertEqual(self.data()["deferred_gc"], [key])
            self.assertEqual(self.data()["pending_cleanup"], [])
        self.invoke("enable", "demo")
        self.assertFalse(previous.exists())
        self.invoke("revert", "--yes")

    def test_r2_k05_new_rollback_locked_during_commit(self):
        self.dev("codex")
        unlink = Path.unlink

        def locked(path, *args, **kwargs):
            if path.parent == self.paths.journals and path.suffix == ".json" and path.exists():
                raise PermissionError
            return unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", locked):
            result = self.invoke("revert", "--yes", code=9)
            self.assertEqual(result["results"][0]["action"], "uninstall")
            journal, = self.paths.journals.glob("*.json")
            self.assertEqual(self.data()["pending_cleanup"], [journal.relative_to(self.paths.installed).as_posix()])
            self.assertEqual(self.data()["units"], {})
            self.assertIsNone(self.data()["pending_tx"])
            self.invoke("revert", "--dry-run")
            self.assertTrue(self.paths.ledger.exists() and journal.exists())
        self.invoke("revert", "--yes")
        self.assertFalse(self.paths.ledger.exists() or journal.exists())

    def test_r2_k05_revision_and_orphan_journal_retry_independently(self):
        self.dev("codex")
        directory = Path(self.binding("codex")["install_dir"])
        key = directory.relative_to(self.paths.installed).as_posix()
        journal_key = ".tx/" + "a" * 32 + "-config_toml.json"
        orphan = write(self.paths.installed / journal_key, "old config")
        data = self.data()
        data["pending_cleanup"].append(journal_key)
        write(self.paths.ledger, json.dumps(data))
        unlink = Path.unlink

        def locked(path, *args, **kwargs):
            if path == orphan:
                raise PermissionError
            return unlink(path, *args, **kwargs)

        with patch.object(fs_ops, "remove_tree", side_effect=PermissionError):
            with patch.object(Path, "unlink", locked):
                self.invoke("revert", "--yes", code=9)
                self.assertCountEqual(self.data()["pending_cleanup"], [key, journal_key])
            self.invoke("revert", "--yes", code=9)
            self.assertEqual(self.data()["pending_cleanup"], [key])
            self.assertFalse(orphan.exists())
            self.assertEqual(self.invoke("doctor", code=8)["errors"][0]["host"], "codex")
        self.invoke("revert", "--yes")
        self.assertFalse(self.paths.ledger.exists() or self.paths.installed.exists())

    def test_r2_k05_journal_cleanup_rejects_paths_outside_hub(self):
        name = ".tx/" + "a" * 32 + "-config_toml.json"
        outside = write(self.root / name, "untouched")
        for key in ("../" + name, outside.as_posix(), name + "/other", name + "\\..\\other",
                    name + ":stream", ".rollback-..", ".rollback-" + name + "/../other"):
            data = state.empty(self.paths)
            data.update(user_home=self.user.as_posix(), pending_cleanup=[key])
            write(self.paths.ledger, json.dumps(data))
            self.invoke("revert", "--yes", code=5)
            self.assertEqual(outside.read_text("utf-8"), "untouched")
            self.assertFalse((self.hub / "hub.lock").exists())

    @unittest.skipUnless(os.name == "nt", "Windows read-only reparse points")
    def test_r2_k10_readonly_junction_unlinks_without_changing_target(self):
        self.dev()
        outside = self.root / "outside"
        marker = skill(outside)
        junction = Path(self.binding()["install_dir"]) / "junction"
        fs_ops.make_link(junction, outside)
        before = outside.stat().st_file_attributes
        subprocess.run([resolve_command("attrib"), "+R", str(junction), "/L"], check=True)
        self.assertTrue(junction.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_READONLY)
        self.assertEqual(outside.stat().st_file_attributes, before)
        with patch.object(os, "chmod", wraps=os.chmod) as chmod:
            self.invoke("revert", "--yes")
        self.assertNotIn(junction, [call.args[0] for call in chmod.call_args_list])
        self.assertIsNone(fs_ops.info(junction))
        self.assertTrue(marker.exists())
        self.assertEqual(outside.stat().st_file_attributes, before)

    def test_r2_k16_both_hosts_retained_on_mandatory_cleanup_failure(self):
        for command in (("uninstall", "demo"), ("revert", "--yes")):
            self.dev("agy,codex")
            with patch.object(fs_ops, "remove_tree", side_effect=PermissionError):
                result = self.invoke(*command, code=9)
            self.assertEqual(result["errors"][0]["kind"], "RECOVERY_REQUIRED")
            self.assertEqual(result["results"], [
                dict(unit="demo", host=host, action="uninstall", preview=False) for host in ("agy", "codex")
            ])
            self.assertEqual(self.data()["units"], {})
            self.assertTrue(self.data()["pending_cleanup"])
            self.invoke("revert", "--yes")
            self.assertFalse(self.paths.ledger.exists())

    def test_r2_k18_pending_and_owner_schema(self):
        key = "demo/revisions/dev-abcdef12"
        for change in ({"pending_tx": []}, {"pending_tx": False}, {"pending_tx": "pending"},
                       {"cleanup_hosts": []}, {"cleanup_hosts": {key: ["agy"]}},
                       {"pending_cleanup": [key], "cleanup_hosts": {key: "agy"}},
                       {"pending_cleanup": [key], "cleanup_hosts": {key: ["other"]}}):
            data = dict(state.empty(self.paths), user_home=self.user.as_posix(), **change)
            write(self.paths.ledger, json.dumps(data))
            self.invoke("list", code=1)
            self.invoke("revert", "--yes", code=1)
            self.assertFalse((self.hub / "hub.lock").exists())
        data = dict(state.empty(self.paths), user_home=self.user.as_posix(), pending_cleanup=[key])
        write(self.paths.ledger, json.dumps(data))
        self.invoke("revert", "--yes")
        self.assertFalse(self.paths.ledger.exists())

    def test_r2_k18_pending_claude_cli_required_before_recovery(self):
        self.fake_claude()
        with patch.object(fs_ops, "make_link", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            self.dev("claude")
        self.assertTrue(self.data()["pending_tx"])
        ledger = self.paths.ledger.read_bytes()
        before = self.paths.config("claude").read_bytes()
        with patch("skill_hub.adapters.claude.resolve_command", return_value=None), patch.object(tx, "recover") as recover:
            for flag in ("--dry-run", "--yes"):
                doc = self.invoke("revert", flag, code=7)
                self.assertIn("Claude CLI missing", doc["errors"][0]["message"])
                self.assertEqual(self.paths.ledger.read_bytes(), ledger)
                self.assertEqual(self.paths.config("claude").read_bytes(), before)
            recover.assert_not_called()
        self.invoke("revert", "--yes")

    def test_def_01_make_link_race_preserves_squatter(self):
        original = fs_ops.make_link
        mount = self.paths.skills("agy") / "demo-skill"

        def race(path, target, **kwargs):
            if as_file:
                write(path, "external")
                raise FileExistsError
            path.mkdir(parents=True)
            original(path, target, **kwargs)

        for as_file in (False, True):
            with patch.object(fs_ops, "make_link", side_effect=race):
                self.dev(code=6 if as_file else 3)
            self.assertIsNone(self.data()["pending_tx"])
            self.assertFalse(self.paths.config("mcp_config").exists())
            self.assertFalse(self.paths.config("skills_json").exists())
            if as_file:
                self.assertEqual(mount.read_bytes(), b"external")
                mount.unlink()
            else:
                self.assertTrue(mount.is_dir() and not fs_ops.link(mount))
                mount.rmdir()

    def test_def_05_clear_read_only_without_following_links(self):
        self.dev()
        directory = Path(self.binding()["install_dir"]) / "readonly"
        leaf = write(directory / "nested/data", "test")
        external = self.root / "external"
        marker = skill(external)
        fs_ops.make_link(directory / "junction", external)
        before = marker.stat().st_mode
        leaf.chmod(0o444)
        leaf.parent.chmod(0o555)
        directory.chmod(0o555)
        with patch.object(os, "chmod", wraps=os.chmod) as chmod:
            self.invoke("revert", "--yes")
        self.assertFalse(directory.exists())
        self.assertEqual(marker.stat().st_mode, before)
        paths = [call.args[0] for call in chmod.call_args_list]
        for path in (directory, leaf.parent, leaf):
            self.assertIn(path, paths)
        self.assertNotIn(directory / "junction", paths)
        self.assertNotIn(marker, paths)

    def test_def_06_windows_lock_retries_and_timeout(self):
        handle, crt = Mock(), Mock()
        crt.locking.side_effect = [OSError(errno.EACCES, "busy")] * 220 + [None]
        with patch.object(state.time, "sleep") as sleep, \
                patch.object(state.time, "monotonic", side_effect=(i / 20 for i in range(221))), \
                patch.dict(os.environ, SKILL_HUB_LOCK_TIMEOUT_SEC="120"):
            state._windows_lock(handle, crt)
        self.assertEqual(sleep.call_count, 220)
        crt.locking.assert_called_with(handle.fileno(), crt.LK_NBLCK, 1)
        crt.locking.side_effect = OSError(errno.EDEADLK, "busy")
        with patch.dict(os.environ, SKILL_HUB_LOCK_TIMEOUT_SEC="0"), self.assertRaises(HubError):
            state._windows_lock(handle, crt)

    def test_def_09_claude_only_hashes_owned_public_fields(self):
        self.fake_claude()
        bundle(self.repo)
        self.dev("claude", "--build")
        key = "shub-demo--echo"
        path = self.paths.config("claude")
        obj = json.loads(path.read_bytes())
        servers = obj["mcpServers"]
        entry = servers[key]
        public = dict(type="stdio", command=entry["command"], args=entry["args"], env=["MODE"])
        encoded = json.dumps(public, sort_keys=True, separators=(",", ":")).encode()
        expected = hashlib.sha256(encoded).hexdigest()
        self.assertEqual(self.binding("claude")["mcp_servers"][0]["entry_sha256"], expected)
        secret = "opaque-sandbox-value"
        servers["external"] = {"private": [secret, {"nested": secret}]}
        entry.update(env={"MODE": secret}, headers={"Authorization": secret})
        write(path, json.dumps(obj))
        client = adapter(self.paths, self.data(), "demo", "claude")
        with patch.object(claude.json, "loads", wraps=json.loads) as loads:
            self.assertEqual(client.signatures({key}), {key: expected, "external": None})
        for call in loads.call_args_list:
            for skipped in (secret, "Authorization", "private"):
                self.assertNotIn(skipped, str(call.args[0]))
        self.assertNotIn(secret, json.dumps(self.invoke("doctor")))
        self.assertNotIn(secret, self.paths.ledger.read_text("utf-8"))
        for change in (dict(type="http"), dict(command="other"), dict(args=["other"]),
                       dict(url="https://example.org"), dict(env={"NEW": secret}), None):
            if change is None:
                del servers[key]
            else:
                servers[key] = dict(entry, **change)
            write(path, json.dumps(obj))
            self.assertIn(key, self.invoke("doctor", code=8)["errors"][0]["message"])
            self.assertEqual(self.invoke("list")["results"][0]["hosts"]["claude"]["status"], "diverged")
            original = path.read_bytes()
            with patch.object(claude, "invoke") as invoke:
                for args in (("update", "demo"), ("disable", "demo"), ("uninstall", "demo"),
                             ("revert", "--yes")):
                    doc = self.invoke(*args, code=4)
                    self.assertNotIn(secret, json.dumps(doc))
                invoke.assert_not_called()
            self.assertEqual(original, path.read_bytes())
            self.assertFalse(list(self.paths.journals.glob("*.json")))
        servers[key] = entry
        write(path, json.dumps(obj))
        ledger = self.data()
        del ledger["units"]["demo"]["hosts"]["claude"]["mcp_servers"][0]["entry_sha256"]
        write(self.paths.ledger, json.dumps(ledger))
        self.invoke("revert", "--yes", code=4)
        self.invoke("doctor", code=8)

    def test_def_10_revert_preflight_zero_writes(self):
        self.dev("codex")
        with patch.object(fs_ops, "make_link", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            self.dev("agy")
        lock = self.hub / "hub.lock"
        lock.unlink()
        codex = self.paths.config("config_toml")
        agy = self.paths.config("mcp_config")
        registry = self.paths.config("skills_json")
        files = (self.paths.ledger, codex, agy, registry)

        def snapshot():
            return [(p.read_bytes(), p.stat().st_mtime_ns) for p in files]

        for path in (codex, agy, registry):
            original = path.read_bytes()
            path.write_bytes(original.replace(b"18765", b"18766") if path != registry else b"{}")
            before = snapshot()
            with patch.object(tx, "recover") as recover, patch.object(state, "lock") as acquire:
                self.invoke("revert", "--yes", code=4)
                self.invoke("revert", "--dry-run", code=4)
                recover.assert_not_called()
                acquire.assert_not_called()
            self.assertEqual(before, snapshot())
            self.assertFalse(lock.exists())
            path.write_bytes(original)
        link = self.paths.skills("agy") / "demo-skill"
        link.mkdir(parents=True)
        self.invoke("revert", "--yes", code=4)
        self.assertFalse(lock.exists())
        link.rmdir()
        before = snapshot()
        self.invoke("revert", "--dry-run")
        self.assertEqual(before, snapshot())
        self.assertFalse(lock.exists())
        self.invoke("revert", "--yes")
        self.assertFalse(any(p.exists() for p in files))

    def test_def_10_pending_claude_rechecked_under_lock(self):
        self.fake_claude()
        with patch.object(fs_ops, "make_link", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            self.dev("claude")
        path = self.paths.config("claude")
        original = path.read_bytes()
        ledger = self.paths.ledger.read_bytes()
        acquire = state.lock

        @contextmanager
        def changed_while_waiting(paths):
            with acquire(paths):
                path.write_bytes(original.replace(b"18765", b"18766"))
                yield

        with patch.object(tx, "recover") as recover, patch.object(claude, "invoke") as invoke:
            with patch.object(state, "lock", changed_while_waiting):
                self.invoke("revert", "--yes", code=4)
            lock = self.hub / "hub.lock"
            lock.unlink()
            self.invoke("revert", "--yes", code=4)
            self.assertFalse(lock.exists())
            recover.assert_not_called()
            invoke.assert_not_called()
        self.assertEqual(self.paths.ledger.read_bytes(), ledger)
        path.write_bytes(original)
        self.invoke("revert", "--yes")
        self.assertEqual(json.loads(path.read_bytes())["mcpServers"], {})

    def test_def_10_interrupted_switch_post_state(self):
        self.fake_claude()
        create = fs_ops.make_link

        def interrupt(path, target, **kwargs):
            create(path, target, **kwargs)
            raise KeyboardInterrupt

        for host in ("agy", "codex", "claude"):
            bundle(self.repo, HTTP)
            self.dev(host)
            bundle(self.repo, HTTP.replace("18765", "18766"))
            with patch.object(fs_ops, "make_link", side_effect=interrupt), \
                    self.assertRaises(KeyboardInterrupt):
                self.invoke("update", "demo")
            before = self.paths.ledger.read_bytes()
            self.invoke("revert", "--dry-run")
            self.assertEqual(before, self.paths.ledger.read_bytes())
            self.invoke("revert", "--yes")
            self.assertFalse(self.paths.ledger.exists())
            self.assertFalse(self.paths.installed.exists())

    def test_def_11_update_defers_then_retries(self):
        self.dev()
        for action in ("disable", "revert"):
            directory = Path(self.binding()["install_dir"])
            key = directory.relative_to(self.paths.installed).as_posix()
            with patch.object(fs_ops, "remove_tree", side_effect=PermissionError):
                self.invoke("update", "demo")
                self.assertEqual(self.data()["deferred_gc"], [key])
                self.assertEqual(self.data()["pending_cleanup"], [])
                if action == "revert":
                    self.invoke("revert", "--yes", code=9)
                    self.assertIn(key, self.data()["pending_cleanup"])
                    self.assertEqual(self.data()["deferred_gc"], [])
            if action == "disable":
                self.invoke("disable", "demo")
                self.assertEqual(self.data()["deferred_gc"], [])
                self.invoke("enable", "demo")
            else:
                self.invoke("revert", "--yes")
                self.assertFalse(self.paths.ledger.exists())
            self.assertFalse(directory.exists())

    def test_def_13_bound_home_before_any_write(self):
        self.dev("agy,codex")
        self.assertEqual(self.data()["user_home"], self.user.as_posix())
        other = self.root / "other"
        lock = self.hub / "hub.lock"
        lock.unlink()
        before = self.paths.ledger.read_bytes()
        with patch.object(tx, "recover") as recover:
            for args in (("install", "demo", "--dev", str(other)), ("enable", "demo"),
                         ("disable", "demo"), ("update", "--all"), ("uninstall", "demo"),
                         ("bootstrap", "--all-default", "--yes"), ("revert", "--yes")):
                self.invoke(*args, "--user-home", str(other), code=3)
            recover.assert_not_called()
        self.assertFalse(other.exists() or lock.exists())
        self.assertEqual(before, self.paths.ledger.read_bytes())
        self.invoke("uninstall", "demo", "--user-home", str(self.user / ".." / "user"))
        self.assertEqual(self.data()["user_home"], self.user.as_posix())
        self.invoke("revert", "--yes")
        self.assertFalse(self.paths.ledger.exists())
        self.dev("codex", "--user-home", str(other))
        self.assertEqual(self.data()["user_home"], other.as_posix())

    def test_def_13_pending_only_home_binding(self):
        with patch.object(fs_ops, "make_link", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            self.dev("agy")
        for key in ("pending_tx", "pending_cleanup"):
            data = self.data()
            self.assertTrue(data[key])
            self.assertFalse(data["units"] or data["host_baselines"])
            self.assertEqual(data["user_home"], self.user.as_posix())
            lock = self.hub / "hub.lock"
            lock.unlink()
            before = self.paths.ledger.read_bytes()
            self.invoke("revert", "--yes", "--user-home", str(self.root / "other"), code=3)
            self.assertFalse(lock.exists())
            self.assertEqual(before, self.paths.ledger.read_bytes())
            if key == "pending_tx":
                with patch.object(fs_ops, "remove_tree", side_effect=PermissionError):
                    self.invoke("revert", "--yes", code=9)
        self.assertEqual(self.invoke("doctor", code=8)["errors"][0]["host"], "agy")
        self.invoke("revert", "--yes")
        self.assertFalse(self.paths.ledger.exists())

    def test_def_17_boolean_schema_version(self):
        data = state.empty(self.paths)
        data["schema_version"] = True
        write(self.paths.ledger, json.dumps(data))
        self.invoke("list", code=1)
        self.invoke("revert", "--yes", code=1)
        self.assertFalse((self.hub / "hub.lock").exists())

    def test_interruption_recovered_on_next_write(self):
        config = self.paths.config("mcp_config")
        original = b'{ "external": 43 }\n'
        write(config, original.decode())
        with patch.object(fs_ops, "make_link", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.dev()
        self.assertEqual(self.data()["pending_tx"]["started"], 3)
        self.assertIn("shub-demo--echo", json.loads(config.read_bytes())["mcpServers"])
        before = self.paths.ledger.read_bytes()
        error = self.invoke("doctor", code=8)["errors"][0]
        self.assertEqual((error["unit"], error["host"], error["step"]),
                         ("demo", "agy", "3/3 link demo-skill"))
        self.invoke("list")
        self.invoke("revert", "--dry-run")
        self.assertEqual(before, self.paths.ledger.read_bytes())
        self.invoke("revert", "--yes")
        self.assertEqual(config.read_bytes(), original)
        self.assertFalse(list(self.paths.journals.glob("*.json")))
        self.assertFalse(self.paths.installed.exists())

    def test_incomplete_compensation_refuses_concurrent_edits(self):
        file = self.paths.config("mcp_config")
        observed = []

        def interfere(*args, **kwargs):
            observed.append(file.read_bytes())
            write(file, '{"new":1}')
            raise OSError

        with patch.object(fs_ops, "make_link", side_effect=interfere):
            self.dev(code=9)
        self.assertIsNotNone(self.data()["pending_tx"])
        self.invoke("revert", "--yes", code=4)
        self.assertEqual(file.read_bytes(), b'{"new":1}')
        file.write_bytes(observed[0])
        self.dev()
        self.assertIsNone(self.data()["pending_tx"])
        self.invoke("revert", "--yes")

    def test_claude_rollback_and_order(self):
        self.fake_claude()
        file = self.paths.config("claude")
        write(file, '{"mcpServers":{"external":{}},"untouched":"sensitive-host-setting"}')
        calls = []
        original = claude.invoke

        def trace(paths, name, entry, **kwargs):
            self.assertFalse((paths.skills("claude") / "demo-skill").exists())
            calls.append("remove" if entry is None else "add")
            original(paths, name, entry, **kwargs)

        with patch.object(claude, "invoke", side_effect=trace):
            with patch.object(fs_ops, "make_link", side_effect=OSError):
                self.dev("claude", code=6)
            self.assertEqual(calls, ["add", "remove"])
            self.dev("claude")
            self.assertNotIn("sensitive-host-setting", self.paths.ledger.read_text("utf-8"))
            self.invoke("disable", "demo")
            self.assertEqual(calls, ["add", "remove", "add", "remove"])
        self.assertEqual(json.loads(file.read_bytes())["mcpServers"], {"external": {}})
        self.invoke("revert", "--yes")

    def test_missing_cli_and_mcp_conflicts(self):
        with patch("skill_hub.adapters.claude.resolve_command", return_value=None):
            self.dev("claude", code=7)
        self.fake_claude()
        for key, host in [("claude", "claude"), ("mcp_config", "agy"), ("config_toml", "codex")]:
            original = ('[mcp_servers.shub-demo--echo]\nurl = "outside"\n' if host == "codex"
                        else '{"mcpServers":{"shub-demo--echo":{}}}')
            path = write(self.paths.config(key), original)
            self.dev(host, code=3)
            self.assertEqual(path.read_bytes(), original.encode())

    def test_partial_precedence(self):
        report = Report(successes=1)
        for code, expected in ((6, 12), (4, 4), (9, 9)):
            report.fail(HubError(code, "test"))
            self.assertEqual(report.code, expected)

    def test_def_11_gc_lock_and_nested_junction(self):
        self.dev()
        directory = Path(self.binding()["install_dir"])
        target = self.root / "outside"
        marker = skill(target)
        junction = directory / "nested"
        fs_ops.make_link(junction, target)
        self.assertTrue(fs_ops.matches(junction, target))
        if os.name == "nt":
            self.assertTrue(junction.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)
            self.assertEqual(junction.lstat().st_reparse_tag, stat.IO_REPARSE_TAG_MOUNT_POINT)
        with self.assertRaises(HubError):
            fs_ops.remove_tree(self.paths.installed, target)
        with patch.object(fs_ops, "remove_tree", side_effect=PermissionError):
            self.invoke("uninstall", "demo", code=9)
            key = directory.relative_to(self.paths.installed).as_posix()
            self.assertEqual(self.data()["pending_cleanup"], [key])
            self.assertEqual(self.data()["deferred_gc"], [])
            self.invoke("revert", "--yes", code=9)
            self.assertTrue(self.paths.ledger.is_file())
            self.assertEqual(self.data()["pending_cleanup"], [key])
            failure = self.invoke("doctor", code=8)["errors"][0]
            self.assertEqual((failure["unit"], failure["host"], failure["step"]),
                             ("demo", "agy", "remove_tree"))
            self.assertIn(key, failure["message"])
        self.assertTrue(directory.exists())
        self.invoke("revert", "--yes")
        self.assertFalse(self.paths.ledger.exists())
        self.assertFalse(directory.exists())
        self.assertTrue(marker.exists())

    def test_failed_switch_restores_mcp_and_revision(self):
        self.dev("agy,codex")
        old = self.binding()
        updated = HTTP.replace(":18765", ":18766")
        bundle(self.repo, updated)
        backup = self.paths.config("mcp_config").read_bytes()
        create = fs_ops.make_link

        def fail(path, target, **kwargs):
            if path.parent == self.paths.skills("agy") and old["rev_id"] not in str(target):
                raise OSError
            create(path, target, **kwargs)

        with patch.object(fs_ops, "make_link", side_effect=fail):
            self.invoke("update", "--all", code=12)
        self.assertEqual(self.paths.config("mcp_config").read_bytes(), backup)
        self.assertEqual(self.binding(), old)
        self.assertNotEqual(self.binding("codex")["rev_id"], old["rev_id"])
        self.invoke("doctor")
        self.invoke("revert", "--yes")

    def test_empty_config_rollback_no_changes(self):
        agy = write(self.paths.config("mcp_config"), "")
        with patch.object(fs_ops, "make_link", side_effect=OSError):
            self.dev(code=6)
        self.assertEqual(agy.read_bytes(), b"")
        self.assertFalse(self.paths.config("skills_json").exists())
        self.assertEqual(self.data()["units"], {})
        self.assertIsNone(self.data()["pending_tx"])

    def test_crash_after_commit_preserves_new_binding(self):
        write(self.paths.config("mcp_config"), '{"external":1}')
        with patch.object(tx, "collect_journals", side_effect=[None, KeyboardInterrupt, None]):
            with self.assertRaises(KeyboardInterrupt):
                self.dev()
        self.assertIsNone(self.data()["pending_tx"])
        self.assertTrue(list(self.paths.journals.glob("*.json")))
        self.assertEqual(self.invoke("doctor", code=8)["errors"][0]["step"], "unlink")
        self.assertTrue(list(self.paths.journals.glob("*.json")))
        self.dev()
        self.assertFalse(list(self.paths.journals.glob("*.json")))
        self.invoke("revert", "--yes")
        self.assertEqual(json.loads(self.paths.config("mcp_config").read_bytes()), {"external": 1})
