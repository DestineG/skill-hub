"""Unit tests for catalog-level OS platforms gating."""

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from skill_hub import cli, config, git_ops
from skill_hub.models import HubError


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _make_skill_repo(root: Path, name: str) -> Path:
    repo = root / name
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: Test skill {name}.\n---\n\n# {name}\n",
        encoding="utf-8",
    )
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    return repo


def _write_catalog(path: Path, win_repo: Path, any_repo: Path, *, default_bootstrap: bool = False) -> Path:
    db = "true" if default_bootstrap else "false"
    path.write_text(
        'schema_version = 1\n\n'
        '[defaults]\n'
        'hosts = ["agy", "claude", "codex"]\n\n'
        '[capabilities.win-only]\n'
        'type = "skill"\n'
        'trust = "own"\n'
        'description = "Windows only skill"\n'
        f'default_bootstrap = {db}\n'
        'platforms = ["windows"]\n'
        '[capabilities.win-only.source]\n'
        'kind = "git"\n'
        f'url = "{win_repo.as_uri()}"\n'
        'ref = "main"\n\n'
        '[capabilities.any-os]\n'
        'type = "skill"\n'
        'trust = "own"\n'
        'description = "Cross-platform skill"\n'
        f'default_bootstrap = {db}\n'
        '[capabilities.any-os.source]\n'
        'kind = "git"\n'
        f'url = "{any_repo.as_uri()}"\n'
        'ref = "main"\n',
        encoding="utf-8",
    )
    return path


def _run_cli(user_home: Path, hub_home: Path, catalog: Path, *args: str) -> tuple[int, dict]:
    buf = []
    with mock.patch("builtins.print", side_effect=lambda s: buf.append(s)):
        code = cli.main([
            "--user-home", str(user_home),
            "--hub-home", str(hub_home),
            "--catalog", str(catalog),
            "--json",
            *args,
        ])
    return code, json.loads("".join(buf))


