import json
import os
import re
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _base import ROOT, ProfileCase

SID = "f1a3b623-f4b4-4437-bc2f-597e8cdebc69"
HOOKS = ROOT / "plugin" / "hooks"

LIST_FIELDS = {"name", "default"}
CURRENT_FIELDS = {"name"}
SWITCH_FIELDS = {"ok", "target", "from", "transport", "subagents", "warnings", "error", "retryable"}

BIND_FIELDS = {"ok", "session_id", "profiles", "warnings"}
UNBIND_FIELDS = {"ok", "session_id"}
BINDINGS_FIELDS = {"ok", "bound", "profiles", "resume_at", "wait_target", "last_target", "poll_seconds", "warnings"}
LIMITS_REPORT_FIELDS = {"ok", "profile", "blocked"}
ROTATION_NEXT_FIELDS = {"ok", "action", "reason", "current", "candidates", "target", "resume_at"}
OK_FIELDS = {"ok"}

PROMPT_RESUME = (
    "Usage limits have reset on the {profile} profile. Continue from where you stopped; for a Herdr sub-agent "
    "that ended on an API error, run herdr-agent send <id> --prompt continue --wait --close in the background instead of wait."
)

REPLIES = {
    "BindReply": ("bindOut", BIND_FIELDS),
    "UnbindReply": ("unbindOut", UNBIND_FIELDS),
    "BindingsReply": ("bindingsOut", BINDINGS_FIELDS),
    "LimitsReportReply": ("reportOut", LIMITS_REPORT_FIELDS),
    "RotationNextReply": ("nextOut", ROTATION_NEXT_FIELDS),
    "OkReply": ("ackOut", OK_FIELDS),
}

ARGV = {
    "switchArgv": "'switch',target,'--session',sid,'--pid',pid,...(cont?['--continue']:[]),"
                  "...(auto?['--rotation']:[]),...(mode?[mode]:[]),'--json'",
    "bindArgv": "'bind','--session',sid,'--pid',pid,...names,'--json'",
    "unbindArgv": "'unbind','--session',sid,'--json'",
    "bindingsArgv": "'bindings','--session',sid,'--json'",
    "reportArgv": "'limits','report','--session',sid,...(agentId?['--agent',agentId]:[]),"
                  "...windows.flatMap(w=>['--window',w]),...(exhausted?['--exhausted']:[]),'--json'",
    "nextArgv": "'rotation','next','--session',sid,'--json'",
    "waitArgv": "'rotation','wait','--session',sid,'--target',target,'--resume-at',resumeAt,'--json'",
    "resumedArgv": "'rotation','resumed','--session',sid,'--json'",
}


def mod_source():
    files = sorted(p for p in HOOKS.glob("*.ts") if not p.name.endswith((".test.ts", ".test.tsx")))
    return "\n".join(p.read_text() for p in files)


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
        self.assertLessEqual(SWITCH_FIELDS - {"transport", "warnings", "retryable"}, set(data))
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

    def test_switch_accepts_rotation_flag(self):
        data = self.switch("nope", "--rotation", "--continue", code=3)
        self.assertIs(data["ok"], False)
        self.assertTrue(data["error"])

    def test_switch_check_refusal_carries_retryable(self):
        data = self.switch("nope", "--check", code=3)
        self.assertIs(data["ok"], False)
        self.assertTrue(data["error"])
        self.assertIsInstance(data["retryable"], bool)

    def test_switch_refusal_carries_auth_env_warnings(self):
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "sk-test"}):
            data = self.switch("nope", code=3)
        self.assertIs(data["ok"], False)
        self.assertIsInstance(data["warnings"], list)
        self.assertEqual(len(data["warnings"]), 1)
        self.assertIn("ANTHROPIC_API_KEY", data["warnings"][0])

    def test_switch_usage_error_is_json(self):
        os.environ["CLAUDE_CONFIG_DIR"] = str(self.home / ".claude-work")
        out, _ = self.run_cli("switch", "personal", "--session", SID, "--pid", "abc", "--json", code=3)
        data = json.loads(out)
        self.assertIs(data["ok"], False)
        self.assertTrue(data["error"])

    def test_mod_reads_only_declared_fields(self):
        src = mod_source()
        self.assertRegex(src, r"\bmode: '--check' \| '--checked' \| undefined\)")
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


class ModRotationContractTests(unittest.TestCase):
    def setUp(self):
        self.src = mod_source()

    def test_reply_types_declare_exactly_the_contract_fields(self):
        for type_name, (_, declared) in REPLIES.items():
            with self.subTest(type=type_name):
                match = re.search(rf"\btype {type_name} = \{{(.*?)\}}\n", self.src, re.S)
                self.assertIsNotNone(match, f"{type_name} is not declared")
                keys = set(re.findall(r"(?:^|[{;\n])\s*(\w+)\??:", match.group(1)))
                self.assertEqual(keys, declared)

    def test_mod_reads_only_declared_rotation_fields(self):
        for type_name, (var, declared) in REPLIES.items():
            with self.subTest(var=var):
                self.assertRegex(self.src, rf"\bparse<{type_name}>\(")
                fields = set(re.findall(rf"\b{var}\??\.(\w+)", self.src))
                self.assertTrue(fields, f"the mod no longer reads {var}.<field>")
                self.assertLessEqual(fields, declared)

    def test_rotation_argv_matches_the_cli(self):
        found = dict(re.findall(r"^const (\w+Argv) = \([^)]*\) => \[(.*)\]$", self.src, re.M))
        self.assertEqual(set(found), set(ARGV))
        for name, expected in ARGV.items():
            with self.subTest(argv=name):
                self.assertEqual(found[name].replace(" ", ""), expected)
                self.assertRegex(self.src, rf"\b{name}\(")

    def test_window_argument_is_kind_pct_at_iso(self):
        self.assertRegex(
            self.src,
            r"`\$\{(\w+)\.kind\}=\$\{\1\.percentUsed\}\$\{\1\.resetsAt \? `@\$\{\1\.resetsAt\}` : ''\}`")
        windows = re.search(r"const WINDOWS = \[(.*?)\]", self.src).group(1)
        self.assertEqual(set(re.findall(r"'(\w+)'", windows)), {"five_hour", "seven_day"})

    def test_prompt_resume_text(self):
        match = re.search(r"const PROMPT_RESUME =\s*'([^']*)'", self.src)
        self.assertIsNotNone(match)
        self.assertEqual(match.group(1), PROMPT_RESUME)

    def test_rotation_switches_through_run_switch_with_auto(self):
        self.assertEqual(len(re.findall(r"\['switch',", self.src)), 1)
        self.assertRegex(self.src, r"runSwitch\(\$, candidate, \{ auto: true \}\)")
        self.assertRegex(self.src, r"runSwitch\(\$, target, \{ auto: false \}\)")
        self.assertRegex(self.src, r"let cont = auto\b")


if __name__ == "__main__":
    unittest.main()
