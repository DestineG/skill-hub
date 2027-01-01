import contextlib
import io
import json
import tomllib
from pathlib import Path
from unittest.mock import patch

from support import HTTP, Sandbox, bundle, publish, skill, write
from skill_hub import cli, fs_ops, state
from skill_hub.adapters import adapter
from skill_hub.toml_writer import END


class Lifecycle(Sandbox):
    def test_r2_k08_read_only_wrong_home_across_hosts(self):
        skill(self.repo)
        self.dev("agy,claude,codex")
        self.invoke("disable", "demo", "--host", "claude")
        before = self.paths.ledger.read_bytes()
        other = self.root / "other"
        flags = ("--user-home", str(other))
        view = self.invoke("list", *flags)["results"][0]["hosts"]
        self.assertEqual({v["status"] for v in view.values()}, {"diverged"})
        for host in ("agy", "claude", "codex"):
            doc = self.invoke("doctor", "--unit", "demo", "--host", host, *flags, code=8)
            self.assertEqual(doc["results"], [{"unit": "demo", "host": host, "status": "FAIL"}])
            self.assertIn("home", doc["errors"][0]["message"])
        self.invoke("enable", "demo", *flags, code=3)
        self.assertEqual(self.paths.ledger.read_bytes(), before)
        self.assertFalse(other.exists())
        self.invoke("revert", "--yes")

    def test_r2_k08_read_only_wrong_link_root(self):
        skill(self.repo)
        self.dev("codex")
        original = self.paths.ledger.read_bytes()
        data = self.data()
        link = data["units"]["demo"]["hosts"]["codex"]["skills"][0]
        link["link_path"] = (self.root / "unexpected").as_posix()
        write(self.paths.ledger, json.dumps(data))
        self.assertEqual(self.invoke("list")["results"][0]["hosts"]["codex"]["status"], "diverged")
        self.invoke("doctor", "--unit", "demo", "--host", "codex", code=8)
        self.invoke("disable", "demo", code=4)
        self.paths.ledger.write_bytes(original)
        self.invoke("revert", "--yes")

    def test_r2_k13_missing_host_value_json(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(cli.main(["list", "--host", "--json"]), 2)
        doc = json.loads(out.getvalue())
        self.assertEqual((doc["command"], doc["errors"][0]["kind"]), ("list", "INVALID"))
        self.assertEqual(err.getvalue(), "")
        self.assertEqual(cli._envelope(["list", "--host", "--", "--json"]), ("list", False))

    def test_r2_k14_external_toml_error_vs_managed_drift(self):
        bundle(self.repo, HTTP)
        self.catalog("bundle")
        self.dev("codex")
        path = self.paths.config("config_toml")
        block = path.read_bytes()
        for contents, code in ((b"bad = [\n" + block, 7), (block + b"[bad\n", 7),
                               (block.replace(b"enabled = true", b"enabled = ["), 4),
                               (block.replace(b"18765", b"18766"), 4)):
            path.write_bytes(contents)
            self.invoke("disable", "demo", code=code)
            self.invoke("revert", "--dry-run", code=code)
            self.assertEqual(path.read_bytes(), contents)
        path.write_bytes(block)
        self.invoke("revert", "--yes")

    def test_r2_k15_k17_doctor_reports_every_requested_binding(self):
        skill(self.repo)
        self.dev()
        hosts = ["agy", "codex", "claude"]
        for name in ("demo", "absent"):
            doc = self.invoke("doctor", "--unit", name, "--host", ",".join(hosts), code=8)
            missing = hosts[1:] if name == "demo" else hosts
            self.assertEqual([(r["unit"], r["host"], r["status"]) for r in doc["results"]],
                             [(name, h, "FAIL" if h in missing else "PASS") for h in hosts])
            self.assertEqual([(e["unit"], e["host"], e["code"]) for e in doc["errors"]],
                             [(name, h, 8) for h in missing])
        error = self.invoke("doctor", "--unit", "absent", code=8)["errors"][0]
        self.assertEqual((error["unit"], error["host"]), ("absent", None))
        self.invoke("revert", "--yes")

    def test_def_12_whitespace_toml(self):
        bundle(self.repo, HTTP)
        self.catalog("bundle")
        path = write(self.paths.config("config_toml"), "")
        for initial in (b" \r ", b" \t\r\n", b"\t\r\r\n", b"\v\f"):
            path.write_bytes(initial)
            self.dev("codex")
            origin = self.data()["host_baselines"]["codex"]["config_toml"]
            self.assertIs(origin["existed_before"], True)
            self.assertIs(origin["existed_empty"], True)
            self.invoke("doctor")
            self.invoke("revert", "--yes")
            self.assertEqual(path.read_bytes(), b"")

    def test_def_18_non_directory_parent(self):
        parent = write(self.root / "plain", "data")
        self.assertIsNone(fs_ops.info(parent / "child"))
        with patch.object(Path, "lstat", side_effect=NotADirectoryError):
            self.assertIsNone(fs_ops.info(parent / "child"))

    def test_def_19_invalid_external_agy_path(self):
        skill(self.repo)
        path = write(self.paths.config("skills_json"), '{"skills":["bad-path"]}')
        original = Path.resolve

        def resolve(value, *args, **kwargs):
            if value.name == "bad-path":
                raise OSError("invalid external path")
            return original(value, *args, **kwargs)

        with patch.object(Path, "resolve", resolve):
            doc = self.dev(code=7)
        self.assertEqual(doc["errors"][0]["message"], "Invalid path in AGY skills.json")
        self.assertEqual(path.read_bytes(), b'{"skills":["bad-path"]}')

    def test_def_22_error_envelope_options(self):
        for option in ("--catalog", "--hub-home", "--user-home", "--dev", "--to", "--from",
                       "--host", "--select", "--confirm-sha", "--tag", "--type", "--unit",
                       "--smoke-timeout"):
            with self.subTest(option=option):
                doc = self.invoke(option, "install", "doctor", "--unknown", code=2)
                self.assertEqual(doc["command"], "doctor")
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    self.assertEqual(cli.main(["doctor", option, "--json", "--bad"]), 2)
                self.assertEqual(err.getvalue(), "")
                failure = json.loads(out.getvalue())
                self.assertEqual(failure["command"], "doctor")
                self.assertEqual(failure["errors"][0]["kind"], "INVALID")
        self.assertEqual(cli._envelope(["--catalog=doctor", "list", "--json"]), ("list", True))
        self.assertEqual(cli._envelope(["list", "--", "--json"]), ("list", False))

    def test_def_23_explicit_missing_catalog(self):
        self.cat.unlink()
        self.invoke("doctor", code=8)
        self.assertFalse(self.hub.exists())

    def test_def_26_codex_inline_table_diagnostic(self):
        bundle(self.repo, HTTP)
        self.catalog("bundle")
        for text in ('mcp_servers = { old = { command = "cli" } }', '"mcp_servers" = {}'):
            path = write(self.paths.config("config_toml"), text)
            doc = self.dev("codex", code=7)
            self.assertEqual(doc["errors"][0]["message"],
                             "Codex config.toml defines mcp_servers as an inline table; convert it "
                             "to a standard [mcp_servers.<name>] table before managing MCP servers")
            self.assertEqual(path.read_bytes(), text.encode())
        write(path, '# mcp_servers = {}\n[mcp_servers.mine]\ncommand = "external"')
        self.dev("codex")
        self.invoke("revert", "--yes")

    def test_def_28_doctor_names_shadow_and_drift(self):
        bundle(self.repo, HTTP)
        self.catalog("bundle")
        self.dev("agy,codex")
        for host, base in (("agy", ".gemini/config/skills"), ("codex", ".agents/skills")):
            shadow = self.user / base / "demo-skill"
            shadow.mkdir(parents=True)
            doc = self.invoke("doctor", "--host", host, code=8)
            self.assertIn(shadow.as_posix(), doc["errors"][0]["message"])
            shadow.rmdir()
        for key, before, after, label in (("mcp_config", "18765", "18766", "mcpServers.shub-demo--echo"),
                                           ("config_toml", "18765", "18766", "[mcp_servers.shub-demo--echo]"),
                                           ("skills_json", "mounts", "other", "skills.json entries")):
            path = self.paths.config(key)
            original = path.read_bytes()
            path.write_bytes(original.replace(before.encode(), after.encode()))
            self.assertIn(label, self.invoke("doctor", code=8)["errors"][0]["message"])
            path.write_bytes(original)

    def test_def_29_codex_trailing_newline(self):
        bundle(self.repo, HTTP)
        self.catalog("bundle")
        path = write(self.paths.config("config_toml"), "")
        for ending in (b"", b"\n", b"\r\n", b"\n\n", b"  "):
            original = b'title="user"' + ending
            path.write_bytes(original)
            self.dev("codex")
            self.invoke("update", "demo")
            self.invoke("disable", "demo")
            self.assertEqual(path.read_bytes(), original)
            self.invoke("enable", "demo")
            self.invoke("revert", "--yes")
            self.assertEqual(path.read_bytes(), original)

    def test_empty_headers_and_non_utf8_output(self):
        for host in ("agy", "claude", "codex"):
            client = adapter(self.paths, state.empty(self.paths), "demo", host)
            entry = client.render(dict(transport="http", url="https://example.org", static_headers={}))
            self.assertFalse({"headers", "http_headers"} & entry.keys())
        write(self.cat, self.cat.read_text("utf-8").replace("Demo", "雪"))
        buf = io.BytesIO()
        with io.TextIOWrapper(buf, encoding="ascii", write_through=True) as stream, \
                contextlib.redirect_stdout(stream):
            self.assertEqual(cli.main([*self.flags[1:], "catalog"]), 0)
            self.assertIn(b"description=?", buf.getvalue())

    def test_read_only_and_options(self):
        self.invoke("list")
        self.invoke("doctor", last=True)
        self.invoke("catalog", "--type", "skill", "--tag", "local", last=True)
        self.install("agy", "--dry-run")
        self.invoke("bootstrap")
        self.invoke("bootstrap", "--all-default", "--to", "agy")
        self.invoke("bootstrap", "--select", "demo", "--yes", "--to", "codex", "--dry-run")
        self.invoke("revert", "--dry-run")
        self.assertFalse(self.hub.exists())
        self.assertEqual(list(self.user.iterdir()), [])
        for args in [("revert",), ("enable",), ("install", "demo", "--to", "other"),
                     ("update",), ("update", "--all", "demo"), ("doctor", "--force"),
                     ("disable", "demo", "--host", "agy,agy")]:
            self.invoke(*args, code=2)

    def test_dev_idempotence_and_disabled(self):
        marker = skill(self.repo)
        self.dev("agy,codex")
        before = self.paths.ledger.read_bytes()
        self.dev("agy,codex", last=True)
        self.assertEqual(before, self.paths.ledger.read_bytes())
        entry = self.invoke("list", "--host", "agy")["results"][0]
        self.assertEqual(set(entry["hosts"]), {"agy"})
        self.assertEqual(entry["mode"], "dev")
        self.invoke("disable", "demo", "--host", "agy")
        mount = self.paths.skills("agy") / "demo"
        self.assertFalse(mount.exists())
        self.assertEqual(self.binding()["status"], "disabled")
        skill(mount)
        self.invoke("enable", "demo", "--host", "agy", code=3)
        self.invoke("uninstall", "demo", "--from", "codex")
        self.invoke("uninstall", "demo")
        self.assertFalse(self.paths.installed.exists())
        self.assertTrue(marker.exists() and (mount / "SKILL.md").exists())
        self.assertEqual(self.data()["units"], {})

    def test_host_files_empty_revert(self):
        bundle(self.repo)
        self.catalog("bundle")
        files = [self.paths.config(k) for k in ("skills_json", "mcp_config", "config_toml")]
        for initial in ("", " \n\t"):
            for file in files:
                write(file, initial)
            self.dev("agy,codex", "--build")
            self.invoke("doctor", "--mcp-smoke")
            self.assertIn(self.paths.skills("agy").as_posix(), files[0].read_text("utf-8"))
            self.assertTrue(self.data()["host_baselines"]["agy"]["mcp_config"]["existed_empty"])
            self.invoke("revert", "--yes")
            for file in files:
                self.assertEqual(file.read_bytes(), b"")
            self.assertFalse(self.paths.installed.exists())
            self.assertFalse((self.hub / "mounts").exists())
            self.assertFalse((self.repo / "dist").exists())

    def test_external_files_and_managed_divergence(self):
        bundle(self.repo, HTTP)
        self.catalog("bundle")
        agy = self.paths.config("mcp_config")
        codex = self.paths.config("config_toml")
        write(agy, '{"mcpServers":{"existing":{"serverUrl":"https://host"}}}')
        write(codex, 'title = "外部"\n[other]\nx = 3\n[mcp_servers.mine]\ncommand = "a"\n')
        self.dev("agy,codex")
        obj = json.loads(agy.read_bytes())
        server = obj["mcpServers"]["shub-demo--echo"]
        self.assertEqual(server["serverUrl"], "http://127.0.0.1:18765/mcp")
        self.assertIs(server["disabled"], False)
        server["disabled"] = True
        write(agy, json.dumps(obj))
        before = {p: (p.read_bytes(), p.stat().st_mtime_ns)
                  for p in (agy, codex, self.paths.ledger)}
        self.invoke("revert", "--yes", code=4)
        self.assertEqual(before, {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in before})
        self.assertTrue((self.paths.skills("codex") / "demo-skill").exists())
        self.invoke("doctor", code=8)
        self.invoke("disable", "demo", "--host", "agy", code=4)
        server["disabled"] = False
        obj["new"] = 42
        write(agy, json.dumps(obj))
        write(codex, codex.read_text("utf-8") + '\n[extra]\ny = 1\n')
        self.invoke("revert", "--yes")
        self.assertEqual(json.loads(agy.read_bytes()),
                         {"mcpServers": {"existing": {"serverUrl": "https://host"}}, "new": 42})
        self.assertEqual(tomllib.loads(codex.read_text("utf-8")),
                         {"title": "外部", "other": {"x": 3}, "extra": {"y": 1},
                          "mcp_servers": {"mine": {"command": "a"}}})

    def test_rogue_block_and_link_replacement(self):
        bundle(self.repo, HTTP)
        self.catalog("bundle")
        self.dev("codex,agy")
        file = self.paths.config("config_toml")
        original = file.read_text("utf-8")
        write(file, original.replace(END, '[mcp_servers.rogue]\nurl = "external"\n' + END))
        self.invoke("revert", "--yes", code=4)
        self.invoke("doctor", "--host", "codex", code=8)
        write(file, original)
        link = self.paths.skills("agy") / "demo-skill"
        target = Path(self.binding()["skills"][0]["target_path"])
        fs_ops.drop_link(link, target)
        self.assertTrue((target / "SKILL.md").exists())
        link.mkdir()
        self.invoke("revert", "--yes", code=4)
        link.rmdir()
        fs_ops.make_link(link, self.repo)
        self.invoke("uninstall", "demo", "--from", "agy", code=4)
        fs_ops.drop_link(link, self.repo)
        fs_ops.make_link(link, target)
        self.invoke("revert", "--yes")

    def test_conflicts_and_diagnostics(self):
        skill(self.repo)
        for folder, host in [(".gemini/config/skills", "agy"), (".agents/skills", "codex"),
                             (".claude/skills", "claude"), (".codex/skills", "codex")]:
            path = self.user / folder / "demo"
            path.mkdir(parents=True)
            self.dev(host, code=3)
            path.rmdir()
        skill(self.root / "others/demo")
        write(self.paths.config("skills_json"), json.dumps({"skills": [{"path": str(self.root / "others")}]}))
        self.dev("agy", code=3)
        self.dev("codex")
        skill(self.user / ".agents/skills/demo")
        self.invoke("doctor", code=8)
        self.invoke("revert", "--yes")

    def test_partial_update_keeps_failed_host(self):
        skill(self.repo)
        publish(self.repo)
        self.install("agy,codex")
        old = self.binding("codex")
        skill(self.repo, body="marker-two")
        new = publish(self.repo)
        make_link = fs_ops.make_link

        def fail_new(path, target, **kwargs):
            if path.parent == self.paths.skills("codex") and new[:12] in str(target):
                raise OSError
            make_link(path, target, **kwargs)

        with patch.object(fs_ops, "make_link", side_effect=fail_new):
            self.invoke("update", "demo", code=12)
        self.assertEqual(self.binding("codex"), old)
        self.assertEqual(self.binding()["resolved_commit"], new)
        self.assertIn("marker-one", (self.paths.skills("codex") / "demo/SKILL.md").read_text())
        self.assertIn("marker-two", (self.paths.skills("agy") / "demo/SKILL.md").read_text())
        self.invoke("doctor")
        self.invoke("uninstall", "demo", "--from", "codex")
        # The updated host still keeps this revision as its previous version.
        self.assertEqual(self.binding()["previous"]["rev_id"], old["rev_id"])
        self.assertTrue(Path(old["install_dir"]).exists())
        self.invoke("uninstall", "demo", "--from", "agy")
        self.assertFalse(Path(old["install_dir"]).exists())
        self.invoke("revert", "--yes")

    def test_corrupt_files_and_io(self):
        bundle(self.repo, HTTP)
        self.catalog("bundle")
        for key, host in [("config_toml", "codex"), ("skills_json", "agy"), ("mcp_config", "agy")]:
            path = write(self.paths.config(key), "[[[")
            self.dev(host, code=7)
            self.assertEqual(path.read_bytes(), b"[[[")
            path.unlink()
        write(self.paths.ledger, "invalid")
        self.invoke("list", code=1)

    def test_only_detected_hosts(self):
        skill(self.repo)
        with patch("skill_hub.paths.resolve_command", return_value=None):
            self.invoke("install", "demo", "--dev", str(self.repo), code=2)
            (self.user / ".codex").mkdir()
            self.invoke("install", "demo", "--dev", str(self.repo))
            self.assertEqual(set(self.data()["units"]["demo"]["hosts"]), {"codex"})
            self.invoke("revert", "--yes")
