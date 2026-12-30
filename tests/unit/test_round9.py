"""Round 9 regressions for AGY discovery, binary lint and revert preflight."""

import json
from pathlib import Path
from unittest.mock import patch

from support import HTTP, Sandbox, bundle, publish, skill, write
from skill_hub import fs_ops, state, tx


class Antigravity(Sandbox):
    def setUp(self):
        super().setUp()
        skill(self.repo)
        self.registry = self.paths.config("skills_json")
        self.entry = {"path": (self.hub / "mounts/agy/skills").resolve().as_posix()}

    def test_fresh_install_registers_entries_and_revert_deletes_file(self):
        publish(self.repo)
        self.install()
        self.assertEqual(json.loads(self.registry.read_bytes()), {"entries": [self.entry]})
        self.invoke("doctor")
        self.invoke("revert", "--yes")
        self.assertFalse(self.registry.exists() or self.paths.ledger.exists())

    def test_object_registry_always_uses_entries_and_round_trips_bytes(self):
        for original in ("", " \t\r\n", "{}", '{ "other" : 1 }\n', '{"entries": [  ]}',
                         '{"skills":[],"paths":["first"],"skillPaths":[{"path":"second"}]}'):
            with self.subTest(original=original):
                write(self.registry, original)
                self.dev()
                expected = json.loads(original) if original.strip() else {}
                self.assertEqual(json.loads(self.registry.read_bytes()), dict(expected, entries=[self.entry]))
                self.invoke("revert", "--yes")
                self.assertEqual(self.registry.read_bytes(), original.encode() if original.strip() else b"")

    def test_external_entries_filters_and_shadow_detection(self):
        external = self.root / "external"
        entries = [{"path": "first", "exclude": ["other"]},
                   {"path": external.as_posix(), "include_only": ["demo"]}]
        original = json.dumps({"entries": entries, "skills": ["legacy"]}, indent=4) + "\r\n"
        write(self.registry, original)
        self.dev()
        self.assertEqual(json.loads(self.registry.read_bytes()),
                         {"entries": [*entries, self.entry], "skills": ["legacy"]})
        skill(external / "demo")
        self.invoke("doctor", code=8)
        self.invoke("revert", "--yes")
        self.assertEqual(self.registry.read_bytes(), original.encode())
        error, = self.dev(code=3)["errors"]
        self.assertIn((external / "demo").as_posix(), error["message"])
        self.assertEqual(self.registry.read_bytes(), original.encode())

    def test_managed_entry_moved_from_entries_to_paths_diverges(self):
        self.dev()
        data = json.loads(self.registry.read_bytes())
        data["paths"] = [data["entries"].pop()]
        write(self.registry, json.dumps(data))
        before = self.registry.read_bytes(), self.paths.ledger.read_bytes()
        for args in (("disable", "demo"), ("revert", "--yes")):
            error, = self.invoke(*args, code=4)["errors"]
            self.assertEqual(error["kind"], "DIVERGED")
            self.assertEqual((self.registry.read_bytes(), self.paths.ledger.read_bytes()), before)

    def test_r8_k03_renamed_junction_precedes_unowned_path_conflict(self):
        name = "fixture-skill"
        skill(self.repo, name)
        write(self.cat, self.cat.read_text("utf-8").replace("capabilities.demo", "capabilities." + name))
        publish(self.repo)
        root = self.paths.skills("agy")
        for args in (("disable", name, "--host", "agy"), ("uninstall", name),
                     ("update", name), ("disable", name, "--host", "agy,codex")):
            with self.subTest(args=args):
                self.invoke("install", name, "--to", "agy,codex")
                link = root / name
                target = link.resolve()
                renamed = link.rename(root / "renamed")
                error, = self.invoke(*args, code=4)["errors"]
                self.assertEqual((error["host"], error["kind"]), ("agy", "DIVERGED"))
                self.assertTrue(fs_ops.matches(renamed, target))
                self.assertFalse(fs_ops.exists_raw(link))
                self.assertTrue((target / "SKILL.md").is_file())
                renamed.rename(link)
                self.invoke("revert", "--yes")


