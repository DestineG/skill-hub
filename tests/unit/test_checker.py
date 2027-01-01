"""`check` applies install's rules to a local folder before it is registered."""

import os
import subprocess
import unittest

from support import HTTP, MANIFEST, Sandbox, bundle, skill, write
from skill_hub.paths import resolve_command

LEAK = "ghp_" + "Ab1" * 8


def tree(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


class Check(Sandbox):
    def setUp(self):
        super().setUp()
        self.folder = self.root / "demo"

    def check(self, *flags, code=0):
        data = self.invoke("check", str(self.folder), *flags, code=code)
        return data["results"][0], [(e["check"], e["path"]) for e in data["errors"]]

    def git(self, *args):
        subprocess.run([resolve_command("git"), *args], cwd=self.folder, check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def test_check_reports_every_problem_without_changing_anything(self):
        skill(self.folder, "other")
        write(self.folder / "notes.txt", f"key = {LEAK}\n")
        write(self.folder / "skill-runtime.toml", "schema_version = 9\n")
        before = tree(self.folder)
        data = self.invoke("check", str(self.folder), code=5)
        self.assertEqual([(e["check"], e["path"]) for e in data["errors"]], [
            ("files", "notes.txt"), ("skill", "SKILL.md"), ("runtime", "skill-runtime.toml")])
        self.assertEqual(data["results"], [
            dict(name="demo", type="skill", trust="own", status="FAIL", skipped=[])])
        self.assertNotIn(LEAK, str(data))
        self.assertEqual(tree(self.folder), before)
        self.assertFalse(self.hub.exists())

    def test_check_agrees_with_install(self):
        def install(kind, code=0):
            self.catalog(kind)
            self.invoke("install", "demo", "--dev", str(self.folder), "--to", "codex", code=code)
            if not code:
                self.invoke("uninstall", "demo")

        skill(self.folder)
        self.check()
        install("skill")
        bundle(self.folder, HTTP)
        self.assertEqual(self.check()[0]["type"], "bundle")
        install("bundle")
        write(self.folder / "skill-bundle.toml", HTTP + "surprise = 1\n")
        self.assertEqual(self.check(code=2)[1], [("manifest", "skill-bundle.toml")])
        install("bundle", code=2)
        # A build is allowed only for our own source, and is never run by check.
        write(self.folder / "skill-bundle.toml", MANIFEST)
        self.check()
        self.assertFalse((self.folder / "dist").exists())
        self.check("--trust", "third_party", code=5)
        self.check("--name", "renamed", code=2)

    def test_check_looks_at_what_git_would_publish(self):
        skill(self.folder)
        for name in (".env", ".envrc", ".venv/lib/a.py", "sessions/log.txt"):
            write(self.folder / name, f"key = {LEAK}\n")
        skipped = [".env", ".envrc", ".venv", "sessions"]
        self.assertEqual(self.check()[0]["skipped"], skipped)

        self.git("init", "-q")
        write(self.folder / ".gitignore", "ignored/\n")
        write(self.folder / "ignored/a.txt", f"key = {LEAK}\n")
        self.assertEqual(self.check()[0]["skipped"], skipped)
        # Committed files are published even when their name looks local.
        self.git("add", "-f", "SKILL.md", ".env", "ignored/a.txt")
        self.assertEqual(self.check(code=5)[1], [("files", ".env"), ("files", "ignored/a.txt")])

    def test_check_rejects_links_outside_the_folder(self):
        skill(self.folder)
        write(self.root / "outside.txt", "outside\n")
        try:
            os.symlink("../outside.txt", self.folder / "escape.txt")
        except OSError:
            self.skipTest("links are not available")
        self.assertEqual(self.check(code=5)[1], [("files", ".")])

    def test_catalog_json_tells_where_a_unit_comes_from(self):
        self.catalog("skill")
        row = self.invoke("catalog")["results"][0]
        self.assertEqual(row["trust"], "own")
        self.assertEqual(row["hosts"], ["agy", "claude", "codex"])
        self.assertEqual(row["source"], dict(kind="git", url=self.repo.as_uri(), ref="main"))

    def test_check_needs_an_existing_folder(self):
        self.invoke("check", str(self.folder), code=2)


if __name__ == "__main__":
    unittest.main()
