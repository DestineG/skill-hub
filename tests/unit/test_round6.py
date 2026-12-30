"""Round 6 regressions for revision boundaries, host discovery and CLI policy."""

import json
import os
from contextlib import chdir
from pathlib import Path
from unittest.mock import patch

from support import HTTP, MANIFEST, Sandbox, bundle, publish, skill, write
from skill_hub import builder, fs_ops, security, state
from skill_hub.paths import resolve_command


class RevisionChecks(Sandbox):
    def test_r6_k01_third_party_nested_venv_is_linted(self):
        bundle(self.repo, HTTP)
        folder = self.repo / "skills/demo-skill/.venv"
        write(folder / "pyvenv.cfg", "home = sample")
        write(folder / "leaked.txt", "password=example123")
        self.catalog("bundle", publish(self.repo))
        doc = self.install(code=5)
        self.assertNotIn("example123", json.dumps(doc))
        self.assertFalse(self.paths.installed.exists())

    def test_r6_k01_nested_venv_link_fails_install_and_doctor(self):
        bundle(self.repo, HTTP)
        self.catalog("bundle")
        relative = Path("skills/demo-skill/.venv/escape")
        outside = self.root / "outside"
        marker = write(outside / "marker", "untouched")
        fs_ops.make_link(self.repo / relative, outside)
        try:
            self.dev(code=5)
        finally:
            fs_ops.drop_link(self.repo / relative, outside)
        self.dev()
        fs_ops.make_link(Path(self.binding()["install_dir"]) / relative, outside)
        self.assertEqual(self.invoke("doctor", code=8)["results"][0]["status"], "FAIL")
        self.invoke("revert", "--yes")
        self.assertEqual(marker.read_bytes(), b"untouched")

    def test_r6_k01_only_a_built_venv_with_its_marker_is_exempt(self):
        manifest = MANIFEST.replace("[build]", '[build]\nvenv = "tools/env"')
        bundle(self.repo, manifest)
        self.catalog("bundle")
        virtual = self.repo / "tools/env"
        write(virtual / "pyvenv.cfg", "home = example")
        leak = write(virtual / "dependency", "password=example123")
        self.dev(code=5)
        leak.unlink()
        write(self.repo / "dist/server.py", "pass\n")
        self.dev()
        unbuilt = Path(self.binding()["install_dir"])
        write(unbuilt / "tools/env/dependency", "password=example123")
        self.invoke("doctor", code=8)
        self.invoke("revert", "--yes")
        (virtual / "pyvenv.cfg").unlink()
        virtual.rmdir()

        def generate(directory, build, variables, env):
            write(directory / "tools/env/pyvenv.cfg", "home = example")
            write(directory / "tools/env/dependency", "password=example123")

        with patch.object(builder, "run_build", generate):
            self.dev("agy", "--build")
        directory = Path(self.binding()["install_dir"])
        self.invoke("doctor")
        leak = write(directory / "skills/demo-skill/.venv/notes", "password=example123")
        self.invoke("doctor", code=8)
        leak.unlink()
        (directory / "tools/env/pyvenv.cfg").unlink()
        self.invoke("doctor", code=8)
        self.invoke("revert", "--yes")

    def test_r6_k01_declaring_a_venv_inside_a_skill_cannot_hide_output(self):
        manifest = MANIFEST.replace("[build]", '[build]\nvenv = "skills/demo-skill/.venv"')
        bundle(self.repo, manifest)
        self.catalog("bundle")

        def generate(directory, build, variables, env):
            write(directory / "dist/server.py", "pass\n")
            write(directory / build["venv"] / "pyvenv.cfg", "home = example")
            write(directory / build["venv"] / "leaked.txt", "password=generated123")

        with patch.object(builder, "run_build", generate):
            self.dev("agy", "--build", code=5)
        self.assertFalse(self.paths.installed.exists())

    def test_r6_k02_redirected_hub_leaf_never_receives_writes(self):
        skill(self.repo)
        target = self.root / "redirected"
        target.mkdir()
        link = self.user / ".skill-hub"
        fs_ops.make_link(link, target)
        self.flags = self.flags[:-2]  # Omit the sandbox's usual --hub-home.
        try:
            for source in ("default", "env", "flag"):
                with self.subTest(source=source):
                    os.environ.pop("SKILL_HUB_HOME", None)
                    if source == "env":
                        os.environ["SKILL_HUB_HOME"] = str(link)
                    flags = ("--hub-home", str(link)) if source == "flag" else ()
                    doc = self.dev("codex", *flags, code=3)
                    self.assertEqual(doc["errors"][0]["kind"], "CONFLICT")
                    self.assertEqual(list(target.iterdir()), [])
                    self.assertFalse(self.paths.skills("codex").exists())
        finally:
            fs_ops.drop_link(link, target)

    def test_r6_k03_short_bearer_values_rejected_in_static_fields_and_urls(self):
        self.catalog("bundle")
        cases = (MANIFEST.replace('MODE = "safe"', 'MODE = "Bearer Demo1234"'),
                 HTTP.replace('X-Mode = "test"', 'X-Test = "Bearer Demo1234"'),
                 HTTP.replace("/mcp", "/mcp?h=Bearer%20abc12345"),
                 HTTP.replace("/mcp", "/mcp?h=bEaReR+abc12345"))
        for manifest in cases:
            with self.subTest(manifest=manifest):
                bundle(self.repo, manifest)
                doc = self.dev(code=5)
                self.assertEqual(doc["errors"][0]["message"], "Possible secret literal")
                self.assertNotIn("Demo1234", json.dumps(doc))
                self.assertNotIn("abc12345", json.dumps(doc))
        security.lint_text("The service accepts bearer tokens.")
        security.lint_diff("+Learn about bearer tokens.")

    def test_r6_k05_generated_output_above_the_subpath_is_linted(self):
        subpath = self.repo / "unit"
        bundle(subpath)
        script = subpath / "build.py"
        write(script, script.read_text("utf-8") +
              'Path("../diagnostic.txt").write_text("password" + "=generated123", encoding="utf-8")\n')
        self.catalog("bundle", source='subpath = "unit"')
        self.dev("agy", "--build", code=5)
        self.assertFalse(self.paths.installed.exists() or self.paths.config("skills_json").exists())
        self.assertFalse(self.paths.config("mcp_config").exists())

    def test_r6_k06_save_before_creation_and_publish_atomically(self):
        skill(self.repo)
        save = state.save
        seen = []

        def observe(paths, data):
            save(paths, data)
            saved = self.data()
            if saved["units"]:
                self.assertFalse(saved["pending_cleanup"])
                self.assertNotIn("cleanup_hosts", saved)
                seen.append("bound")
            else:
                key, = saved["pending_cleanup"]
                self.assertEqual(saved["cleanup_hosts"], {key: ["agy", "codex"]})
                self.assertEqual(saved["user_home"], self.user.as_posix())
                if not seen:
                    self.assertFalse((paths.installed / key).exists())
                seen.append("staged")

        with patch.object(state, "save", observe):
            self.dev("agy,codex")
        self.assertEqual((seen[0], seen[-1]), ("staged", "bound"))
        self.invoke("doctor")
        self.invoke("revert", "--yes")

    def test_r6_k06_failed_build_cleanup_is_mandatory_even_on_update(self):
        bundle(self.repo)
        self.catalog("bundle")
        publish(self.repo)
        self.install()
        old = self.binding()
        write(self.repo / "build.py", "raise SystemExit(3)\n")
        publish(self.repo)
        with patch.object(fs_ops, "remove_tree", side_effect=PermissionError):
            self.invoke("update", "demo", code=9)
        saved = self.data()
        key, = saved["pending_cleanup"]
        self.assertEqual(saved["cleanup_hosts"], {key: ["agy"]})
        self.assertEqual(saved["deferred_gc"], [])
        self.assertEqual(self.binding(), old)
        self.assertTrue((self.paths.installed / key).is_dir())
        self.invoke("doctor", code=8)
        self.invoke("revert", "--yes")
        self.assertFalse(self.paths.installed.exists() or self.paths.ledger.exists())

    def test_r6_k06_failed_stage_removed_before_next_bootstrap_unit(self):
        bundle(self.repo / "demo")
        write(self.repo / "demo/build.py", "raise SystemExit(3)\n")
        skill(self.repo / "other", "other")
        publish(self.repo)
        self.catalog("bundle", source='subpath = "demo"')
        text = self.cat.read_text("utf-8")
        other = text[text.index("[capabilities.demo]"):].replace("demo", "other")
        write(self.cat, text + other.replace('type = "bundle"', 'type = "skill"'))
        stage = state.stage

        def observe(paths, data, unit, sha, hosts):
            if unit == "other":
                self.assertFalse(self.data()["pending_cleanup"])
                self.assertFalse(self.paths.revisions("demo").exists())
            return stage(paths, data, unit, sha, hosts)

        with patch.object(state, "stage", observe):
            self.invoke("bootstrap", "--select", "demo,other", "--to", "codex", "--yes", code=12)
        self.assertEqual(set(self.data()["units"]), {"other"})
        self.invoke("doctor")
        self.invoke("revert", "--yes")

    def test_r6_k06_rollback_keeps_failed_cleanup_for_all_targets(self):
        skill(self.repo)
        with patch.object(fs_ops, "make_link", side_effect=OSError), \
                patch.object(fs_ops, "remove_tree", side_effect=PermissionError):
            self.dev("agy,codex", code=9)
        data = self.data()
        key, = data["pending_cleanup"]
        self.assertEqual(data["cleanup_hosts"], {key: ["agy", "codex"]})
        self.assertFalse(data["pending_tx"] or data["units"])
        self.invoke("revert", "--yes")
        self.assertFalse(self.paths.installed.exists() or self.paths.ledger.exists())


