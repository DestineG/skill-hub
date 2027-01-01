"""Run real command processes with only local repositories, loopback and a fake Claude CLI."""

import json
import os
import shutil
import subprocess
import sys
import threading
import time
import tomllib
import unittest
from contextlib import chdir
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "unit"))
from support import HTTP, MANIFEST, ROOT, STDIO, Sandbox, bundle, publish, skill, write
from skill_hub import state
from skill_hub.paths import resolve_command


class Commands(Sandbox):
    def test_r9_k04_managed_drift_precedes_shadow_on_multi_host_enable(self):
        skill(self.repo / "skills/fixture-http", "fixture-http")
        write(self.repo / "skill-bundle.toml", HTTP.replace("demo-skill", "fixture-http"))
        self.catalog("bundle")
        publish(self.repo)
        self.install("agy,codex")
        self.invoke("disable", "demo", "--host", "agy")
        config = self.paths.config("config_toml")
        original = config.read_bytes()
        config.write_bytes(original.replace(b"18765", b"18766"))
        shadow = self.user / ".agents/skills/fixture-http"
        shadow.mkdir(parents=True)
        link = self.paths.skills("codex") / "fixture-http"
        before = (config.read_bytes(), config.stat().st_mtime_ns, link.lstat().st_ino, self.binding("codex"))
        doc = self.invoke("enable", "demo", code=4)
        error, = doc["errors"]
        self.assertEqual((error["host"], error["kind"]), ("codex", "DIVERGED"))
        self.assertIn("mcp_servers.shub-demo--echo", error["message"])
        self.assertEqual(self.binding()["status"], "enabled")
        self.assertEqual((config.read_bytes(), config.stat().st_mtime_ns, link.lstat().st_ino,
                          self.binding("codex")), before)
        config.write_bytes(original)
        self.invoke("enable", "demo", "--host", "codex", code=3)
        self.invoke("revert", "--yes")
        self.assertTrue(shadow.is_dir())

    def test_r9_k05_multiline_markers_before_and_after_install(self):
        bundle(self.repo, HTTP)
        self.catalog("bundle")
        publish(self.repo)
        config = self.paths.config("config_toml")
        doc = b'doc = """\n# >>> skill-hub:managed:start\n# <<< skill-hub:managed:end\n"""\n'
        for existing in (True, False):
            with self.subTest(existing=existing):
                if existing:
                    config.parent.mkdir(parents=True, exist_ok=True)
                    config.write_bytes(doc)
                else:
                    config.unlink()
                self.install("codex")
                if not existing:
                    config.write_bytes(doc + config.read_bytes())
                self.invoke("doctor")
                self.invoke("revert", "--yes")
                self.assertEqual(config.read_bytes(), doc)

    def test_r9_k06_smoke_rejects_boolean_initialize_id(self):
        bundle(self.repo)
        self.catalog("bundle")
        self.dev("codex", "--build")
        server = Path(self.binding("codex")["install_dir"]) / "dist/server.py"
        self.invoke("doctor", "--mcp-smoke")
        write(server, STDIO.replace('msg["id"]', 'True if msg["id"] == 1 else msg["id"]'))
        doc = self.invoke("doctor", "--mcp-smoke", code=8)
        error, = doc["errors"]
        self.assertEqual(error["kind"], "DOCTOR_FAILED")
        self.assertIn("MCP handshake", error["message"])
        self.assertEqual(doc["results"][0]["status"], "FAIL")
        self.invoke("revert", "--yes")

    def test_r8_k04_malformed_repeat_keeps_json_envelope(self):
        for args in (("--json", "list", "--json=1"), ("--json=1", "list", "--json")):
            with self.subTest(args=args):
                result = subprocess.run([sys.executable, "-B", "-W", "error", "-m", "skill_hub", *args],
                                        capture_output=True, timeout=15)
                self.assertEqual((result.returncode, result.stderr), (2, b""))
                doc = json.loads(result.stdout)
                error, = doc["errors"]
                self.assertEqual(doc, dict(schema_version=1, command="list", ok=False, results=[], errors=[error]))
                self.assertEqual((error["code"], error["kind"]), (2, "INVALID"))
        self.assertFalse(self.hub.exists())

    def test_r7_k01_stdio_smoke_uses_trust_specific_working_directory(self):
        server = write(self.root / "bin/server.py", '''import json, os
from pathlib import Path
cwd = Path.cwd()
record = {"cwd": str(cwd), "empty": not any(cwd.iterdir())}
(Path(os.environ["HOME"]) / "observed.json").write_text(json.dumps(record), encoding="utf-8")
''' + STDIO)
        if os.name == "nt":
            write(server.parent / "sample-mcp.cmd", f'@"{sys.executable}" -B "{server}"\n')
        else:
            write(server.parent / "sample-mcp", f'#!/bin/sh\nexec "{sys.executable}" -B "{server}"\n').chmod(0o755)
        os.environ["PATH"] = str(server.parent) + os.pathsep + os.environ["PATH"]
        bundle(self.repo, HTTP.split("transport =")[0] +
               'transport = "stdio"\ncommand = "sample-mcp"\nargs = []\nsmoke_expect_tool = "ping"\n')
        pin = publish(self.repo)
        for trust in ("third_party", "own"):
            with self.subTest(trust=trust):
                self.catalog("bundle", pin, trust=trust)
                self.install("codex")
                directory = Path(self.binding("codex")["install_dir"])
                self.invoke("doctor", "--mcp-smoke")
                observed = json.loads((self.user / "observed.json").read_text("utf-8"))
                cwd = Path(observed["cwd"])
                if trust == "third_party":
                    self.assertNotEqual(cwd, directory)
                    self.assertTrue(observed["empty"])
                    self.assertFalse(cwd.exists())
                else:
                    self.assertEqual(cwd, directory)
                    self.assertFalse(observed["empty"])
                self.invoke("revert", "--yes")

    def test_r7_k03_json_help_respects_argparse_validation(self):
        for args, code in [(("list", "--json", "-hh"), 0),
                           (("bogus", "--json", "--help"), 2),
                           (("--user-home", "", "--json", "--help"), 2)]:
            with self.subTest(args=args):
                result = subprocess.run([sys.executable, "-B", "-W", "error", "-m", "skill_hub", *args],
                                        capture_output=True, timeout=15)
                self.assertEqual((result.returncode, result.stderr), (code, b""))
                doc = json.loads(result.stdout)
                self.assertEqual(doc["ok"], code == 0)
                if code:
                    self.assertEqual(doc["errors"][0]["kind"], "INVALID")
                    self.assertEqual(doc["results"], [])
                else:
                    self.assertEqual(doc["command"], "list")
                    self.assertIn("--host", doc["results"]["help"])
        self.assertFalse(self.hub.exists())

    def test_r6_k04_git_materializes_only_the_selected_tree(self):
        skill(self.repo / "unit")
        write(self.repo / "notes.txt", "password=outside123")
        self.catalog(sha=publish(self.repo), source='subpath = "unit"')
        self.install()
        self.invoke("doctor")
        binding = self.binding()
        revision = self.paths.revisions("demo") / binding["rev_id"]
        self.assertEqual(Path(binding["install_dir"]), revision / "unit")
        self.assertEqual({p.relative_to(revision).as_posix() for p in revision.rglob("*")},
                         {"unit", "unit/SKILL.md"})
        self.invoke("revert", "--yes")

        (self.repo / "notes.txt").unlink()
        skill(self.repo)
        self.catalog(sha=publish(self.repo))
        self.install()
        self.invoke("doctor")
        self.assertFalse(any(p.name == ".git" for p in self.paths.installed.rglob("*")))
        self.invoke("revert", "--yes")

    def test_r6_k05_generated_secret_aborts_before_publication(self):
        bundle(self.repo)
        script = self.repo / "build.py"
        write(script, script.read_text("utf-8") +
              'Path("diagnostic.txt").write_text("password" + "=generated123", encoding="utf-8")\n')
        self.catalog("bundle")
        publish(self.repo)
        config = write(self.paths.config("config_toml"), 'external = "preserved"\n')
        original = config.read_bytes(), config.stat().st_mtime_ns
        doc = self.install("codex", code=5)
        self.assertNotIn("generated123", json.dumps(doc))
        self.assertEqual((config.read_bytes(), config.stat().st_mtime_ns), original)
        self.assertFalse(self.paths.skills("codex").exists() or self.paths.installed.exists())
        self.assertFalse(self.data()["units"] or self.data()["pending_cleanup"])
        self.invoke("revert", "--yes")

    def test_r6_k06_hard_exit_during_build_is_recoverable(self):
        bundle(self.repo)
        self.catalog("bundle")
        publish(self.repo)
        crash = '''import os
from skill_hub import builder, cli
def interrupted(directory, build, variables, env):
    (directory / "partial").touch()
    os._exit(73)
builder.run_build = interrupted
raise SystemExit(cli.main())
'''
        self.fault_process(crash, "install", "demo", "--to", "agy,codex", code=73)
        data = self.data()
        key, = data["pending_cleanup"]
        self.assertEqual(data["cleanup_hosts"], {key: ["agy", "codex"]})
        self.assertEqual(data["user_home"], self.user.as_posix())
        self.assertFalse(data["units"] or data["host_baselines"] or data["pending_tx"])
        self.assertTrue((self.paths.installed / key / "partial").is_file())
        before = self.paths.ledger.read_bytes()
        doc = self.invoke("doctor", code=8)
        self.assertEqual({e["host"] for e in doc["errors"]}, {"agy", "codex"})
        self.assertTrue(all("Unresolved pending_cleanup" in e["message"] for e in doc["errors"]))
        self.assertEqual(self.paths.ledger.read_bytes(), before)
        self.invoke("revert", "--yes")
        self.assertFalse(self.paths.installed.exists() or self.paths.ledger.exists())
        self.assertEqual(list(self.user.iterdir()), [])

    def test_r6_k10_json_help_at_root_and_subcommand(self):
        for args, command in [(("--json", "--help"), "help"), (("list", "--json", "--help"), "list"),
                              (("--json", "list", "-h"), "list"), (("-h", "--json", "list"), "list")]:
            with self.subTest(args=args):
                result = subprocess.run([sys.executable, "-B", "-W", "error", "-m", "skill_hub", *args],
                                        capture_output=True, timeout=15)
                self.assertEqual((result.returncode, result.stderr), (0, b""))
                doc = json.loads(result.stdout)
                help_text = doc["results"]["help"]
                self.assertEqual(doc, dict(schema_version=1, command=command, ok=True,
                                           results={"help": help_text}, errors=[]))
                self.assertIn("usage: skill-hub", help_text)
                self.assertIn("--host" if command == "list" else "bootstrap", help_text)
        self.assertFalse(self.hub.exists())

    def test_r5_k02_shipped_skills_git_bootstrap_and_dev(self):
        rules = ROOT.parent / "skills/rules-manager"
        shipped = {"skill-hub": ROOT / "skills/skill-hub", "rules-manager": rules}
        hub_repo, rules_repo = self.root / "hub-source", self.root / "rules-source"
        # Use the actual working trees, including the hub's unrelated source and tests.
        ignore = shutil.ignore_patterns(".git", "__pycache__", ".venv", self.root.name)
        shutil.copytree(ROOT, hub_repo, ignore=ignore)
        shutil.copytree(rules, rules_repo / "rules-manager", ignore=ignore)
        pins = {"skill-hub": publish(hub_repo), "rules-manager": publish(rules_repo)}
        catalog = (ROOT / "catalog.toml").read_text("utf-8")
        for name, repo in (("skill-hub", hub_repo), ("skills", rules_repo)):
            catalog = catalog.replace(f"https://github.com/DestineG/{name}.git", repo.as_uri())
        write(self.cat, catalog)
        sources = tomllib.loads(catalog)["capabilities"]
        self.assertEqual(sources["skill-hub"]["source"]["subpath"], "skills/skill-hub")
        # Bootstrap must stay offline. Opt-in capabilities may come from other repositories.
        defaults = {name: item for name, item in sources.items() if item.get("default_bootstrap")}
        self.assertEqual(set(defaults), set(shipped))
        self.assertTrue(all(item["source"]["url"].startswith("file://") for item in defaults.values()))

        for mode in ("installed", "dev"):
            with self.subTest(mode=mode):
                if mode == "installed":
                    self.invoke("bootstrap", "--all-default", "--to", "agy,codex", "--yes")
                else:
                    for name, directory in (("skill-hub", ROOT), ("rules-manager", rules)):
                        self.invoke("install", name, "--dev", str(directory), "--to", "agy,codex")
                units = self.data()["units"]
                self.assertEqual(set(units), set(shipped))
                for name, source in shipped.items():
                    self.assertEqual(units[name]["mode"], mode)
                    self.assertEqual(set(units[name]["hosts"]), {"agy", "codex"})
                    for host, binding in units[name]["hosts"].items():
                        self.assertEqual(binding["resolved_commit"], pins[name] if mode == "installed" else None)
                        mounted = self.paths.skills(host) / name
                        self.assertEqual(mounted.resolve(), Path(binding["install_dir"]))
                        for file in source.rglob("*"):
                            if file.is_file() and "__pycache__" not in file.parts:
                                self.assertEqual((mounted / file.relative_to(source)).read_bytes(),
                                                 file.read_bytes(), file)
                results = self.invoke("doctor")["results"]
                self.assertEqual(len(results), 4)
                self.assertTrue(all(row["status"] == "PASS" for row in results))
                self.invoke("revert", "--yes")
                self.assertFalse(self.paths.ledger.exists() or self.paths.installed.exists())
                for host in ("agy", "codex"):
                    self.assertFalse(self.paths.skills(host).exists())

    def test_r4_k01_inherited_claude_config_does_not_redirect_cli(self):
        self.fake_claude()
        bundle(self.repo, HTTP)
        self.catalog("bundle")
        alternate = self.root / "parent-config"
        os.environ["CLAUDE_CONFIG_DIR"] = str(alternate)
        self.dev("claude")
        path = self.user / ".claude.json"
        self.assertIn("shub-demo--echo", json.loads(path.read_bytes())["mcpServers"])
        self.invoke("doctor", "--host", "claude")
        self.invoke("revert", "--yes")
        self.assertEqual(json.loads(path.read_bytes())["mcpServers"], {})
        self.assertFalse(alternate.exists())
        self.assertFalse((self.user / ".claude/.claude.json").exists())

    def test_r4_k02_real_git_attributes_cannot_suppress_review_or_lint(self):
        write(self.repo / ".gitattributes", "* binary\nSKILL.md -diff\n")
        bundle(self.repo, HTTP)
        first = publish(self.repo)
        self.catalog("bundle", first)
        self.install()
        folder = self.repo / "skills/demo-skill"
        skill(folder, "demo-skill", "visible text")
        write(folder / "notes.txt", "additional text")
        self.catalog("bundle", publish(self.repo))
        diff = self.invoke("update", "demo")["results"][0]["diff"]
        self.assertIn("+visible text", diff)
        self.assertIn("+additional text", diff)
        self.assertNotIn("Binary files", diff)
        for path in (folder / "SKILL.md", folder / "notes.txt", self.repo / "skill-bundle.toml"):
            original = path.read_bytes()
            path.write_bytes(original + b"\n# ghp_synthetic_secret\n")
            pin = publish(self.repo)
            self.catalog("bundle", pin)
            for flags in ((), ("--apply-third-party", "--confirm-sha", pin)):
                report = self.invoke("update", "demo", *flags, code=5)
                self.assertNotIn("ghp_", json.dumps(report))
                self.assertFalse(report["results"])
                self.assertEqual(self.binding()["resolved_commit"], first)
            path.write_bytes(original)
        self.invoke("revert", "--yes")

    def test_r4_k02_same_sha_subpath_change_reports_unchanged_subtrees(self):
        for name in ("left", "right"):
            bundle(self.repo / name, HTTP)
            write(self.repo / name / "skills/demo-skill/notes.txt", "identical mounted file\n")
        pin = publish(self.repo)
        self.catalog("bundle", pin, source='subpath = "left"')
        self.install()
        self.catalog("bundle", pin, source='subpath = "right"')
        diff = self.invoke("update", "demo")["results"][0]["diff"]
        for line in ("-identical mounted file", "+identical mounted file",
                     "left/skills/demo-skill", "right/skills/demo-skill"):
            self.assertIn(line, diff)
        self.invoke("revert", "--yes")

    def test_r4_k03_doctor_does_not_resolve_decoy_in_working_directory(self):
        if os.name == "nt":
            command = "${INSTALL_DIR}/bin/decoy-mcp"
            write(self.root / "decoy-mcp.cmd", "@exit /b 0\n")
        else:
            command = "decoy-mcp"
            write(self.root / command, "#!/bin/sh\nexit 0\n").chmod(0o755)
        manifest = MANIFEST.replace('command = "${PYTHON}"', f'command = "{command}"')
        bundle(self.repo, manifest)
        self.catalog("bundle")
        self.dev("codex", "--build")
        with chdir(self.root):
            error = self.invoke("doctor", "--host", "codex", code=8)["errors"][0]
            self.assertIn("Missing MCP executable", error["message"])
        self.invoke("revert", "--yes")

    def test_r4_k04_raw_index_line_in_git_and_dev_files(self):
        skill(self.repo)
        self.catalog(sha=publish(self.repo))
        self.install()
        token = "Ab12Cd34Ef56Gh78Ij90Kl12Mn34Op56Qr78St90"
        write(self.repo / "notes", "index 0000000..1111111 " + token + "\n")
        self.catalog(sha=publish(self.repo))
        self.assertNotIn(token, json.dumps(self.invoke("update", "demo", code=5)))
        self.invoke("revert", "--yes")
        self.catalog()
        self.assertNotIn(token, json.dumps(self.dev(code=5)))

    def test_r4_k05_blank_options_rejected_in_child_process(self):
        for args in (("list", "--user-home"), ("list", "--hub-home"), ("catalog", "--catalog"),
                     ("install", "demo", "--dev"), ("install", "demo", "--to"),
                     ("uninstall", "demo", "--from"), ("list", "--host"), ("doctor", "--unit"),
                     ("bootstrap", "--select"), ("update", "demo", "--confirm-sha")):
            with self.subTest(args=args):
                self.invoke(*args, "", code=2)
        self.invoke("update", "demo", "--apply-third-party", "--confirm-sha", "", code=5)
        self.invoke("install", "demo", "--dev", "   ", code=2)
        self.assertFalse(self.hub.exists())

    def test_r4_k06_stray_ownership_preflight_without_lock(self):
        skill(self.repo)
        rogue = self.paths.skills("agy") / "rogue"
        rogue.mkdir(parents=True)
        self.dev(code=3)
        registry = self.paths.config("skills_json")
        self.assertFalse(registry.exists())
        rogue.rmdir()
        self.dev()
        skill(rogue, "rogue")
        self.invoke("doctor", code=8)
        lock = self.hub / "hub.lock"
        lock.unlink()
        files = (registry, self.paths.ledger, rogue / "SKILL.md")
        before = [(p.stat().st_mtime_ns, p.read_bytes()) for p in files]
        self.invoke("revert", "--yes", code=4)
        self.assertEqual(before, [(p.stat().st_mtime_ns, p.read_bytes()) for p in files])
        self.assertFalse(lock.exists())
        (rogue / "SKILL.md").unlink()
        rogue.rmdir()
        self.invoke("revert", "--yes")

    def fault_process(self, script, *args, code):
        result = subprocess.run([sys.executable, "-B", "-W", "error", "-c", script, *self.flags, *args],
                                capture_output=True, timeout=30)
        self.assertEqual(result.stderr, b"")
        self.assertEqual(result.returncode, code, result.stdout)
        return result.stdout

    def test_r4_k07_hard_exit_leaves_no_external_credentials_in_hub(self):
        bundle(self.repo, HTTP)
        self.catalog("bundle")
        secret = "synthetic-external-credential"
        mcp = write(self.paths.config("mcp_config"), json.dumps({
            "mcpServers": {"external": {"password": secret}}
        }, indent=4))
        codex = write(self.paths.config("config_toml"), f'api_key = "{secret}"')
        self.dev("agy,codex")
        files = (mcp, codex, self.paths.config("skills_json"))
        before = {p: p.read_bytes() for p in files}
        crash = '''import os
from skill_hub import cli, tx
apply = tx._apply
def stop(paths, data, step, plan=None):
    apply(paths, data, step, plan)
    if plan and step is plan.actions[-1]:
        os._exit(73)
tx._apply = stop
raise SystemExit(cli.main())
'''
        for host in ("agy", "codex"):
            self.fault_process(crash, "disable", "demo", "--host", host, code=73)
            self.assertTrue(list(self.paths.journals.glob("*.json")))
            self.assertTrue(self.data()["pending_tx"])
            for path in self.hub.rglob("*"):
                if path.is_file():
                    self.assertNotIn(secret.encode(), path.read_bytes())
            self.invoke("doctor", code=8)
            self.invoke("revert", "--dry-run")
            self.invoke("enable", "demo", "--host", host)
            self.assertEqual({p: p.read_bytes() for p in files}, before)
            self.assertFalse(list(self.paths.journals.glob("*.json")))
            self.assertIsNone(self.data()["pending_tx"])
            self.invoke("doctor")
        self.invoke("revert", "--yes")
        self.assertIn(secret.encode(), mcp.read_bytes())
        self.assertIn(secret.encode(), codex.read_bytes())

    def test_r4_k08_secret_lint_dev_snapshot_and_installed_revision(self):
        skill(self.repo)
        write(self.repo / ".env", "ghp_do_not_copy")
        write(self.repo / "sub/.ENV.Local", "ghp_do_not_copy")
        self.dev()
        dest = Path(self.binding()["install_dir"])
        self.assertFalse((dest / ".env").exists())
        self.assertFalse((dest / "sub/.ENV.Local").exists())
        self.invoke("doctor")
        write(dest / "docs/extra", "ghp_injected")
        self.assertNotIn("ghp_", json.dumps(self.invoke("doctor", code=8)))
        self.invoke("revert", "--yes")
        skill(self.repo, body="ghp_in_skill")
        self.assertNotIn("ghp_", json.dumps(self.dev(code=5)))

    def test_r4_k09_rfc_number_survives_install_doctor_and_revert(self):
        bundle(self.repo, HTTP)
        self.catalog("bundle")
        file = write(self.paths.config("mcp_config"), '{"mcpServers": {"ext": {"timeout": 1e400}}}')
        self.dev()
        self.assertNotIn(b"Infinity", file.read_bytes())
        decoded = json.loads(file.read_bytes(), parse_constant=self.fail, parse_float=str)
        self.assertEqual(decoded["mcpServers"]["ext"]["timeout"], "1e400")
        self.invoke("doctor")
        self.invoke("revert", "--yes")
        self.assertEqual(json.loads(file.read_bytes(), parse_constant=self.fail, parse_float=str),
                         {"mcpServers": {"ext": {"timeout": "1e400"}}})

    def test_r4_k10_crlf_comment_above_managed_marker(self):
        bundle(self.repo, HTTP)
        self.catalog("bundle")
        file = write(self.paths.config("config_toml"), "foo = 1")
        self.dev("codex")
        marker = b"# >>> skill-hub:managed:start"
        file.write_bytes(file.read_bytes().replace(marker, b"# external\r\n" + marker))
        self.invoke("doctor")
        self.invoke("revert", "--yes")
        self.assertEqual(file.read_bytes(), b"foo = 1\n# external")

    def test_r4_k11_concurrent_edit_at_fsync_retained(self):
        bundle(self.repo, HTTP)
        self.catalog("bundle")
        file = write(self.paths.config("config_toml"), "old = true")
        script = '''import os
from pathlib import Path
from skill_hub import cli
path = Path(os.environ["HOME"]) / ".codex/config.toml"
sync = os.fsync
def race(fd):
    sync(fd)
    if list(path.parent.glob(".shub-*")):
        path.write_bytes(b"external = true")
os.fsync = race
raise SystemExit(cli.main())
'''
        out = self.fault_process(script, "install", "demo", "--dev", str(self.repo), "--to", "codex", code=4)
        self.assertEqual(json.loads(out)["errors"][0]["kind"], "DIVERGED")
        self.assertEqual(file.read_bytes(), b"external = true")
        self.assertFalse(list(file.parent.glob(".shub-*")))
        self.assertFalse(list(self.paths.journals.glob("*.json")))
        self.assertIsNone(self.data()["pending_tx"])

    def test_r3_k01_venv_python_without_extension(self):
        manifest = MANIFEST.replace("[build]", '[build]\nvenv = ".venv"')
        bundle(self.repo, manifest.replace("${PYTHON}", "${VENV_BIN}/python"))
        self.catalog("bundle")
        os.environ.update(PIP_NO_INDEX="1", PIP_DISABLE_PIP_VERSION_CHECK="1",
                          PIP_CACHE_DIR=str(self.root / "pip"))
        self.dev("agy", "--build")
        command = self.binding()["spec_snapshot"]["mcp_servers"][0]["command"]
        self.assertTrue(command.endswith("/python"))
        self.invoke("doctor", "--unit", "demo", "--mcp-smoke")
        self.invoke("revert", "--yes")

    @unittest.skipUnless(os.name == "nt", "Windows PATHEXT resolution")
    def test_r3_k01_qualified_build_and_stdio_dual_shims(self):
        for name, script in (("runbuild", "build.py"), ("mymcp", "dist/server.py")):
            write(self.repo / "bin" / name, "#!/bin/sh\nexit 1\n")
            write(self.repo / "bin" / (name + ".cmd"), f'@"{sys.executable}" -B "{script}"\n')
        manifest = MANIFEST.replace('["${PYTHON}", "build.py"]', '["${INSTALL_DIR}/bin/runbuild"]')
        manifest = manifest.replace('command = "${PYTHON}"', 'command = "${INSTALL_DIR}/bin/mymcp"')
        manifest = manifest.replace('args = ["${INSTALL_DIR}/dist/server.py"]', 'args = []')
        bundle(self.repo, manifest)
        self.catalog("bundle")
        self.dev("codex", "--build")
        self.invoke("doctor", "--unit", "demo", "--mcp-smoke")
        self.invoke("revert", "--yes")

    @unittest.skipUnless(os.name == "nt", "Windows sharing violation")
    def test_r3_k05_locked_revision_on_partial_uninstall(self):
        skill(self.repo)
        self.dev("agy")
        self.dev("codex")
        directory = Path(self.binding()["install_dir"])
        key = directory.relative_to(self.paths.installed).as_posix()
        with (directory / "SKILL.md").open("rb"):
            result = self.invoke("uninstall", "demo", "--from", "agy", code=9)
            self.assertEqual(result["errors"][0]["kind"], "RECOVERY_REQUIRED")
            self.assertEqual(self.data()["pending_cleanup"], [key])
            self.assertEqual(self.data()["deferred_gc"], [])
            self.assertEqual(set(self.data()["units"]["demo"]["hosts"]), {"codex"})
        self.invoke("enable", "demo", "--host", "codex")
        self.assertFalse(directory.exists())
        self.invoke("doctor")
        self.invoke("revert", "--yes")

    def test_r3_k07_reinstall_after_manual_build(self):
        bundle(self.repo)
        self.catalog("bundle")
        self.dev("codex")
        old = self.binding("codex")
        self.invoke("doctor", code=8)
        subprocess.run([sys.executable, "-B", "-W", "error", "build.py"], cwd=self.repo, check=True)
        self.dev("codex")
        new = self.binding("codex")
        self.assertNotEqual(new["rev_id"], old["rev_id"])
        self.assertNotEqual(new["dev_digest"], old["dev_digest"])
        self.invoke("doctor", "--mcp-smoke")
        self.assertEqual(self.dev("codex")["results"][0]["action"], "unchanged")
        self.assertEqual(self.binding("codex"), new)
        self.invoke("revert", "--yes")
        self.assertTrue((self.repo / "dist/server.py").exists())

    @unittest.skipUnless(os.name == "nt", "Windows PATHEXT resolution")
    def test_r2_k03_windows_path_launchers(self):
        folder = self.root / "tools"
        for extension, script in (("cmd", "build.py"), ("bat", "dist/server.py")):
            write(folder / f"shub-{extension}.{extension}", f'@"{sys.executable}" -B "{script}"\n')
        os.environ["PATH"] = str(folder) + os.pathsep + os.environ["PATH"]
        manifest = MANIFEST.replace('steps = [["${PYTHON}", "build.py"]]', 'steps = [["shub-cmd"]]')
        manifest = manifest.replace('command = "${PYTHON}"', 'command = "shub-bat"')
        manifest = manifest.replace('args = ["${INSTALL_DIR}/dist/server.py"]', "args = []")
        bundle(self.repo, manifest)
        publish(self.repo)
        self.catalog("bundle")
        self.install("codex")
        spec = self.binding("codex")["spec_snapshot"]
        self.assertEqual(spec["mcp_servers"][0]["command"], "shub-bat")
        self.invoke("doctor", "--unit", "demo", "--mcp-smoke")
        self.invoke("revert", "--yes")

    @unittest.skipUnless(os.name == "nt", "Windows sharing violation")
    def test_r2_k05_locked_rollback_survives_revert(self):
        skill(self.repo)
        self.dev("codex")
        key = ".tx/" + "a" * 32 + "-config_toml.json"
        journal = write(self.paths.installed / key, "private backup")
        data = self.data()
        data["pending_cleanup"].append(key)
        write(self.paths.ledger, json.dumps(data))
        with journal.open("rb"):
            result = self.invoke("revert", "--yes", code=9)
            self.assertEqual(result["errors"][0]["kind"], "RECOVERY_REQUIRED")
            self.assertEqual(result["results"][0]["host"], "codex")
            self.assertEqual(self.data()["pending_cleanup"], [journal.relative_to(self.paths.installed).as_posix()])
            self.assertNotIn("private backup", json.dumps(result))
            self.assertEqual(self.invoke("doctor", code=8)["errors"][0]["step"], "unlink")
            self.invoke("revert", "--yes", code=9)
            self.assertTrue(journal.exists())
        self.invoke("revert", "--yes")
        self.assertFalse(journal.exists() or self.paths.ledger.exists() or self.paths.installed.exists())

    @unittest.skipUnless(os.name == "nt", "Windows sharing violation")
    def test_r2_k01_retry_locked_revision_until_last_uninstall(self):
        skill(self.repo)
        publish(self.repo)
        self.install("agy,codex")
        previous = Path(self.binding()["install_dir"])
        key = previous.relative_to(self.paths.installed).as_posix()
        skill(self.repo, body="new version")
        publish(self.repo)
        # The first update keeps this revision as the previous version. The next one releases it.
        self.invoke("update", "demo")
        self.assertEqual(self.data()["deferred_gc"], [])
        self.assertTrue(previous.exists())
        skill(self.repo, body="newer version")
        publish(self.repo)
        with (previous / "SKILL.md").open("rb"):
            for command in (("update", "demo"), ("install", "demo", "--to", "codex"),
                            ("disable", "demo"), ("enable", "demo"),
                            ("bootstrap", "--select", "demo", "--to", "agy", "--yes"),
                            ("update", "--all"), ("uninstall", "demo", "--from", "agy")):
                self.invoke(*command)
                self.assertEqual(self.data()["deferred_gc"], [key])
                self.assertEqual(self.data()["pending_cleanup"], [])
            result = self.invoke("uninstall", "demo", code=9)
            self.assertEqual(result["results"][0]["host"], "codex")
            self.assertEqual(self.data()["pending_cleanup"], [key])
            self.assertEqual(self.data()["deferred_gc"], [])
        self.invoke("revert", "--yes")
        self.assertFalse(self.paths.ledger.exists() or previous.exists())

    def test_def_06_writer_waits_for_lock(self):
        skill(self.repo)
        program = '''from skill_hub.cli import main
print("ready", flush=True)
raise SystemExit(main())
'''
        env = dict(os.environ, UV_OFFLINE="1", UV_NO_PROJECT="1", PYTHONWARNINGS="error",
                   UV_CACHE_DIR=str(self.root / "uv-cache"), SKILL_HUB_LOCK_TIMEOUT_SEC="120")
        command = [resolve_command("uv"), "run", "--python", "3.11", "python", "-B", "-W", "error", "-c", program,
                   *self.flags, "install", "demo", "--dev", str(self.repo), "--to", "agy"]
        with state.lock(self.paths):
            writer = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
            self.addCleanup(writer.__exit__, None, None, None)
            self.assertEqual(writer.stdout.readline().strip(), b"ready")
            with self.assertRaises(subprocess.TimeoutExpired):
                writer.wait(11 if os.name == "nt" else 0.4)
            self.assertFalse(self.paths.ledger.exists())
        output, err = writer.communicate(timeout=15)
        self.assertEqual(err, b"")
        self.assertEqual(writer.returncode, 0, output)
        self.assertTrue(json.loads(output)["ok"])
        self.invoke("doctor")
        self.invoke("revert", "--yes")

    def invoke(self, *args, code=0, last=False):
        flags = [*args, *self.flags] if last else [*self.flags, *args]
        # Keep uv's own cache out of the user home, which tests expect to stay clean.
        env = dict(os.environ, UV_OFFLINE="1", UV_NO_PROJECT="1", PYTHONWARNINGS="error",
                   UV_CACHE_DIR=str(self.root / "uv-cache"))
        result = subprocess.run([resolve_command("uv"), "run", "--python", "3.11", "python",
                                 "-B", "-W", "error", "-m", "skill_hub", *flags], stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, timeout=45, env=env)
        self.assertEqual(result.stderr, b"")
        self.assertEqual(result.returncode, code, (args, result.stdout))
        doc = json.loads(result.stdout)
        self.assertEqual(doc["ok"], code == 0)
        self.assertEqual(doc["command"], args[0])
        return doc

    @unittest.skipUnless(os.name == "nt", "Windows sharing violation")
    def test_def_11_open_file_blocks_revert(self):
        skill(self.repo)
        self.dev("codex")
        directory = Path(self.binding("codex")["install_dir"])
        with (directory / "SKILL.md").open("rb"):
            self.invoke("revert", "--yes", code=9)
            self.assertEqual(self.data()["pending_cleanup"],
                             [directory.relative_to(self.paths.installed).as_posix()])
            self.assertEqual(self.data()["user_home"], self.user.as_posix())
            self.invoke("doctor", code=8)
        self.invoke("revert", "--yes")
        self.assertFalse(self.paths.ledger.exists() or self.paths.installed.exists())

    def test_three_host_git_lifecycle(self):
        self.fake_claude()
        bundle(self.repo)
        first = publish(self.repo)
        self.catalog("bundle")
        all_hosts = "agy,claude,codex"
        self.invoke("bootstrap", "--all-default", "--yes", "--to", all_hosts)
        view = self.invoke("list", last=True)["results"][0]
        self.assertEqual(set(view["hosts"]), set(all_hosts.split(",")))
        self.assertEqual(view["hosts"]["claude"]["commit"], first[:12])
        self.invoke("doctor", "--unit", "demo")
        self.invoke("doctor", "--mcp-smoke", "--smoke-timeout", "5")
        self.invoke("disable", "demo")
        for host in view["hosts"]:
            self.assertFalse((self.paths.skills(host) / "demo-skill").exists())
        self.assertFalse(self.paths.config("skills_json").exists())
        self.assertFalse(self.paths.config("mcp_config").exists())
        self.assertFalse(self.paths.config("config_toml").exists())
        self.assertEqual(json.loads(self.paths.config("claude").read_bytes())["mcpServers"], {})
        self.invoke("enable", "demo")
        self.invoke("disable", "demo", "--host", "codex")
        skill(self.repo / "skills/demo-skill", "demo-skill", "new")
        second = publish(self.repo)
        self.invoke("update", "--all")
        self.assertEqual(self.binding("codex")["resolved_commit"], first)
        self.assertEqual(self.binding("claude")["resolved_commit"], second)
        self.assertEqual(self.binding()["resolved_commit"], second)
        self.invoke("enable", "demo", "--host", "codex")
        content = tomllib.loads(self.paths.config("config_toml").read_text("utf-8"))
        self.assertEqual(content["mcp_servers"]["shub-demo--echo"]["env_vars"], ["TEMP"])
        self.invoke("doctor", "--mcp-smoke")
        self.invoke("uninstall", "demo")
        self.assertEqual(self.invoke("list")["results"], [])
        self.install(all_hosts)
        self.invoke("revert", "--yes")
        self.assertFalse((self.hub / "mounts").exists())
        self.assertFalse(self.paths.installed.exists())
        self.assertFalse(self.paths.ledger.exists())

    def test_r5_k11_chunked_responses_share_handshake_deadline(self):
        methods = []

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_POST(self):
                msg = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                methods.append(msg["method"])
                if "id" not in msg:
                    self.send_response(202)
                    self.send_header("Connection", "close")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                init = msg["method"] == "initialize"
                result = {"protocolVersion": "2025-11-25"} if init else {"tools": [{"name": "ping"}]}
                payload = json.dumps(dict(jsonrpc="2.0", id=msg["id"], result=result)).encode()
                if self.server.media == "text/event-stream":
                    payload = b"data: " + payload + b"\n\n"
                self.send_response(200)
                self.send_header("Connection", "close")
                self.send_header("Content-Type", self.server.media)
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                try:
                    # Each request alone takes under 250ms. Together they take over 320ms.
                    chunks = [payload] if init else [payload[:4], payload[4:9], payload[9:]]
                    for part in chunks:
                        time.sleep(0.08)
                        self.wfile.write(b"%x\r\n" % len(part) + part + b"\r\n")
                    self.wfile.write(b"0\r\n\r\n")
                except OSError:  # The timed-out client closes mid-response.
                    self.close_connection = True

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        bundle(self.repo, HTTP.replace("18765", str(server.server_port)))
        self.catalog("bundle")
        self.dev("codex")
        for server.media in ("application/json", "text/event-stream"):
            methods.clear()
            self.invoke("doctor", "--mcp-smoke", "--smoke-timeout", "2")
            self.assertEqual(methods, ["initialize", "notifications/initialized", "tools/list"])
            doc = self.invoke("doctor", "--mcp-smoke", "--smoke-timeout", "0.25", code=8)
            self.assertEqual(doc["results"][0]["status"], "FAIL")
        self.invoke("revert", "--yes")

    def start_streamable_http(self):
        token = "test-only-header-value"
        events = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                msg = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                method = msg["method"]
                events.append((method, self.path, self.headers.get("Mcp-Session-Id"),
                               self.headers.get("MCP-Protocol-Version"), self.headers.get("Accept"),
                               self.headers.get("Authorization") == "Bearer " + token,
                               self.headers.get("X-Mode")))
                initialize = method == "initialize"
                notification = method == "notifications/initialized"
                self.send_response(202 if notification else 200)
                if initialize:
                    events.append(msg["params"]["protocolVersion"])
                    self.send_header("Mcp-Session-Id", "sandbox-session")
                if notification:
                    self.end_headers()
                    return
                if initialize:
                    result = {"protocolVersion": "2025-03-26"}
                else:
                    self.server.requests.append((method, msg["id"], msg["params"]))
                    result = self.server.pages.get(msg["params"].get("cursor"), {"tools": []})
                payload = json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result})
                sse = self.server.use_sse == initialize
                self.send_header("Content-Type", "text/event-stream" if sse else "application/json")
                self.end_headers()
                if sse:
                    payload = self.server.primer + ": heartbeat\n\nevent: message\ndata: " + payload + "\n\n"
                    payload = payload.replace("\n", self.server.delimiter)
                self.wfile.write(payload.encode())

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.use_sse = False
        server.primer = ""
        server.delimiter = "\n"
        server.requests = []
        server.pages = {None: {"tools": [{"name": "ping"}]}}
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        os.environ["SHUB_HTTP_BEARER"] = token
        manifest = HTTP.replace("18765", str(server.server_port)) + 'bearer_token_env_var = "SHUB_HTTP_BEARER"\n'
        bundle(self.repo, manifest)
        publish(self.repo)
        self.catalog("bundle")
        self.install("codex")
        return server, events, token, manifest

    def test_f10_04_sse_empty_priming_events(self):
        server, *_ = self.start_streamable_http()
        server.primer = "id: 1\ndata:\n\nid: 2\ndata: \t \ndata:\n\n"
        self.invoke("doctor", "--mcp-smoke")
        self.invoke("revert", "--yes")

    def test_f10_05_sse_line_endings(self):
        server, *_ = self.start_streamable_http()
        for server.delimiter in ("\n", "\r\n", "\r"):
            with self.subTest(delimiter=server.delimiter):
                self.invoke("doctor", "--mcp-smoke")
        self.invoke("revert", "--yes")

    def test_f10_06_expected_tool_on_second_page(self):
        server, events, *_ = self.start_streamable_http()
        server.pages = {None: {"tools": [{"name": "status"}], "nextCursor": "second"},
                        "second": {"tools": [{"name": "ping"}], "nextCursor": "unused"}}
        self.invoke("doctor", "--mcp-smoke")
        self.assertEqual(server.requests, [("tools/list", 2, {}), ("tools/list", 3, {"cursor": "second"})])
        self.assertEqual(events[-1][2:4], ("sandbox-session", "2025-03-26"))
        self.invoke("revert", "--yes")

    def test_live_streamable_http(self):
        server, events, token, manifest = self.start_streamable_http()
        self.invoke("doctor")
        self.assertEqual(events, [])
        for mode in (True, False):
            server.use_sse = mode
            events.clear()
            doc = self.invoke("doctor", "--mcp-smoke", "--host", "codex")
            self.assertNotIn(token, json.dumps(doc))
            tail = ("application/json, text/event-stream", True, "test")
            self.assertEqual(events, [
                ("initialize", "/mcp", None, None, *tail), "2025-11-25",
                ("notifications/initialized", "/mcp", "sandbox-session", "2025-03-26", *tail),
                ("tools/list", "/mcp", "sandbox-session", "2025-03-26", *tail)])
        bundle(self.repo, manifest.replace('"ping"', '"absent"'))
        publish(self.repo)
        self.invoke("update", "demo")
        failure = self.invoke("doctor", "--mcp-smoke", code=8)
        self.assertNotIn(token, json.dumps(failure))
        self.invoke("revert", "--yes")

    def test_stdio_timeout_terminates_tree(self):
        marker = self.root / "child-alive"
        os.environ["SHUB_TEST_MARKER"] = str(marker)
        bundle(self.repo, MANIFEST)
        script = '''import os, subprocess, sys, time
subprocess.Popen([sys.executable, "-B", "-c",
    "import os,time,pathlib; time.sleep(1.5); pathlib.Path(os.environ['SHUB_TEST_MARKER']).touch()"])
print("diagnostic-only", file=sys.stderr)
time.sleep(60)
'''
        write(self.repo / "build.py", 'from pathlib import Path\nPath("dist").mkdir()\n'
              f'Path("dist/server.py").write_text({script!r}, encoding="utf-8", newline="\\n")\n')
        self.catalog("bundle")
        self.dev("agy", "--build")
        doc = self.invoke("doctor", "--mcp-smoke", "--smoke-timeout", "0.6", code=8)
        self.assertNotIn("diagnostic-only", json.dumps(doc))
        self.invoke("revert", "--yes")
        threading.Event().wait(1.6)
        self.assertFalse(marker.exists())
