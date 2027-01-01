import json
import os
import shutil
from pathlib import Path
from unittest.mock import patch

from support import HTTP, MANIFEST, ROOT, Sandbox, bundle, publish, skill, write
from skill_hub import config, fs_ops, security
from skill_hub.models import HubError
from skill_hub.paths import inside, relative


class Security(Sandbox):
    def test_r3_k02_runners_scripts_and_colon_arguments(self):
        safe = dict(command="safe-cli.exe", args=["serve", "--mode:local"])
        security.check_stdio(safe)
        runners = ("pyw", "pyw3.11", "pypyw", "PYPYW3.10.exe", "javaw.exe", "wsl",
                   "mshta", "rundll32", "ksh", "tcsh", "ash", "tsx", "ts-node",
                   "pip", "pip3", "PIP3.11.exe", "bash")
        scripts = ("pyw", "rb", "pl", "php", "jar", "mts", "cts", "tsx", "jsx",
                   "wsf", "vbe", "jse", "psm1")
        for value in (*runners, *("entry." + ext.upper() for ext in scripts)):
            for change in (dict(command=value), dict(args=[value]), dict(args=["--shell:" + value])):
                with self.subTest(change=change), self.assertRaises(HubError) as error:
                    security.check_stdio({**safe, **change})
                self.assertEqual(error.exception.code, 5)

    def test_r3_k02_execution_environment(self):
        for key in ("PATHEXT", "COMSPEC", "RUBYLIB", "PERL5LIB", "CLASSPATH",
                    "JDK_JAVA_OPTIONS", "GIT_SSH_COMMAND"):
            for change in (dict(static_env={key: "ignored"}), dict(env_vars=[key])):
                with self.subTest(change=change), self.assertRaises(HubError) as error:
                    security.check_stdio(dict(command="safe-cli", args=[], **change))
                self.assertEqual(error.exception.code, 5)

    def test_r3_k03_same_pin_manifest_shows_added_and_removed_subtrees(self):
        base = self.repo / "packages/demo"
        bundle(base, HTTP)
        other = base / "skills/replacement"
        skill(other, "replacement", "newly active skill")
        write(other / "docs/extra.md", "newly active reference\n")
        write(base / "alternate.toml", HTTP.replace("demo-skill", "replacement"))
        skill(base / "skills/unused", "unused", "never mounted")
        sha = publish(self.repo)
        source = 'subpath = "packages/demo"'
        self.catalog("bundle", sha, source=source)
        self.install()
        old = self.paths.ledger.read_bytes()
        self.catalog("bundle", sha, source=source + '\nmanifest = "alternate.toml"')
        review = self.invoke("update", "demo")["results"][0]
        self.assertEqual((review["from"], review["to"]), (sha, sha))
        for text in ("-marker-one", "+newly active skill", "+newly active reference"):
            self.assertIn(text, review["diff"])
        self.assertIn("extra.md", review["stat"])
        self.assertNotIn("unused", review["diff"])
        self.assertEqual(self.paths.ledger.read_bytes(), old)
        self.invoke("update", "demo", "--apply-third-party", "--confirm-sha", sha)
        self.assertTrue((self.paths.skills("agy") / "replacement/docs/extra.md").is_file())
        self.invoke("revert", "--yes")

    def test_r3_k03_new_mount_linted_before_review_and_apply(self):
        bundle(self.repo / "base", HTTP)
        for name in ("evil", "hidden"):
            candidate = self.repo / name
            bundle(candidate, HTTP)
            extra = f'[[skills]]\nname = "{name}"\npath = "skills/{name}"\n'
            write(candidate / f"{name}.toml", HTTP.replace("[[mcp_servers]]", extra + "[[mcp_servers]]"))
        skill(self.repo / "evil/skills/evil", "evil", "ghp_never_print_this")
        skill(self.repo / "hidden/skills/hidden", "hidden")
        write(self.repo / "hidden/skills/hidden/data/deep.dat", '\0\npassword: "do-not-print"\n')
        sha = publish(self.repo)
        self.catalog("bundle", sha, source='subpath = "base"')
        self.install()
        before = self.paths.ledger.read_bytes()
        apply = ("--apply-third-party", "--confirm-sha", sha)
        for name in ("evil", "hidden"):
            self.catalog("bundle", sha, source=f'subpath = "{name}"\nmanifest = "{name}.toml"')
            for args in (("update", "demo"), ("update", "demo", *apply),
                         ("install", "demo", "--to", "agy", *apply)):
                with self.subTest(name=name, args=args):
                    doc = self.invoke(*args, code=5)
                    self.assertEqual(doc["results"], [])
                    self.assertNotIn("ghp_", json.dumps(doc))
                    self.assertNotIn("do-not-print", json.dumps(doc))
                    self.assertEqual(self.paths.ledger.read_bytes(), before)
                    self.assertFalse((self.paths.skills("agy") / name).exists())
        self.invoke("revert", "--yes")

    def test_r3_k04_annotations_do_not_hide_literal_assignments(self):
        security.lint_diff("+def connect(host: str, api_key: str):\n+def verify(password: str):\n"
                           "+def refresh(access_token: str):\n+    password: bytes\n"
                           "+    api_key: SecretStr\n+    auth_token: object\n"
                           "+async def verify(password: custom_type):\n")
        for value in ("str", "bytes", "int", "float", "bool", "object", "Any", "None",
                      "Optional[bytes]", "Union[str, bytes]", "CustomValue", "custom_type):",
                      "custom_type,", "custom_type)"):
            security.lint_diff(f"+    password: {value}")
        for line in ('+def connect(password="unsafe-default"):', '+api_key: "SecretStr"',
                     "+password: sensitive", "+def check(password: str):  # ghp_example"):
            with self.subTest(line=line), self.assertRaises(HubError) as error:
                security.lint_diff(line)
            self.assertEqual(error.exception.code, 5)

    def test_r3_k04_url_authority_query_fragment_and_short_segments(self):
        path = "/Users/AliceSmith/AppData/Local/Temp/shub-sandbox-922c7954/skill-repo"
        for url in ("file:///C:" + path, "https://example.org?email=user@example.com",
                    "http://127.0.0.1:8080" + path, "http://[::1]" + path,
                    "https://example.org" + path + "#user@example.com"):
            with self.subTest(url=url):
                security.lint_diff(f'+url = "{url}"')
                if "#" not in url:
                    security.check_url(url, source=url.startswith("file:"))
        for url in ("https://user@example.org", "http://u:p@localhost/a",
                    "https://example.org#abcdefghijklmno0123456789ABCDEFGH"):
            with self.subTest(url=url), self.assertRaises(HubError) as error:
                security.lint_diff("+see " + url)
            self.assertEqual(error.exception.code, 5)

    def test_r3_k04_each_url_path_segment_is_linted(self):
        for base in ("file:///C:/Repos/", "https://example.org/path/", "http://localhost:9000/"):
            for secret in ("abcdefghijklmno0123456789ABCDEFG", "%61bcdefghijklmno0123456789ABCDEFG",
                           "ghp_short", "sk-short", "%41Izaexample"):
                url = base + secret + "/repo"
                for check in (security.lint_text, security.lint_diff,
                              lambda v: security.check_url(v, source=v.startswith("file:"))):
                    with self.subTest(url=url, check=check), self.assertRaises(HubError) as error:
                        check(url)
                    self.assertEqual(error.exception.code, 5)

    def test_r2_k02_same_pin_review_compares_selected_trees(self):
        skill(self.repo / "one", body="original subtree")
        skill(self.repo / "two", body="replacement subtree")
        skill(self.repo / "hidden", body="ghp_must_never_be_shown")
        sha = publish(self.repo)
        self.catalog(sha=sha, source='subpath = "one"')
        self.install("agy,codex")
        before = self.paths.ledger.read_bytes()
        self.catalog(sha=sha, source='subpath = "two"')
        self.install(code=5)
        self.install("agy", "--apply-third-party", code=5)
        self.install("agy", "--apply-third-party", "--confirm-sha", "f" * 40, code=5)
        self.invoke("bootstrap", "--to", "agy", "--all-default", "--yes", code=5)
        diff = self.invoke("update", "demo")["results"][0]
        self.assertEqual((diff["from"], diff["to"]), (sha, sha))
        self.assertIn("-original subtree", diff["diff"])
        self.assertIn("+replacement subtree", diff["diff"])
        self.assertIn("SKILL.md", diff["stat"])
        self.assertEqual(self.paths.ledger.read_bytes(), before)
        confirm = ("--apply-third-party", "--confirm-sha", sha)
        self.install("agy", *confirm)
        self.assertEqual(self.binding()["source"]["subpath"], "two")
        self.assertEqual(self.binding("codex")["source"]["subpath"], "one")
        self.install("codex", code=5)
        reviews = self.invoke("update", "demo")["results"]
        self.assertEqual(len(reviews), 1)
        self.assertIn("-original subtree", reviews[0]["diff"])
        self.invoke("update", "demo", *confirm)
        self.assertEqual(self.binding("codex")["source"]["subpath"], "two")
        self.catalog(sha=sha, source='subpath = "hidden"')
        for args in (("update", "demo"), ("update", "demo", *confirm),
                     ("install", "demo", "--to", "agy", *confirm)):
            result = self.invoke(*args, code=5)
            self.assertNotIn("ghp_", json.dumps(result))
        self.assertEqual(self.binding()["source"]["subpath"], "two")
        self.invoke("revert", "--yes")

    def test_r2_k02_same_pin_manifest_diff(self):
        bundle(self.repo, HTTP)
        write(self.repo / "alternate.toml", HTTP.replace("18765", "18766"))
        sha = publish(self.repo)
        self.catalog("bundle", sha)
        self.install("codex")
        self.catalog("bundle", sha, source='manifest = "alternate.toml"')
        self.install("codex", code=5)
        review = self.invoke("update", "demo")["results"][0]
        self.assertIn('-url = "http://127.0.0.1:18765/mcp"', review["diff"])
        self.assertIn('+url = "http://127.0.0.1:18766/mcp"', review["diff"])
        self.invoke("update", "demo", "--apply-third-party", "--confirm-sha", sha)
        self.assertEqual(self.binding("codex")["source"]["manifest"], "alternate.toml")
        self.assertIn("18766", self.paths.config("config_toml").read_text("utf-8"))
        self.invoke("revert", "--yes")

    def test_r2_k02_same_pin_url_and_skill_name_changes(self):
        skill(self.repo)
        sha = publish(self.repo)
        self.catalog(sha=sha)
        self.install()
        mirror = self.root / "mirror"
        shutil.copytree(self.repo, mirror)
        self.repo = mirror
        for field, source in (("url", ""), ("skill_name", 'skill_name = "demo"')):
            self.catalog(sha=sha, source=source)
            self.install(code=5)
            review = self.invoke("update", "demo")["results"][0]
            self.assertIn("+source." + field, review["diff"])
            self.invoke("update", "demo", "--apply-third-party", "--confirm-sha", sha)
            self.assertIn(field, self.binding()["source"])
        self.invoke("revert", "--yes")

    def test_r2_k04_blocked_launchers_scripts_and_static_env(self):
        safe = dict(command="safe-cli.exe", args=["serve"], static_env={"MODE": "quiet"})
        security.check_stdio(safe)
        for value in ("bunx", "PNPM", "pnpx", "yarn", "pipx", "nodejs", "py3", "bunx.cmd",
                      "py3.exe", "worker.mjs", "main.ts", "main.CJS", "run.vbs"):
            for case in (dict(command=value), dict(args=[value]), dict(args=["--runner=" + value])):
                with self.subTest(case=case), self.assertRaises(HubError) as error:
                    security.check_stdio({**safe, **case})
                self.assertEqual(error.exception.code, 5)
        for key in ("PYTHONHOME", "PYTHONUSERBASE", "NODE_PATH", "RUBYOPT", "PERL5OPT",
                    "JAVA_TOOL_OPTIONS"):
            with self.subTest(key=key), self.assertRaises(HubError) as error:
                security.check_stdio(dict(safe, static_env={key: "ignored"}))
            self.assertEqual(error.exception.code, 5)

    def test_r2_k11_sensitive_literals_and_normal_python(self):
        security.lint_diff("+sorted(items, key=lambda x: x.name)\n+def lookup(key='default'):\n"
                           "+key = 'skills'\n+auth = False\n+access_token = None\n"
                           "+private_key = keyring.read()\n+password = lambda: fetch()\n"
                           "+api_key = 'id'\n+auth_token: false\n+password = True\n"
                           "+def connect(password: Optional[str] = None):\n")
        for name in ("api_key", "access_token", "auth_token", "secret_key", "private_key",
                     "client_secret", "bearer_token", "password", "passwd",
                     "aws_secret_access_key", "github_token"):
            with self.subTest(name=name), self.assertRaises(HubError) as error:
                security.lint_diff(f'+key = "skills"; {name} = "sensitive-example"')
            self.assertEqual(error.exception.code, 5)
        for value in ("ghp_example", "Ab12Cd34Ef/Gh56Ij78Kl90Mn1/Op23Qr45St67Uv89=="):
            with self.assertRaises(HubError):
                security.lint_diff(f"+key = '{value}'")

    def test_r2_k12_url_paths_are_not_entropy_literals(self):
        base = self.cat.read_text("utf-8")
        for url in ("file:///C:/Users/AliceSmith/AppData/Local/Temp/shub-sandbox-922c7954/skill-repo",
                    "https://example.org/ExampleOrg42/CodeGenLibraryDev/Docs/v2026.1.git"):
            write(self.cat, base.replace(self.repo.as_uri(), url))
            self.assertEqual(config.catalog(self.cat)["demo"]["source"]["url"], url)
            security.lint_diff(f'+url = "{url}"')
        for url in ("https://user:pass@example.org/project", "https://example.org/?%74oken=hidden",
                    "file:///C:/Repos/ghp_example", "https://example.org/%67hp_example",
                    "https://example.org/test?q=abcdefghijklmno0123456789ABCDEFGH"):
            with self.subTest(url=url), self.assertRaises(HubError) as error:
                security.check_url(url, source=url.startswith("file:"))
            self.assertEqual(error.exception.code, 5)

    def test_def_02_third_party_execution(self):
        server = dict(command="safe-cli", args=["serve"])
        security.check_stdio(server)
        for cmd in ("pythonw", "PYTHONW.exe", "pythonw3.11", "dash", "zsh", "fish",
                    "csh", "pypy", "pypy3", "awk", "gawk", "nawk.exe"):
            with self.subTest(cmd=cmd), self.assertRaises(HubError) as error:
                security.check_stdio(dict(server, command=cmd))
            self.assertEqual(error.exception.code, 5)
        for key in ("PYTHONSTARTUP", "LD_LIBRARY_PATH", "DYLD_INSERT_LIBRARIES",
                    "DYLD_LIBRARY_PATH", "NODE_OPTIONS", "BASH_ENV", "ENV"):
            with self.subTest(key=key), self.assertRaises(HubError) as error:
                security.check_stdio(dict(server, static_env={key: "example"}))
            self.assertEqual(error.exception.code, 5)

    def test_def_03_base64_slashes(self):
        token = "Ab12Cd34Ef/Gh56Ij78Kl90Mn1/Op23Qr45St67Uv89=="
        for value in (token, token.rstrip("="), "ABCdefGHIjklMNO/PQRstuVWXyzabcdef"):
            with self.assertRaises(HubError) as error:
                security.lint_text(value)
            self.assertEqual(error.exception.code, 5)
            self.catalog(extra=f'tags = ["{value}"]')
            self.assertNotIn(value, json.dumps(self.invoke("catalog", code=5)))
        for path in ("https://github.com/owner/repo", "a/b/c/file.py",
                     "https://github.com/ExampleOrg/Tools/WorkingTree/components/server.py",
                     "C:/Users/Dev/AppData/Local/Temp/sh-42fop7/test/project/src/file.py"):
            security.lint_text(path)

    def test_def_07_default_catalog(self):
        items = config.catalog(ROOT / "catalog.toml")
        for unit, repo, sub in (("skill-hub", "skill-hub", "skills/skill-hub"),
                                ("rules-manager", "skills", "rules-manager")):
            item = items[unit]
            self.assertEqual((item["type"], item["trust"]), ("skill", "own"))
            self.assertIs(item["default_bootstrap"], True)
            self.assertEqual(item["source"], dict(kind="git", ref="main", subpath=sub,
                                                  url=f"https://github.com/DestineG/{repo}.git"))

    def test_def_08_frontmatter(self):
        path = self.repo / "SKILL.md"
        for header in ("name: demo", "name: demo\ndescription:", "name: demo\ndescription: null",
                       "name: demo\ndescription: []", "name: demo\ndescription: false",
                       "name: demo\ndescription: Manage CLI: catalog discovery",
                       "name: demo\ndescription: valid\nbad: plain: text",
                       "name: demo\ndescription: valid\nnot-a-field",
                       "name: demo\ndescription: valid\nname: demo",
                       "name: demo\ndescription: |wrong\n  text",
                       "name: demo\ndescription: >\nunindented",
                       'name: demo\ndescription: "unterminated',
                       "name: demo\ndescription: |\n    line\n  invalid"):
            with self.subTest(header=header):
                write(path, f"---\n{header}\n---\n")
                self.dev(code=2)
        write(path, "---\nname: demo\ndescription: text\n")
        self.dev(code=2)
        for desc in ('"Manage CLI: catalog discovery"', "'Use CLI: list' # note",
                     "|-\n  Manage CLI: catalog discovery", ">2\n  Manage CLI\n  with care"):
            write(path, f"---\nname: 'demo'\ndescription: {desc}\nmetadata:\n  tag: local\n---\n")
            config.check_skill(self.repo, "demo")

    def test_def_21_diff_assignment_boundaries(self):
        security.lint_diff("+author: Alice Smith\n+token_budget = 500\n+keywords: [git, cli]\n"
                           "+bypass: false\n+bearer_token_env_var = 'TEST_ENV'\n+password = ''\n")
        for key in ("api_key", "API-KEY", "accessToken", "auth_token", "secret-key", "password",
                    "passwd", "privateKey", "client_secret", "bearer-token", "SERVICE_API_KEY"):
            for line in (f'+{key} = "value"', f'-"{key}": "value"', f' {key}: plain'):
                with self.subTest(line=line), self.assertRaises(HubError) as error:
                    security.lint_diff(line)
                self.assertEqual(error.exception.code, 5)

    def test_lexical_rules(self):
        for name in ("con", "prn", "lpt1", "com9", "aux", "nul", "b--b", "a_b", "-abc", "x"*65):
            with self.subTest(name=name), self.assertRaises(HubError):
                security.identifier(name)
        self.assertEqual(security.identifier("a"*64), "a"*64)
        security.identifier("skill_x", skill=True)
        for value in ("\\\\host\\x", "/abs", "C:root", "../x", "a\\..\\b", "x:stream", ".. /host"):
            with self.assertRaises(HubError):
                relative(value)
        for value in ("http://host", "ssh://host", "file:///etc/passwd", "https://u:p@host",
                      "https://host?a_token=value", "https://host/%74oken=val", "http://localhost.evil"):
            with self.assertRaises(HubError):
                security.check_url(value)
        security.check_url("http://[::1]:9800/test")
        for name in ("python -c", "bad/path", "bash", "cmd.exe"):
            with self.assertRaises(HubError):
                security.binary(name)

    def test_unknown_fields_and_bad_types(self):
        self.assertIn("skill-hub", config.catalog(ROOT / "catalog.toml"))
        self.catalog(extra='undocumented = "wrong"')
        self.invoke("catalog", code=2)
        self.catalog("bundle")
        for text in (MANIFEST + 'other = "bad"\n', MANIFEST + 'url = "https://host"\n',
                     MANIFEST.replace("[build]", "[build]\ntimeout_sec = 601"),
                     MANIFEST.replace("TEMP", "temp"),
                     MANIFEST.replace("demo-skill", "mismatch", 1),
                     MANIFEST.replace("schema_version = 1", "schema_version = true"),
                     MANIFEST.replace("${PYTHON}", "${NOT_DEFINED}")):
            bundle(self.repo, text)
            self.dev(code=2)
        self.catalog(source='subpath = "../escape"')
        self.invoke("catalog", code=5)

    def test_secret_lint_and_redaction(self):
        for token in ["ghp_example", "sk-example", "AIzaexample", "Bearer value_987654321", "eyJabc.abc.def",
                      "abcdefghijklmno0123456789ABCDEFGH"]:
            self.catalog(extra=f'requires_cli = ["{token}"]')
            result = self.invoke("catalog", code=5)
            self.assertNotIn(token, json.dumps(result))
        self.catalog("bundle")
        for manifest in (MANIFEST.replace("MODE", "API_KEY"), HTTP.replace("X-Mode", "Authorization"),
                         HTTP.replace("/mcp", "/mcp?password=hidden"),
                         MANIFEST.replace('"safe"', '"ghp_something"')):
            bundle(self.repo, manifest)
            result = self.dev(code=5)
            self.assertNotIn("ghp_something", json.dumps(result))

    def test_third_party_guards(self):
        self.catalog(trust="third_party")
        self.invoke("catalog", code=5)
        self.catalog(sha="a"*39)
        self.invoke("catalog", code=5)
        self.catalog(sha="a"*40, source='ref = "main"')
        self.invoke("catalog", code=5)
        for text in (MANIFEST, MANIFEST.split("[build]")[0] + "[[skills]]" + MANIFEST.split("[[skills]]")[1]):
            bundle(self.repo, text)
            self.catalog("bundle", publish(self.repo))
            self.install(code=5)
            self.dev(code=5)
        self.assertFalse((self.repo / "dist").exists())

    def test_review_and_confirm_pinned_sha(self):
        skill(self.repo)
        old = publish(self.repo)
        self.catalog(sha=old)
        self.install()
        before = self.paths.ledger.read_bytes()
        skill(self.repo, body="marker-two")
        new = publish(self.repo)
        self.catalog(sha=new)
        self.install(code=5)
        with patch("skill_hub.engine.tempfile.TemporaryDirectory") as temporary:
            self.invoke("update", "demo", "--dry-run")
            temporary.assert_not_called()
        self.assertEqual(before, self.paths.ledger.read_bytes())
        diff = self.invoke("update", "demo")["results"][0]
        self.assertIn("SKILL.md", diff["stat"])
        self.assertIn("+marker-two", diff["diff"])
        self.assertIn("-marker-one", diff["diff"])
        self.assertEqual(before, self.paths.ledger.read_bytes())
        self.invoke("update", "demo", "--apply-third-party", code=5)
        self.invoke("update", "demo", "--apply-third-party", "--confirm-sha", old, code=5)
        self.invoke("update", "demo", "--apply-third-party", "--confirm-sha", new)
        self.assertEqual(self.binding()["resolved_commit"], new)
        skill(self.repo, body="ghp_mustneverbeprinted")
        unsafe = publish(self.repo)
        self.catalog(sha=unsafe)
        doc = self.invoke("update", "--all", code=5)
        self.assertNotIn("ghp_", json.dumps(doc))
        self.invoke("update", "demo", "--apply-third-party", "--confirm-sha", unsafe, code=5)
        self.assertEqual(self.binding()["resolved_commit"], new)
        self.invoke("revert", "--yes")

    def test_trust_and_type_cannot_change_while_installed(self):
        skill(self.repo)
        sha = publish(self.repo)
        self.install()
        before = self.paths.ledger.read_bytes()
        for change in (lambda: self.catalog(sha=sha), lambda: self.catalog("bundle")):
            change()
            self.install(code=5)
            self.invoke("update", "demo", code=5)
            self.assertEqual(before, self.paths.ledger.read_bytes())

    def test_header_policy(self):
        self.catalog("bundle")
        bundle(self.repo, HTTP + 'bearer_token_env_var = "SHUB_DEMO_CREDENTIAL"\n')
        self.dev("agy,claude", code=5)
        with patch.dict(os.environ, SHUB_DEMO_CREDENTIAL="opaque-value"):
            self.dev("codex")
            self.invoke("doctor")
        self.assertNotIn(b"opaque-value", self.paths.config("config_toml").read_bytes())
        self.assertNotIn(b"opaque-value", self.paths.ledger.read_bytes())
        self.invoke("doctor", code=8)
        self.invoke("revert", "--yes")

    def test_symlink_escape(self):
        skill(self.repo)
        outside = self.root / "elsewhere"
        marker = skill(outside)
        fs_ops.make_link(self.repo / "escape", outside)
        with self.assertRaises(HubError):
            inside(self.repo, "escape/SKILL.md")
        self.dev(code=5)
        self.assertTrue(marker.exists())
        fs_ops.drop_link(self.repo / "escape", outside)

    def test_dev_build_is_opt_in_and_doctor(self):
        self.catalog("bundle")
        bundle(self.repo)
        self.dev()
        folder = Path(self.binding()["install_dir"])
        self.assertFalse((folder / "dist").exists())
        self.invoke("doctor", code=8)
        self.dev("agy", "--build")
        self.assertFalse(folder.exists())
        self.invoke("doctor", "--mcp-smoke")
        folder = Path(self.binding()["install_dir"])
        (folder / "dist/server.py").unlink()
        self.invoke("doctor", code=8)
        self.invoke("revert", "--yes")
        self.assertTrue((self.repo / "skill-bundle.toml").is_file())