class PlatformSupportTests(unittest.TestCase):
    def test_current_platform_mapping_and_supported(self):
        cases = [
            ("win32", "windows"),
            ("linux", "linux"),
            ("linux2", "linux"),
            ("darwin", "macos"),
            ("freebsd13", None),
        ]
        for raw, expected in cases:
            with self.subTest(sys_platform=raw), mock.patch.object(config.sys, "platform", raw):
                self.assertEqual(config.current_platform(), expected)
                self.assertTrue(config.supported({}))
                self.assertEqual(config.supported({"platforms": ["windows"]}), expected == "windows")

    def test_catalog_platforms_validation_errors(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            repo = _make_skill_repo(tmp, "demo")
            bad_snippets = [
                'platforms = []\n',
                'platforms = ["win32"]\n',
                'platforms = ["windows", "windows"]\n',
                'platforms = "windows"\n',
                'platforms = [1]\n',
            ]
            for extra in bad_snippets:
                cat = tmp / "bad.toml"
                cat.write_text(
                    'schema_version = 1\n[defaults]\nhosts = ["agy"]\n'
                    '[capabilities.demo]\ntype = "skill"\ntrust = "own"\ndescription = "x"\n'
                    f'{extra}'
                    '[capabilities.demo.source]\nkind = "git"\n'
                    f'url = "{repo.as_uri()}"\nref = "main"\n',
                    encoding="utf-8",
                )
                with self.subTest(extra=extra.strip()), self.assertRaises(HubError) as ctx:
                    config.catalog(cat)
                self.assertEqual(ctx.exception.code, 2)

            cat_def = tmp / "bad_defaults.toml"
            cat_def.write_text(
                'schema_version = 1\n[defaults]\nhosts = ["agy"]\nplatforms = ["windows"]\n'
                '[capabilities.demo]\ntype = "skill"\ntrust = "own"\ndescription = "x"\n'
                '[capabilities.demo.source]\nkind = "git"\n'
                f'url = "{repo.as_uri()}"\nref = "main"\n',
                encoding="utf-8",
            )
            with self.assertRaises(HubError) as ctx:
                config.catalog(cat_def)
            self.assertEqual(ctx.exception.code, 2)

    def test_install_rejected_before_lock_recover_or_clone(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td).resolve()
            win_repo = _make_skill_repo(tmp, "win-only")
            any_repo = _make_skill_repo(tmp, "any-os")
            cat = _write_catalog(tmp / "catalog.toml", win_repo, any_repo)
            uh, hh = tmp / "home", tmp / "hub"
            (uh / ".claude").mkdir(parents=True)

            with mock.patch.object(config.sys, "platform", "linux"), \
                 mock.patch.object(git_ops, "resolve", side_effect=AssertionError("must not clone")):
                for args in (
                    ("install", "win-only", "--to", "claude"),
                    ("install", "win-only", "--to", "claude", "--dry-run"),
                    ("install", "win-only", "--to", "claude", "--dev", str(win_repo)),
                ):
                    code, payload = _run_cli(uh, hh, cat, *args)
                    self.assertEqual(code, 2)
                    self.assertFalse(payload["ok"])
                    self.assertIn("Unsupported platform: linux", payload["errors"][0]["message"])
                    self.assertFalse(hh.exists())

            # Existing pending_tx state.json must remain byte-identical when rejected
            hh.mkdir(parents=True)
            ledger = hh / "state.json"
            raw_state = json.dumps({
                "schema_version": 1,
                "hub_home": hh.as_posix(),
                "user_home": uh.as_posix(),
                "updated_at": "2026-01-01T00:00:00Z",
                "host_baselines": {},
                "units": {},
                "pending_tx": {
                    "id": "a" * 32,
                    "unit": "any-os",
                    "host": "claude",
                    "user_home": uh.as_posix(),
                    "started": 0,
                    "actions": [],
                },
                "deferred_gc": [],
                "pending_cleanup": [],
            }).encode("utf-8")
            ledger.write_bytes(raw_state)
            with mock.patch.object(config.sys, "platform", "linux"):
                code, payload = _run_cli(uh, hh, cat, "install", "win-only", "--to", "claude")
                self.assertEqual(code, 2)
                self.assertIn("Unsupported platform: linux", payload["errors"][0]["message"])
            self.assertEqual(ledger.read_bytes(), raw_state)

    def test_bootstrap_skips_unsupported_and_installs_supported(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td).resolve()
            win_repo = _make_skill_repo(tmp, "win-only")
            any_repo = _make_skill_repo(tmp, "any-os")
            cat = _write_catalog(tmp / "catalog.toml", win_repo, any_repo, default_bootstrap=True)
            uh, hh = tmp / "home", tmp / "hub"
            (uh / ".claude").mkdir(parents=True)

            with mock.patch.object(config.sys, "platform", "linux"):
                # Preview without --yes shows skip row
                code_p, pay_p = _run_cli(uh, hh, cat, "bootstrap", "--select", "win-only,any-os", "--to", "claude")
                self.assertEqual(code_p, 0)
                skips_p = [r for r in pay_p["results"] if r.get("action") == "skip"]
                self.assertEqual(len(skips_p), 1)
                self.assertEqual(skips_p[0]["unit"], "win-only")
                self.assertEqual(skips_p[0]["reason"], "unsupported_platform")
                self.assertTrue(skips_p[0]["preview"])

                # Real bootstrap with --all-default --yes skips win-only and installs any-os cleanly
                code, pay = _run_cli(uh, hh, cat, "bootstrap", "--all-default", "--to", "claude", "--yes")
                self.assertEqual(code, 0)
                self.assertTrue(pay["ok"])
                skips = [r for r in pay["results"] if r.get("action") == "skip"]
                self.assertEqual([s["unit"] for s in skips], ["win-only"])
                self.assertTrue((uh / ".claude" / "skills" / "any-os").exists())
                state_data = json.loads((hh / "state.json").read_text(encoding="utf-8"))
                self.assertNotIn("win-only", state_data["units"])
                self.assertIn("any-os", state_data["units"])

                # All skipped returns exit 0
                hh2 = tmp / "hub2"
                code_s, pay_s = _run_cli(uh, hh2, cat, "bootstrap", "--select", "win-only", "--to", "claude", "--yes")
                self.assertEqual(code_s, 0)
                self.assertEqual(pay_s["results"][0]["action"], "skip")

    def test_update_doctor_uninstall_and_catalog_after_platform_switch(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td).resolve()
            win_repo = _make_skill_repo(tmp, "win-only")
            any_repo = _make_skill_repo(tmp, "any-os")
            cat = _write_catalog(tmp / "catalog.toml", win_repo, any_repo)
            uh, hh = tmp / "home", tmp / "hub"
            (uh / ".claude").mkdir(parents=True)

            # Install both while simulated on Windows
            with mock.patch.object(config.sys, "platform", "win32"):
                self.assertEqual(_run_cli(uh, hh, cat, "install", "win-only", "--to", "claude")[0], 0)
                self.assertEqual(_run_cli(uh, hh, cat, "install", "any-os", "--to", "claude")[0], 0)

            # Commit an update to any-os
            (any_repo / "SKILL.md").write_text(
                "---\nname: any-os\ndescription: Updated cross-platform skill.\n---\n\n# any-os v2\n",
                encoding="utf-8",
            )
            _git(any_repo, "add", ".")
            _git(any_repo, "commit", "-m", "v2")

            # Switch simulated OS to Linux
            with mock.patch.object(config.sys, "platform", "linux"):
                # catalog shows platforms & supported accurately
                code_c, pay_c = _run_cli(uh, hh, cat, "catalog")
                self.assertEqual(code_c, 0)
                by_name = {r["name"]: r for r in pay_c["results"]}
                self.assertEqual(by_name["win-only"]["platforms"], ["windows"])
                self.assertFalse(by_name["win-only"]["supported"])
                self.assertIsNone(by_name["any-os"]["platforms"])
                self.assertTrue(by_name["any-os"]["supported"])

                # update win-only fails exit 2 with state.json unchanged
                ledger = hh / "state.json"
                before_bytes = ledger.read_bytes()
                code_u, pay_u = _run_cli(uh, hh, cat, "update", "win-only")
                self.assertEqual(code_u, 2)
                self.assertIn("uninstall win-only", pay_u["errors"][0]["message"])
                self.assertEqual(ledger.read_bytes(), before_bytes)

                # update --all exits 12 (any-os updated, win-only rejected)
                code_all, pay_all = _run_cli(uh, hh, cat, "update", "--all")
                self.assertEqual(code_all, 12)
                self.assertTrue(any(r.get("unit") == "any-os" and r.get("action") == "update" for r in pay_all["results"]))
                self.assertTrue(any(e.get("unit") == "win-only" and e.get("code") == 2 for e in pay_all["errors"]))

                # doctor fails exit 8 on win-only
                code_d, pay_d = _run_cli(uh, hh, cat, "doctor")
                self.assertEqual(code_d, 8)
                self.assertTrue(any(r["unit"] == "win-only" and r["status"] == "FAIL" for r in pay_d["results"]))
                self.assertTrue(any(r["unit"] == "any-os" and r["status"] == "PASS" for r in pay_d["results"]))

                # uninstall win-only remains available and exits 0
                code_un, _ = _run_cli(uh, hh, cat, "uninstall", "win-only")
                self.assertEqual(code_un, 0)
                self.assertEqual(_run_cli(uh, hh, cat, "doctor")[0], 0)


if __name__ == "__main__":
    unittest.main()
