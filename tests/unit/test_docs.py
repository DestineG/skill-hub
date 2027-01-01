"""The design documents in docs/ must agree with the tests and the program."""

import re
import unittest

from support import ROOT
from skill_hub.cli import parser
from skill_hub.models import LABELS

DOCS = {p.name[:2]: p.read_text("utf-8") for p in (ROOT / "docs").glob("0*.md")}
RULE = re.compile(r"^\| ([\u4e00-\u9fff]{2}-\d+) \| (.+) \|$", re.M)


class Documents(unittest.TestCase):
    def test_every_rule_names_existing_tests(self):
        rules = [name for doc in ("02", "03", "04") for name, _ in RULE.findall(DOCS[doc])]
        self.assertEqual(len(rules), len(set(rules)))
        covered = dict(RULE.findall(DOCS["05"]))
        self.assertEqual(set(rules), set(covered))
        source = "\n".join(p.read_text("utf-8") for p in (ROOT / "tests").glob("*/test_*.py"))
        existing = set(re.findall(r"def (test_\w+)\(", source))
        for rule, tests in covered.items():
            names = re.findall(r"`(\w+)`", tests)
            self.assertTrue(names, rule)
            self.assertEqual(set(names) - existing, set(), rule)

    def test_commands_and_flags_match_the_program(self):
        section = DOCS["04"].split("## 命令\n")[1].split("## 错误码")[0]
        rows = [line for line in section.splitlines() if line.startswith("| `")]
        documented = {name for row in rows for name in re.findall(r"(?:^\| |、)`([a-z]+)", row)}
        commands = parser().commands
        self.assertEqual(documented, set(commands))
        flags = {flag for command in commands.values() for action in command._actions
                 for flag in action.option_strings if flag.startswith("--") and flag != "--help"}
        self.assertEqual({f for f in flags if f"{f}" not in section}, set())

    def test_exit_codes_match_the_program(self):
        rows = re.findall(r"^\| (\d+) \| `(\w+)` \|", DOCS["04"], re.M)
        self.assertEqual({int(code): name for code, name in rows}, {0: "OK", **LABELS})

    def test_links_between_documents_resolve(self):
        for path in [*(ROOT / "docs").glob("*.md"), ROOT / "README.md", ROOT / "BOOTSTRAP.md"]:
            for target in re.findall(r"\]\(([^)#:]+)\)", path.read_text("utf-8")):
                self.assertTrue((path.parent / target).exists(), (path.name, target))


if __name__ == "__main__":
    unittest.main()
