"""Round 10 regressions for installation, ledger recovery and MCP smoke checks."""

import json
from functools import partial
from pathlib import Path
from unittest.mock import patch

from support import HTTP, Sandbox, bundle, publish, skill, write
from skill_hub import fs_ops, git_ops, smoke, state
from skill_hub.adapters import claude
from skill_hub.models import HubError
from skill_hub.toml_writer import END, START


class Round10(Sandbox):
    def test_r10_01_tracked_link_to_git_head_rejected_before_staging(self):
        skill(self.repo)
        leak = write(self.repo / "leak", ".git/HEAD")
        sha = publish(self.repo, symlinks={leak})
        for native in ("true", "false"):
            git = partial(git_ops.git, "-c", f"core.symlinks={native}")
            for trust in ("own", "third_party"):
                with self.subTest(native=native, trust=trust), patch.object(git_ops, "git", git):
                    self.catalog(sha=sha if trust == "third_party" else None)
                    error, = self.install(code=5)["errors"]
                    self.assertEqual(error["message"], "Symlink points to excluded metadata")
                    self.assertFalse(self.paths.installed.exists() or self.paths.ledger.exists())
                    self.assertFalse(self.paths.skills("agy").exists())

    def test_r10_02_corrupt_pending_transaction_never_locks_or_recovers(self):
        home = self.user.as_posix()
        pending = dict(id="a" * 32, unit="demo", host="agy", user_home=home, started=0, actions=[])
        malformed = [{}]
        for key in pending:
            missing = pending.copy()
            del missing[key]
            malformed.append(missing)
        for key, value in (("id", 1), ("unit", []), ("host", "other"), ("user_home", None),
                           ("started", False), ("started", 1), ("actions", {}), ("actions", [{}])):
            malformed.append(dict(pending, **{key: value}))
        for bad in malformed:
            with self.subTest(pending=bad):
                data = dict(state.empty(self.paths), user_home=home, pending_tx=bad)
                ledger = write(self.paths.ledger, json.dumps(data))
                before = ledger.read_bytes(), ledger.stat().st_mtime_ns
                for args in (("revert", "--dry-run"), ("revert", "--yes"), ("doctor",), ("list",),
                             ("uninstall", "demo")):
                    self.invoke(*args, code=1)
                    self.assertFalse((self.hub / "hub.lock").exists())
                    self.assertEqual((ledger.read_bytes(), ledger.stat().st_mtime_ns), before)

    def test_f10_01_disabled_claude_fingerprint_prevents_any_removal(self):
        self.fake_claude()
        bundle(self.repo, HTTP)
        self.catalog("bundle")
        self.dev("codex,claude")
        self.invoke("disable", "demo", "--host", "claude")
        original = self.paths.ledger.read_bytes()
        data = self.data()
        binding = data["units"]["demo"]["hosts"]["claude"]
        binding["mcp_servers"][0]["entry_sha256"] = "0" * 64
        write(self.paths.ledger, json.dumps(data))
        lock = self.hub / "hub.lock"
        lock.unlink()
        files = (self.paths.ledger, self.paths.config("claude"), self.paths.config("config_toml"),
                 Path(binding["install_dir"]) / "skill-bundle.toml")
        before = [(p.read_bytes(), p.stat().st_mtime_ns) for p in files]
        with patch.object(claude, "invoke") as invoke, \
                patch.object(fs_ops, "atomic", wraps=fs_ops.atomic) as atomic:
            self.invoke("doctor", code=8)
            for args in (("uninstall", "demo", "--dry-run"), ("uninstall", "demo"),
                         ("revert", "--dry-run"), ("revert", "--yes")):
                error, = self.invoke(*args, code=4)["errors"]
                self.assertEqual(error["kind"], "DIVERGED")
                self.assertFalse(lock.exists())
                self.assertEqual([(p.read_bytes(), p.stat().st_mtime_ns) for p in files], before)
            invoke.assert_not_called()
            atomic.assert_not_called()
        self.paths.ledger.write_bytes(original)
        self.invoke("revert", "--yes")

    def test_f10_02_codex_block_hash_precedes_external_toml_syntax(self):
        bundle(self.repo, HTTP)
        self.catalog("bundle")
        self.dev("codex")
        config = self.paths.config("config_toml")
        block = config.read_bytes()
        changed = block.replace(b"enabled = true", b"enabled  = true")
        self.assertNotEqual(block, changed)
        lock = self.hub / "hub.lock"
        lock.unlink()
        for managed, code in ((changed, 4), (b"", 4), (block, 7)):
            with self.subTest(managed=managed):
                config.write_bytes(b"bad =\n" + managed)
                files = (config, self.paths.ledger)
                before = [(p.read_bytes(), p.stat().st_mtime_ns) for p in files]
                for args in (("uninstall", "demo", "--dry-run"), ("revert", "--dry-run"),
                             ("revert", "--yes")):
                    self.invoke(*args, code=code)
                    self.assertFalse(lock.exists())
                    self.assertEqual([(p.read_bytes(), p.stat().st_mtime_ns) for p in files], before)
        config.write_bytes(block)
        self.invoke("revert", "--yes")

    def test_f10_03_revert_retries_locked_mount_and_its_parents(self):
        skill(self.repo)
        root = self.hub / "mounts"
        rmdir = Path.rmdir

        def locked(path):
            if path == held:
                raise PermissionError
            rmdir(path)

        for held in (self.paths.skills("agy"), root / "agy", root):
            with self.subTest(held=held):
                self.dev()
                with patch.object(Path, "rmdir", locked):
                    result = self.invoke("revert", "--yes", code=9)
                    self.assertEqual(result["errors"][0]["kind"], "RECOVERY_REQUIRED")
                    self.assertTrue(held.is_dir())
                    self.assertFalse(self.paths.installed.exists())
                    data = self.data()
                    self.assertEqual(data["user_home"], self.user.as_posix())
                    self.assertFalse(data["units"] or data["pending_cleanup"] or data["deferred_gc"])
                    self.invoke("doctor", code=8)
                    self.invoke("revert", "--dry-run")
                    self.invoke("revert", "--yes", "--user-home", str(self.root / "other"), code=3)
                    self.assertEqual(self.data(), data)
                self.invoke("revert", "--yes")
                self.assertFalse(root.exists() or self.paths.ledger.exists())

    def test_f10_03_failed_install_leaves_unrelated_empty_mount_parent(self):
        parent = self.paths.skills("agy").parent
        parent.mkdir(parents=True)
        self.install(code=6)  # The local repository does not exist.
        self.invoke("revert", "--yes")
        self.assertTrue(parent.is_dir())

    def test_f10_05_split_crlf_does_not_dispatch_partial_json(self):
        data = (b'id: 1\r\ndata:\r\n\r\ndata: {"jsonrpc":"2.0",\r\n'
                b'data: "id":2,"result":{}}\r\n\r\n')
        for split in range(len(data) + 1):
            with self.subTest(split=split):
                self.assertEqual(smoke.sse([data[:split], data[split:]], 2),
                                 {"jsonrpc": "2.0", "id": 2, "result": {}})
        self.assertEqual(smoke.sse([b'data: {"id":2}\r', b'\r'], 2), {"id": 2})

    def test_f10_06_cursor_cycles_and_page_limit(self):
        def send(msg, version):
            if msg["method"] == "notifications/initialized":
                return
            if msg["method"] == "initialize":
                result = {"protocolVersion": version}
            else:
                requests.append(msg["params"])
                index = len(requests)
                result = {"tools": [], "nextCursor": str(index) if unique else "same"}
                if index == found:
                    result["tools"].append({"name": "ping"})
            return {"jsonrpc": "2.0", "id": msg["id"], "result": result}

        for unique, found, limit in ((False, 3, 2), (True, 21, 20), (True, 20, 20)):
            with self.subTest(unique=unique, found=found):
                requests = []
                if found > limit:
                    with self.assertRaises(HubError) as exc:
                        smoke.exchange(send, "ping")
                    self.assertEqual(exc.exception.code, 8)
                else:
                    smoke.exchange(send, "ping")
                self.assertEqual(len(requests), limit)
        requests = []
        smoke.exchange(send, None)
        self.assertEqual(requests, [{}])

    def test_r9_k01_non_object_registry_rejected_before_any_write(self):
        bundle(self.repo, HTTP)
        self.catalog("bundle")
        publish(self.repo)
        registry = self.paths.config("skills_json")
        for raw in ("[]", '[{"path":"external"}]', "null", "true", "1", '"dir"'):
            with self.subTest(raw=raw):
                write(registry, raw)
                before = registry.stat().st_mtime_ns
                with patch.object(state, "lock", wraps=state.lock) as lock, \
                        patch.object(fs_ops, "atomic", wraps=fs_ops.atomic) as atomic:
                    error, = self.install(code=7)["errors"]
                    self.assertEqual((error["host"], error["kind"]), ("agy", "HOST_ERROR"))
                    self.assertEqual(error["message"], "Invalid AGY skill registry")
                    lock.assert_not_called()
                    atomic.assert_not_called()
                self.assertEqual((registry.read_bytes(), registry.stat().st_mtime_ns), (raw.encode(), before))
                self.assertFalse(self.hub.exists() or self.paths.config("mcp_config").exists())

    def test_r9_k01_array_after_disable_cannot_be_registered_on_enable(self):
        skill(self.repo)
        self.dev()
        self.invoke("disable", "demo")
        registry = write(self.paths.config("skills_json"), "[]")
        ledger = self.paths.ledger.read_bytes()
        error, = self.invoke("enable", "demo", code=7)["errors"]
        self.assertEqual(error["message"], "Invalid AGY skill registry")
        self.assertEqual((registry.read_bytes(), self.paths.ledger.read_bytes()), (b"[]", ledger))
        self.assertFalse(self.paths.skills("agy").exists())
        self.invoke("revert", "--yes")

    def test_r9_k02_binary_catalog_secret_is_a_doctor_failure(self):
        self.cat.write_bytes(b"\xff\0ghp_synthetic_example")
        doc = self.invoke("doctor", code=8)
        error, = doc["errors"]
        self.assertEqual((error["code"], error["kind"]), (8, "DOCTOR_FAILED"))
        self.assertIn("secret", error["message"])
        self.assertNotIn("ghp_", json.dumps(doc))
        self.assertFalse(self.hub.exists())

    def test_r9_k02_binary_secret_and_broken_unit_in_either_order(self):
        skill(self.repo / "demo")
        skill(self.repo / "other", "other")
        self.catalog(source='subpath = "demo"')
        text = self.cat.read_text("utf-8")
        write(self.cat, text + text[text.index("[capabilities.demo]"):].replace("demo", "other"))
        self.dev("codex")
        self.invoke("install", "other", "--dev", str(self.repo), "--to", "codex")
        data = self.data()
        directory = Path(self.binding("codex")["install_dir"])
        (directory / "blob").write_bytes(b"\0ghp_synthetic_example")
        other = Path(data["units"]["other"]["hosts"]["codex"]["install_dir"])
        (other / "SKILL.md").unlink()
        for order in (("demo", "other"), ("other", "demo")):
            with self.subTest(order=order):
                data["units"] = {name: data["units"][name] for name in order}
                write(self.paths.ledger, json.dumps(data))
                doc = self.invoke("doctor", code=8)
                self.assertEqual([(e["unit"], e["code"], e["kind"]) for e in doc["errors"]],
                                 [(name, 8, "DOCTOR_FAILED") for name in order])
                self.assertNotIn("ghp_", json.dumps(doc))
        self.invoke("revert", "--yes")

    def test_r9_k03_doctor_reports_intact_changed_and_missing_orphans(self):
        bundle(self.repo, HTTP)
        self.catalog("bundle")
        self.dev("codex")
        data = self.data()
        data["units"].clear()
        write(self.paths.ledger, json.dumps(data))
        config = self.paths.config("config_toml")
        ledger = self.paths.ledger.read_bytes()
        self.invoke("doctor", "--host", "agy")
        for content in (config.read_bytes(), b"", None):
            with self.subTest(content=content):
                if content is None:
                    config.unlink()
                else:
                    config.write_bytes(content)
                doc = self.invoke("doctor", code=8)
                error, = doc["errors"]
                self.assertEqual((error["host"], error["kind"]), ("codex", "DOCTOR_FAILED"))
                self.assertIn("orphaned codex config_toml", error["message"].lower())
                self.assertEqual("missing or changed" in error["message"].lower(), not content)
                self.assertEqual(self.paths.ledger.read_bytes(), ledger)
                self.assertEqual(config.read_bytes() if config.exists() else None, content)

    def test_r9_k03_doctor_checks_orphaned_agy_registry_without_mounts(self):
        skill(self.repo)
        self.dev()
        link, = self.binding()["skills"]
        fs_ops.drop_link(Path(link["link_path"]), link["target_path"])
        data = self.data()
        data["units"].clear()
        write(self.paths.ledger, json.dumps(data))
        registry = self.paths.config("skills_json")
        for content in (registry.read_bytes(), b"{}"):
            registry.write_bytes(content)
            error, = self.invoke("doctor", "--host", "agy", code=8)["errors"]
            self.assertIn("orphaned agy skills_json", error["message"].lower())
            self.assertEqual(registry.read_bytes(), content)

    def test_r9_k05_quotes_escapes_comments_and_literal_strings(self):
        bundle(self.repo, HTTP)
        self.catalog("bundle")
        external = ('basic = "\\"#\'\'\'" # """\n'
                    "literal = '\"\"\"#' # '''\n"
                    'doc = """escaped \\"""\n'
                    f"{START}\n{END}\n"
                    '""""\n'
                    "note = '''backslash \\\n"
                    f"{START}\n{END}\n"
                    "'''''\n")
        path = write(self.paths.config("config_toml"), external)
        self.dev("codex")
        self.invoke("doctor")
        self.invoke("revert", "--yes")
        self.assertEqual(path.read_bytes(), external.encode())
        write(path, external + f"{START}\n{END}\n")
        self.dev("codex", code=3)

    def test_r9_k05_array_comments_are_not_top_level_markers(self):
        bundle(self.repo, HTTP)
        self.catalog("bundle")
        external = f'items = [\r\n{START}\r\n["]"], # ]\r\n{END}\r\n]\r\n'
        path = write(self.paths.config("config_toml"), external)
        self.dev("codex")
        self.invoke("doctor")
        self.invoke("revert", "--yes")
        self.assertEqual(path.read_bytes(), external.encode())
