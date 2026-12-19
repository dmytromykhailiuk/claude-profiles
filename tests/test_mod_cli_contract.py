import json
import os
import re
import subprocess
import unittest
from pathlib import Path

from _base import ROOT, ProfileCase

SID = "f1a3b623-f4b4-4437-bc2f-597e8cdebc69"
MOD = ROOT / "plugin" / "hooks" / "switch-profile.ts"

LIST_FIELDS = {"name", "default"}
CURRENT_FIELDS = {"name"}
SWITCH_FIELDS = {"ok", "target", "from", "transport", "subagents", "error"}


class ModContractTests(ProfileCase):
    def setUp(self):
        super().setUp()
        self.run_cli("init", "--default", "personal")
        self.run_cli("add", "work")
        self.sleeper = subprocess.Popen(["sleep", "30"])
        self.addCleanup(self.sleeper.wait)
        self.addCleanup(self.sleeper.kill)

    def switch(self, target, *extra, code):
        os.environ["CLAUDE_CONFIG_DIR"] = str(self.home / ".claude-work")
        out, _ = self.run_cli("switch", target, "--session", SID, "--pid", str(self.sleeper.pid), *extra,
                              "--json", code=code)
        lines = out.strip().splitlines()
        self.assertEqual(len(lines), 1, out)
        return json.loads(lines[0])

    def test_list_json_fields(self):
        rows = json.loads(self.run_cli("list", "--json")[0])
        self.assertIsInstance(rows, list)
        self.assertEqual({r["name"] for r in rows}, {"personal", "work"})
        for row in rows:
            self.assertLessEqual(LIST_FIELDS, set(row))
            self.assertIsInstance(row["name"], str)
            self.assertIsInstance(row["default"], bool)
        self.assertEqual([r["name"] for r in rows if r["default"]], ["personal"])

    def test_current_json_fields(self):
        os.environ["CLAUDE_CONFIG_DIR"] = str(self.home / ".claude-work")
        data = json.loads(self.run_cli("current", "--json")[0])
        self.assertLessEqual(CURRENT_FIELDS, set(data))
        self.assertEqual(data["name"], "work")

    def test_switch_refusal_shape(self):
        data = self.switch("work", code=3)
        self.assertLessEqual(SWITCH_FIELDS - {"transport"}, set(data))
        self.assertIs(data["ok"], False)
        self.assertEqual(data["target"], "work")
        self.assertEqual(data["from"], "work")
        self.assertIsInstance(data["subagents"], int)
        self.assertIsInstance(data["error"], str)
        self.assertTrue(data["error"])

    def test_switch_refusal_with_continue_flag(self):
        data = self.switch("nope", "--continue", code=3)
        self.assertIs(data["ok"], False)
        self.assertTrue(data["error"])

    def test_switch_usage_error_is_json(self):
        os.environ["CLAUDE_CONFIG_DIR"] = str(self.home / ".claude-work")
        out, _ = self.run_cli("switch", "personal", "--session", SID, "--pid", "abc", "--json", code=3)
        data = json.loads(out)
        self.assertIs(data["ok"], False)
        self.assertTrue(data["error"])

    def test_mod_reads_only_declared_fields(self):
        src = MOD.read_text()
        argv = re.search(r"const argv = \[(.*?)\]\n", src).group(1)
        self.assertEqual(
            argv.replace(" ", ""),
            "'switch',target,'--session',sid,'--pid',pid,...(cont?['--continue']:[]),'--json'")
        used = {
            "result": (set(re.findall(r"\bresult\.(\w+)", src)), SWITCH_FIELDS),
            "current": (set(re.findall(r"\bcurrent\.(\w+)", src)), CURRENT_FIELDS),
            "p": (set(re.findall(r"\bp\.(\w+)", src)), LIST_FIELDS),
        }
        for var, (fields, declared) in used.items():
            with self.subTest(var=var):
                self.assertTrue(fields, f"the mod no longer reads {var}.<field>")
                self.assertLessEqual(fields, declared)
        for name in SWITCH_FIELDS | CURRENT_FIELDS | LIST_FIELDS:
            with self.subTest(name=name):
                self.assertRegex(src, rf"\b{name}\b")


if __name__ == "__main__":
    unittest.main()