class HostAndCommandChecks(Sandbox):
    def test_r6_k07_doctor_anchors_relative_command_at_install_dir(self):
        command = "bin/rel-mcp"
        filename = command + (".cmd" if os.name == "nt" else "")
        manifest = HTTP.split('transport =')[0] + (
            f'transport = "stdio"\ncommand = "{command}"\nargs = []\n')
        bundle(self.repo, manifest)
        self.catalog("bundle")
        self.dev("codex")
        decoy = write(self.root / filename, "decoy")
        decoy.chmod(0o755)
        with chdir(self.root):
            doc = self.invoke("doctor", code=8)
            self.assertIn("Missing MCP executable", doc["errors"][0]["message"])
        decoy.unlink()
        directory = Path(self.binding("codex")["install_dir"])
        write(directory / filename, "installed").chmod(0o755)
        with chdir(self.user):
            self.invoke("doctor")
        self.invoke("revert", "--yes")

    def test_r6_k08_normalized_cwd_and_quoted_path(self):
        filename = "sample.cmd" if os.name == "nt" else "sample"
        write(self.root / filename, "decoy").chmod(0o755)
        real = write(self.root / "tools dir" / filename, "real")
        real.chmod(0o755)
        entries = ["", ".", "./", ".//", "child/.."]
        if os.name == "nt":
            entries.extend([".\\", ".\\\\", '"."', '".\\"', '""'])
        with chdir(self.root):
            for entry in entries:
                with self.subTest(entry=entry):
                    search = os.pathsep.join((entry, str(real.parent)))
                    self.assertEqual(Path(resolve_command("sample", path=search)), real)
                    self.assertIsNone(resolve_command("sample", path=entry))
            if os.name == "nt":
                self.assertEqual(Path(resolve_command("sample", path=f'"{real.parent}"')), real)

    def test_r6_k09_shadow_and_mount_in_secondary_registry_containers(self):
        skill(self.repo)
        shadow = self.root / "shadow"
        skill(shadow / "demo")
        registry = self.paths.config("skills_json")
        for key in ("entries", "skills", "paths", "skillPaths"):
            for path in (shadow, self.paths.skills("agy")):
                with self.subTest(key=key, path=path):
                    value = path.as_posix() if key == "paths" else {"path": path.as_posix()}
                    containers = {"entries": [], "skills": [], "paths": [], "skillPaths": []}
                    containers[key] = [value]
                    raw = json.dumps(containers)
                    write(registry, raw)
                    self.assertEqual(self.dev(code=3)["errors"][0]["kind"], "CONFLICT")
                    self.assertEqual(registry.read_bytes(), raw.encode())
                    self.assertFalse(self.paths.skills("agy").exists())

    def test_r6_k09_registry_edits_only_the_owned_container(self):
        skill(self.repo)
        registry = write(self.paths.config("skills_json"), '{"paths": ["external"]}')
        self.dev()
        data = json.loads(registry.read_bytes())
        data["skills"] = []
        data["skillPaths"] = [{"path": "second"}]
        write(registry, json.dumps(data))
        self.invoke("doctor")
        duplicate = dict(data, skills=[self.paths.skills("agy").as_posix()])
        write(registry, json.dumps(duplicate))
        self.invoke("doctor", code=8)
        self.invoke("revert", "--yes", code=4)
        write(registry, json.dumps(data))
        self.invoke("revert", "--yes")
        self.assertEqual(json.loads(registry.read_bytes()),
                         {"paths": ["external"], "skills": [], "skillPaths": [{"path": "second"}]})

    def test_r6_k10_third_party_task_runners_rejected(self):
        for command in ("make", "rake", "just", "cargo", "pytest", "dotnet", "CARGO.EXE"):
            with self.subTest(command=command):
                manifest = HTTP.split('transport =')[0] + (
                    f'transport = "stdio"\ncommand = "{command}"\nargs = []\n')
                bundle(self.repo, manifest)
                self.catalog("bundle", publish(self.repo))
                doc = self.install(code=5)
                self.assertIn("Third-party local execution", doc["errors"][0]["message"])
                self.assertFalse(self.paths.installed.exists())