class BinaryLint(Sandbox):
    def test_r8_k01_metadata_parsing_cannot_mask_a_binary_token(self):
        bundle(self.repo, HTTP)
        self.catalog("bundle")
        self.dev("codex")
        directory = Path(self.binding("codex")["install_dir"])
        self.invoke("disable", "demo")
        for path in (directory / "skills/demo-skill/SKILL.md", directory / "skill-bundle.toml"):
            original = path.read_bytes()
            for value in (b"caf\xe9\nghp_synthetic_example", b"\0Bearer synthetic_secret_token_987654321"):
                with self.subTest(path=path.name, value=value):
                    path.write_bytes(original + value)
                    self.assert_secret_failure(self.invoke("doctor", code=8))
                    self.assert_secret_failure(self.invoke("enable", "demo", code=5))
                    path.write_bytes(original)
        self.invoke("revert", "--yes")

    def test_r8_k01_git_dev_enable_and_doctor_reject_binary_secrets(self):
        skill(self.repo)
        blob = self.repo / "blob"
        for value in (b"caf\xe9\nghp_synthetic_example", b"\0eyJhbGciOiJub25lIn0.e30.signature",
                      b"\0Bearer synthetic_secret_token_987654321"):
            with self.subTest(value=value):
                blob.write_bytes(value)
                publish(self.repo)
                for install in (self.install, self.dev):
                    self.assert_secret_failure(install("codex", code=5))
                    self.assertFalse(self.paths.installed.exists() or self.paths.skills("codex").exists())
                blob.write_bytes(b"caf\xe9")
                self.dev("codex")
                installed = Path(self.binding("codex")["install_dir"]) / blob.name
                installed.write_bytes(value)
                report = self.invoke("doctor", code=8)
                self.assert_secret_failure(report)
                self.assertEqual(report["results"][0]["status"], "FAIL")
                self.invoke("disable", "demo")
                before = self.paths.ledger.read_bytes()
                self.assert_secret_failure(self.invoke("enable", "demo", code=5))
                self.assertEqual(self.paths.ledger.read_bytes(), before)
                self.assertFalse(self.paths.skills("codex").exists())
                self.invoke("revert", "--yes")

    def assert_secret_failure(self, report):
        error, = report["errors"]
        expected = (8, "DOCTOR_FAILED") if report["command"] == "doctor" else (5, "SECURITY")
        self.assertEqual((error["code"], error["kind"]), expected)
        self.assertNotRegex(json.dumps(report), "ghp_|eyJ|synthetic_secret")


class OrphanBaselines(Sandbox):
    def orphan(self):
        data = self.data()
        data["units"].clear()
        write(self.paths.ledger, json.dumps(data))
        (self.hub / "hub.lock").unlink()

    def assert_blocked(self, code, *files):
        before = {p: (p.read_bytes(), p.stat().st_mtime_ns) if p.exists() else None
                  for p in (self.paths.ledger, *files)}
        with patch.object(state, "lock", wraps=state.lock) as lock, \
                patch.object(tx, "recover", wraps=tx.recover) as recover, \
                patch.object(fs_ops, "atomic", wraps=fs_ops.atomic) as atomic:
            report = self.invoke("revert", "--yes", code=code)
            self.assertEqual(report["errors"][0]["code"], code)
            lock.assert_not_called()
            recover.assert_not_called()
            atomic.assert_not_called()
        self.assertFalse((self.hub / "hub.lock").exists())
        self.assertEqual(before, {p: (p.read_bytes(), p.stat().st_mtime_ns) if p.exists() else None
                                  for p in before})
        return report

    def test_r8_k02_codex_fingerprint_without_units_checked_before_lock(self):
        bundle(self.repo, HTTP)
        publish(self.repo)
        self.catalog("bundle")
        self.install("codex")
        self.orphan()
        config = self.paths.config("config_toml")
        original = config.read_bytes()
        self.assertIn(b"enabled = true", original)
        config.write_bytes(original.replace(b"enabled = true", b"enabled = false"))
        report = self.assert_blocked(4, config)
        self.assertEqual(report["errors"][0]["kind"], "DIVERGED")
        # Even an unchanged fingerprint cannot make a TOML string a live block.
        config.write_bytes(b"notes = '''\n" + original + b"'''\n")
        self.assert_blocked(4, config)
        config.unlink()
        self.assert_blocked(4, config)
        config.write_bytes(original)
        self.assert_blocked(9, config)

    def test_r8_k02_registry_without_units_checked_independently_of_mounts(self):
        skill(self.repo)
        self.dev()
        link = self.binding()["skills"][0]
        fs_ops.drop_link(Path(link["link_path"]), link["target_path"])
        self.orphan()
        registry = self.paths.config("skills_json")
        self.assert_blocked(9, registry)
        data = json.loads(registry.read_bytes())
        write(registry, json.dumps({"paths": data["entries"]}))
        self.assert_blocked(4, registry)
        registry.unlink()
        self.assert_blocked(4, registry)

    def test_r8_k02_intact_registry_does_not_mask_other_orphan_drift(self):
        bundle(self.repo, HTTP)
        self.catalog("bundle")
        self.dev("agy,codex")
        link = self.binding()["skills"][0]
        fs_ops.drop_link(Path(link["link_path"]), link["target_path"])
        self.orphan()
        registry = self.paths.config("skills_json")
        mcp = self.paths.config("mcp_config")
        codex = self.paths.config("config_toml")
        mcp.unlink()
        codex.write_bytes(codex.read_bytes().replace(b"enabled = true", b"enabled = false"))
        report = self.assert_blocked(4, registry, mcp, codex)
        self.assertCountEqual([(e["host"], e["code"]) for e in report["errors"]],
                              [("agy", 9), ("agy", 4), ("codex", 4)])

    def test_r8_k02_revert_cannot_report_success_with_residual_state(self):
        skill(self.repo)
        self.dev("codex")
        self.invoke("disable", "demo")
        data = self.data()
        data["units"]["demo"]["hosts"].clear()
        write(self.paths.ledger, json.dumps(data))
        self.invoke("revert", "--yes", code=9)
        self.assertEqual(self.data(), data)
