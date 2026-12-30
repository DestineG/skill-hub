import json
import os
import sys
import tempfile
import tomllib
import unittest
from contextlib import chdir
from pathlib import Path
from unittest.mock import patch

from support import HTTP, MANIFEST, ROOT, Sandbox, bundle, publish, skill, write
from skill_hub import builder, fs_ops
from skill_hub.models import HubError
from skill_hub.paths import resolve_command


class Revisions(Sandbox):
    @unittest.skipUnless(os.name == "nt", "Windows PATHEXT resolution")
    def test_r3_k01_qualified_commands_obey_pathext_order_and_default(self):
        command = write(self.root / "bin/launcher", "POSIX shim")
        cmd = write(command.with_suffix(".cmd"), "cmd")
        bat = write(command.with_suffix(".bat"), "bat")
        with patch.dict(os.environ, PATHEXT=".CMD;.BAT"):
            self.assertEqual(Path(resolve_command(str(command))), cmd)
            self.assertEqual(Path(resolve_command(str(bat))), bat)
            del os.environ["PATHEXT"]
            self.assertEqual(Path(resolve_command(str(command))), bat)

    def test_r4_k03_qualified_missing_program_cannot_resolve_from_cwd(self):
        folder = self.root / "bin"
        folder.mkdir()
        with chdir(self.root), patch.dict(os.environ, PATHEXT=".CMD;.EXE"), patch.object(os, "name", "nt"):
            write(self.root / "missing.cmd", "decoy")
            self.assertIsNone(resolve_command(str(folder / "missing")))
            self.assertIsNone(resolve_command(str(folder / "missing.cmd")))
            local = write(folder / "missing", "local")
            self.assertEqual(resolve_command(str(local)), str(local))

    def test_r4_k03_posix_bare_command_searches_only_path(self):
        decoy = write(self.root / "local-tool", "#!/bin/sh\nexit 1\n")
        decoy.chmod(0o755)
        folder = self.root / "bin"
        folder.mkdir()
        with chdir(self.root), patch.object(os, "name", "posix"), patch.object(sys, "platform", "linux"):
            self.assertIsNone(resolve_command("local-tool", path=str(folder)))
            self.assertEqual(resolve_command("./local-tool", path=str(folder)), "./local-tool")
            real = write(folder / "local-tool", "#!/bin/sh\nexit 0\n")
            real.chmod(0o755)
            self.assertEqual(resolve_command("local-tool", path=str(folder)), str(real))

    @unittest.skipUnless(os.name == "nt", "Windows PATHEXT resolution")
    def test_r3_k01_bare_command_ignores_posix_shim_in_cwd(self):
        write(self.root / "mymcp", "POSIX shim")
        cmd = write(self.root / "mymcp.cmd", "cmd")
        with chdir(self.root):
            self.assertEqual(Path(resolve_command("mymcp", path=str(self.root))).resolve(), cmd)

    def test_r3_k06_overlap_rejected_before_lock_or_source_mutation(self):
        for host, name in (("agy", ".gemini"), ("claude", ".claude"),
                           ("codex", ".codex"), ("codex", ".agents"), ("agy", None)):
            root = self.user / name if name else self.hub
            for source in (root, root / "project", root.parent):
                with self.subTest(host=host, source=source):
                    marker = skill(source)
                    before = set(self.root.rglob("*"))
                    with patch("skill_hub.state.lock") as lock:
                        self.install(host, "--dev", str(source), code=5)
                        self.install(host, "--dev", str(source), "--dry-run", code=5)
                        lock.assert_not_called()
                    self.assertEqual(set(self.root.rglob("*")), before)
                    self.assertIn("marker-one", marker.read_text("utf-8"))
        self.assertFalse(self.paths.ledger.exists())

    def test_r3_k06_detected_root_and_resolved_alias(self):
        directory = self.user / ".codex/project"
        skill(directory)
        fs_ops.make_link(self.repo, directory)
        try:
            self.invoke("install", "demo", "--dev", str(self.repo), code=5)
            self.dev("agy,codex", code=5)
            self.assertFalse(self.hub.exists())
            self.assertFalse(self.paths.skills("codex").exists())
        finally:
            fs_ops.drop_link(self.repo, directory)

    def test_r3_k07_refresh_only_changed_host_and_selected_subtree(self):
        sub = self.repo / "packages/demo"
        marker = skill(sub)
        write(sub / "code/tool.py", "pass")
        self.catalog(source='subpath = "packages/demo"')
        self.dev("agy,codex")
        before = self.binding()
        before_codex = self.binding("codex")
        self.assertRegex(before["dev_digest"], r"^[0-9a-f]{64}$")
        marker.touch()
        write(sub / ".git/config", "ignored")
        write(sub / "code/__pycache__/cache.pyc", "ignored")
        write(self.repo / "packages/other/readme", "ignored")
        self.assertEqual(self.dev("agy")["results"][0]["action"], "unchanged")
        self.assertEqual(self.binding(), before)
        skill(sub, body="marker-two")
        self.dev("agy")
        self.assertNotEqual(self.binding()["rev_id"], before["rev_id"])
        self.assertNotEqual(self.binding()["dev_digest"], before["dev_digest"])
        self.assertFalse((Path(self.binding()["install_dir"]) / "code/__pycache__").exists())
        self.assertEqual(self.binding("codex"), before_codex)
        self.assertIn("marker-two", (self.paths.skills("agy") / "demo/SKILL.md").read_text("utf-8"))
        self.assertIn("marker-one", (self.paths.skills("codex") / "demo/SKILL.md").read_text("utf-8"))
        self.invoke("revert", "--yes")

    def test_r3_k07_no_build_ingests_manually_created_artifacts(self):
        bundle(self.repo)
        self.catalog("bundle")
        self.dev()
        before = self.binding()
        self.invoke("doctor", code=8)
        write(self.repo / "dist/server.py", "print('manual build')\n")
        with patch.object(builder, "run_build", side_effect=AssertionError):
            self.dev()
            after = self.binding()
            self.assertNotEqual(after["rev_id"], before["rev_id"])
            self.assertNotEqual(after["dev_digest"], before["dev_digest"])
            self.assertFalse(Path(before["install_dir"]).exists())
            self.invoke("doctor")
            ledger = self.paths.ledger.read_bytes()
            self.assertEqual(self.dev()["results"][0]["action"], "unchanged")
            self.assertEqual(self.paths.ledger.read_bytes(), ledger)
        self.invoke("revert", "--yes")

    def test_r2_k06_host_sources_survive_sequential_subpath_switches(self):
        for sub in ("a", "b"):
            skill(self.repo / sub, body="marker-" + sub)
        publish(self.repo)
        self.catalog(source='subpath = "a"')
        self.install("agy,codex")
        first = self.binding("codex")
        self.catalog(source='subpath = "b"')
        self.install("agy")
        self.assertEqual(self.binding("codex"), first)
        self.assertEqual(self.data()["units"]["demo"]["source"]["subpath"], "b")
        self.assertEqual(self.binding()["source"]["subpath"], "b")
        self.assertEqual(first["source"]["subpath"], "a")
        self.install("codex")
        for host in ("agy", "codex"):
            self.assertEqual(self.binding(host)["source"]["subpath"], "b")
            marker = self.paths.skills(host) / "demo" / "SKILL.md"
            self.assertIn("marker-b", marker.read_text("utf-8"))
        unchanged = self.paths.ledger.read_bytes()
        self.install("codex,agy")
        self.assertEqual(self.paths.ledger.read_bytes(), unchanged)
        self.invoke("revert", "--yes")

    def test_r2_k06_legacy_binding_recovers_subpath(self):
        skill(self.repo / "one")
        skill(self.repo / "two", body="second")
        publish(self.repo)
        self.catalog(source='subpath = "one"')
        self.install("agy,codex")
        self.catalog(source='subpath = "two"')
        self.install("agy")
        data = self.data()
        for binding in data["units"]["demo"]["hosts"].values():
            del binding["source"]
        write(self.paths.ledger, json.dumps(data))
        self.install("codex")
        for host in ("agy", "codex"):
            self.assertEqual(self.binding(host)["source"]["subpath"], "two")
            self.assertEqual(Path(self.binding(host)["install_dir"]).name, "two")
        self.invoke("revert", "--yes")

    def test_r2_k07_dev_root_replaced_by_link(self):
        skill(self.repo)
        self.dev()
        before = self.paths.ledger.read_bytes()
        elsewhere = self.root / "moved"
        self.repo.rename(elsewhere)
        fs_ops.make_link(self.repo, elsewhere)
        try:
            error = self.invoke("update", "demo", code=5)["errors"][0]
            self.assertIn("redirected", error["message"])
            self.assertEqual(before, self.paths.ledger.read_bytes())
            self.invoke("doctor")
        finally:
            fs_ops.drop_link(self.repo, elsewhere)
        self.invoke("revert", "--yes")
        self.assertTrue((elsewhere / "SKILL.md").exists())

    def test_r2_k09_first_enable_checks_installed_artifacts(self):
        bundle(self.repo)
        publish(self.repo)
        self.catalog("bundle")
        self.install()
        self.invoke("disable", "demo")
        artifact = Path(self.binding()["install_dir"]) / "dist/server.py"
        artifact.unlink()
        before = self.paths.ledger.read_bytes()
        for command in (("enable", "demo"), ("enable", "demo"), ("install", "demo", "--to", "agy")):
            self.invoke(*command, code=6)
            self.assertEqual(self.paths.ledger.read_bytes(), before)
            self.assertIsNone(fs_ops.info(self.paths.skills("agy") / "demo-skill"))
            self.assertFalse(self.paths.config("mcp_config").exists())
        self.invoke("revert", "--yes")

    def test_def_04_unbuilt_dev_is_idempotent(self):
        bundle(self.repo)
        self.catalog("bundle")
        self.dev("codex")
        before = self.paths.ledger.read_bytes()
        self.dev("codex")
        self.assertEqual(before, self.paths.ledger.read_bytes())
        self.invoke("disable", "demo")
        self.invoke("enable", "demo")
        self.invoke("enable", "demo")
        self.invoke("doctor", code=8)
        path = self.paths.config("config_toml")
        write(path, path.read_text("utf-8").replace("enabled = true", "enabled = false"))
        self.dev("codex", code=4)
        self.invoke("enable", "demo", code=4)

    def test_def_14_dev_build_content_fingerprint(self):
        bundle(self.repo)
        self.catalog("bundle")
        self.dev("agy", "--build")
        before = self.binding()
        self.assertRegex(before["spec_snapshot"]["dev_source_sha256"], r"^[0-9a-f]{64}$")
        (self.repo / "build.py").touch()
        write(self.repo / ".git/config", "ignored")
        with patch.object(builder, "run_build", side_effect=AssertionError):
            self.dev("agy", "--build")
        self.assertEqual(self.binding(), before)
        script = self.repo / "build.py"
        write(script, script.read_text("utf-8") + "# new input\n")
        self.dev("agy", "--build")
        self.assertNotEqual(self.binding()["rev_id"], before["rev_id"])
        self.assertFalse(Path(before["install_dir"]).exists())
        self.invoke("doctor")

    def test_def_15_enable_requires_valid_skill(self):
        bundle(self.repo, HTTP)
        self.catalog("bundle")
        self.dev()
        self.invoke("disable", "demo")
        path = Path(self.binding()["skills"][0]["target_path"]) / "SKILL.md"
        path.unlink()
        for contents in (None, b"\xff", b"---\nname: other\ndescription: text\n---\n"):
            if contents is not None:
                path.write_bytes(contents)
            self.invoke("enable", "demo", code=2)
            self.assertEqual(self.binding()["status"], "disabled")
            self.assertFalse(self.paths.config("mcp_config").exists())
            self.assertIsNone(fs_ops.info(self.paths.skills("agy") / "demo-skill"))

    def test_def_16_subpath_and_link_boundaries(self):
        sub = self.repo / "sub"
        skill(sub)
        self.catalog(source='subpath = "sub"')
        external = self.root / "outside"
        skill(external)
        fs_ops.make_link(self.repo / "unrelated", external)
        self.dev("agy", "--build")
        directory = Path(self.binding()["install_dir"])
        self.assertFalse((directory.parent / "unrelated").exists())
        fs_ops.drop_link(self.repo / "unrelated", external)
        link = write(sub / "child/ref", "local")
        target = sub / "SKILL.md"
        # Simulate file reparse points even without Windows symlink privileges.
        real_resolve = Path.resolve

        def resolve(path, *args, **kwargs):
            if path == link:
                if isinstance(destination, Exception):
                    raise destination
                return destination
            return real_resolve(path, *args, **kwargs)

        with patch.object(Path, "resolve", resolve), \
                patch.object(fs_ops, "indirect", side_effect=lambda st: st.st_ino == link.stat().st_ino):
            destination = target
            builder.tree_check(sub)
            for destination in (RuntimeError(), OSError(), external / "SKILL.md"):
                with self.assertRaises(HubError) as error:
                    builder.tree_check(sub)
                self.assertEqual(error.exception.code, 5)

    def test_def_20_internal_venv_path_is_literal(self):
        directory = self.root / "literal-${NOT_A_VARIABLE}"
        directory.mkdir()
        build = dict(venv=".venv", steps=[["${PYTHON}", "build.py"]], artifacts=[])
        with patch.object(builder.subprocess, "run") as run:
            builder.run_build(directory, build, {"PYTHON": sys.executable}, {})
        first, second = [call.args[0] for call in run.call_args_list]
        self.assertEqual(first, [sys.executable, "-B", "-m", "venv", str(directory / ".venv")])
        self.assertEqual(second, [sys.executable, "build.py"])

    def test_def_24_missing_dev_directory(self):
        for options in (("--dry-run",), ()):
            self.dev("agy", *options, code=6)
            self.assertFalse(self.hub.exists())

    def test_def_25_no_repo_workspace(self):
        self.assertFalse((ROOT / "tests/unit/.work").exists())
        self.assertEqual(self.root.parent, Path(tempfile.gettempdir()).resolve())
        if self.root.is_relative_to(ROOT):
            # A write-restricted runner may explicitly select the suite as TMPDIR.
            self.assertEqual(self.root.parent, ROOT / "tests/unit")
            self.assertEqual(self.root.parent, Path(os.environ["TMPDIR"]).resolve())

    def test_def_30_requires_cli_refresh(self):
        skill(self.repo)
        self.dev()
        for command, binary in (("install", "missing-first-shub-cli"), ("update", "missing-next-shub-cli")):
            self.catalog(extra=f'requires_cli = ["{binary}"]')
            if command == "install":
                self.dev()
            else:
                self.invoke("update", "demo")
            self.assertEqual(self.binding()["spec_snapshot"]["requires_cli"], [binary])
            self.assertIn(binary, self.invoke("doctor", code=8)["errors"][0]["message"])

    def test_def_27_short_sandbox_in_place_virtualenv(self):
        self.assertTrue(self.root.name.startswith("sh-"))
        manifest = MANIFEST.replace("[build]", '[build]\nvenv = ".venv"').replace(
            "${PYTHON}", "${VENV_PYTHON}")
        bundle(self.repo, manifest)
        script = self.repo / "build.py"
        write(script, script.read_text("utf-8") +
              'import sys\nPath("built-at").write_text(sys.prefix, encoding="utf-8")\n')
        self.catalog("bundle")
        publish(self.repo)
        with patch.dict(os.environ, PIP_NO_INDEX="1", PIP_DISABLE_PIP_VERSION_CHECK="1",
                        PIP_CACHE_DIR=str(self.root / "pip")):
            self.install("codex")
        binding = self.binding("codex")
        directory = Path(binding["install_dir"])
        self.assertEqual(directory, self.paths.revisions("demo") / binding["rev_id"])
        self.assertEqual(Path((directory / "built-at").read_text("utf-8")), directory / ".venv")
        command = Path(binding["spec_snapshot"]["mcp_servers"][0]["command"])
        self.assertTrue(command.is_relative_to(directory) and command.is_file())
        self.invoke("doctor", "--mcp-smoke")
        self.invoke("revert", "--yes")
        self.assertFalse(directory.exists())

    def test_two_units_share_registry_and_block(self):
        for name in ("demo", "other"):
            sub = self.repo / name
            bundle(sub, HTTP.replace("demo", name))
            skill(sub / "skills" / (name + "-skill"), name + "-skill")
        publish(self.repo)
        self.catalog("bundle", source='subpath = "demo"')
        base = self.cat.read_text("utf-8")
        other = base[base.index("[capabilities.demo]"):].replace("demo", "other")
        write(self.cat, base + other)
        self.invoke("bootstrap", "--select", "demo,other", "--to", "agy,codex", "--yes")
        registry = self.paths.config("skills_json")
        codex = self.paths.config("config_toml")
        agy = self.paths.config("mcp_config")
        self.assertEqual(registry.read_text("utf-8").count(self.paths.skills("agy").as_posix()), 1)
        self.assertEqual(set(tomllib.loads(codex.read_text("utf-8"))["mcp_servers"]),
                         {"shub-demo--echo", "shub-other--echo"})
        self.invoke("disable", "demo")
        self.assertEqual(set(json.loads(agy.read_bytes())["mcpServers"]), {"shub-other--echo"})
        self.invoke("doctor")
        self.invoke("enable", "demo")
        self.invoke("uninstall", "other")
        self.assertTrue(registry.exists())
        self.invoke("revert", "--yes")
        self.assertFalse(registry.exists() or agy.exists() or codex.exists())

    def test_failed_fetch_and_failed_build(self):
        self.install(code=6)
        bundle(self.repo)
        self.catalog("bundle")
        publish(self.repo)
        self.install()
        previous = self.binding()
        self.assertEqual(previous["spec_snapshot"]["mcp_servers"][0]["command"], sys.executable)
        write(self.repo / "build.py", "raise SystemExit(11)\n")
        publish(self.repo)
        self.invoke("update", "demo", code=6)
        self.assertEqual(previous, self.binding())
        self.assertEqual(len(list(self.paths.revisions("demo").iterdir())), 1)
        self.invoke("revert", "--yes")

    def test_doctor_binary_env_and_secret_lint(self):
        manifest = HTTP.replace("[[skills]]", '[requires]\nenv_vars = ["DEMO_TEST_REQUIRED"]\n[[skills]]')
        bundle(self.repo, manifest)
        self.catalog("bundle", extra='requires_cli = ["unlikely-missing-shub-tool"]')
        self.dev()
        self.invoke("doctor", code=8)
        with patch("skill_hub.doctor.resolve_command", return_value="binary"):
            self.invoke("doctor", code=8)
            with patch.dict(os.environ, DEMO_TEST_REQUIRED="no-output-expected"):
                doc = self.invoke("doctor")
                self.assertNotIn("no-output-expected", json.dumps(doc))
                manifest_path = Path(self.binding()["install_dir"]) / "skill-bundle.toml"
                write(manifest_path, manifest.replace("X-Mode", "Private"))
                self.invoke("doctor", code=8)
        self.invoke("revert", "--yes")

    def test_broken_link_status(self):
        skill(self.repo)
        self.dev()
        link = self.paths.skills("agy") / "demo"
        target = Path(self.binding()["install_dir"])
        fs_ops.drop_link(link, target)
        status = self.invoke("list")["results"][0]["hosts"]["agy"]["status"]
        self.assertEqual(status, "broken")
        self.invoke("doctor", code=8)
        fs_ops.make_link(link, target)
        self.invoke("revert", "--yes")

    def test_external_registry_entry_survives(self):
        skill(self.repo)
        registry = write(self.paths.config("skills_json"), "")
        self.dev()
        data = json.loads(registry.read_bytes())
        data["entries"].append({"path": str(self.root / "outside")})
        write(registry, json.dumps(data))
        self.invoke("revert", "--yes")
        self.assertEqual(json.loads(registry.read_bytes()), {"entries": [{"path": str(self.root / "outside")}]})

    def test_direct_dev_inside_monorepo_layout(self):
        self.catalog(source='subpath = "folder/demo"')
        skill(self.repo)
        self.dev()
        self.invoke("revert", "--yes")
        self.assertTrue((self.repo / "SKILL.md").exists())

    def test_prune_only_hub_created_directories(self):
        skill(self.repo)
        (self.user / ".codex").mkdir()
        self.dev("agy,claude,codex")
        self.invoke("revert", "--yes")
        self.assertEqual(list(self.user.iterdir()), [self.user / ".codex"])
        self.assertEqual(list((self.user / ".codex").iterdir()), [])
