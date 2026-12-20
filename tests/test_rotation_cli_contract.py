import datetime as dt
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _base import BIN, ProfileCase
from test_mod_cli_contract import (BIND_FIELDS, BINDINGS_FIELDS, LIMITS_REPORT_FIELDS, OK_FIELDS,
                                   ROTATION_NEXT_FIELDS, UNBIND_FIELDS)

from claude_profiles import auth, switch
from claude_profiles.config import load

ROOT_SID = "f1a3b623-f4b4-4437-bc2f-597e8cdebc69"
SUB_SID = "0b9c1a52-7d6e-4f0a-9a3c-2f5d1e8b7c44"
BINARY = BIN / "claude-profile"


def at(delta):
    t = dt.datetime.now(dt.timezone.utc) + delta
    return t.isoformat(timespec="seconds")


def parse(raw):
    return dt.datetime.fromisoformat(raw)


class RotationCliContract(ProfileCase):
    def setUp(self):
        super().setUp()
        for var in [v for v in os.environ if v.startswith("HERDR_")]:
            os.environ.pop(var)
        self.run_cli("init", "--default", "personal")
        self.run_cli("add", "work")
        self.run_cli("add", "spare")
        self.cwd = self.tmp / "project"
        self.cwd.mkdir()
        cfg = load()
        for name in ("personal", "work", "spare"):
            self.trust(switch.trust_file(cfg, name), self.cwd)
        fake = self.tmp / "fakebin"
        fake.mkdir()
        (fake / "python3").symlink_to(sys.executable)
        claude = fake / "fake-claude"
        claude.write_text("#!/bin/sh\necho '{\"loggedIn\": true, \"loginExpiresAt\": null}'\n")
        claude.chmod(0o755)
        os.environ["PATH"] = f"{self.bin}:{fake}:/usr/bin:/bin"
        os.environ[auth.CLAUDE_BIN_ENV] = str(claude)
        self.sleeper = subprocess.Popen(["sleep", "30"])
        self.addCleanup(self.sleeper.wait)
        self.addCleanup(self.sleeper.kill)

    def trust(self, claude_json, path):
        data = json.loads(claude_json.read_text()) if claude_json.exists() else {}
        for key in {str(path), os.path.realpath(path)}:
            data.setdefault("projects", {})[key] = {"hasTrustDialogAccepted": True}
        claude_json.write_text(json.dumps(data))

    def env_of(self, profile, **extra):
        env = {"HERDR_AGENT_ID": "", "HERDR_ROOT_SESSION_ID": ""}
        if profile != "personal":
            env["CLAUDE_CONFIG_DIR"] = str(self.home / f".claude-{profile}")
        env.update(extra)
        return env

    def call(self, profile, *args, code=0, **extra):
        env = self.env_of(profile, **extra)
        if profile == "personal":
            os.environ.pop("CLAUDE_CONFIG_DIR", None)
        rc, out, err = self.run_bin(BINARY, *args, "--json", env=env)
        self.assertEqual(rc, code, f"{args}: stdout={out} stderr={err}")
        lines = out.splitlines()
        self.assertEqual(len(lines), 1, out)
        data = json.loads(lines[0])
        return data

    def bind(self, profile, *names, sid=ROOT_SID):
        return self.call(profile, "bind", "--session", sid, "--pid", str(self.sleeper.pid), "--cwd", str(self.cwd),
                         *names)

    def report(self, profile, windows, sid=SUB_SID, exhausted=True, agent=None, **extra):
        args = ["limits", "report", "--session", sid]
        if agent:
            args += ["--agent", agent]
        for kind, pct, when in windows:
            args += ["--window", f"{kind}={pct}@{when}"]
        if exhausted:
            args.append("--exhausted")
        return self.call(profile, *args, **extra)

    def nxt(self, profile, sid=ROOT_SID):
        return self.call(profile, "rotation", "next", "--session", sid)

    def assertFields(self, data, fields):
        self.assertLessEqual(fields, set(data))

    def test_every_command_prints_one_json_line_with_the_contract_fields(self):
        data = self.bind("work", "personal")
        self.assertFields(data, BIND_FIELDS)
        self.assertIs(data["ok"], True)
        self.assertEqual(data["session_id"], ROOT_SID)
        self.assertEqual(data["profiles"], ["work", "personal"])
        self.assertIsInstance(data["warnings"], list)

        data = self.call("work", "bindings", "--session", ROOT_SID)
        self.assertFields(data, BINDINGS_FIELDS)
        self.assertIs(data["bound"], True)
        self.assertEqual(data["profiles"], ["work", "personal"])
        self.assertIsInstance(data["poll_seconds"], int)
        self.assertIsNone(data["resume_at"])
        self.assertIsNone(data["wait_target"])
        self.assertIsNone(data["last_target"])
        self.assertIsInstance(data["warnings"], list)

        data = self.report("work", [("five_hour", 40.0, at(dt.timedelta(hours=2)))], exhausted=False)
        self.assertFields(data, LIMITS_REPORT_FIELDS)
        self.assertEqual(data["profile"], "work")
        self.assertIs(data["blocked"], False)

        rows = self.call("work", "limits")
        self.assertIsInstance(rows, list)
        self.assertEqual({r["profile"] for r in rows}, {"personal", "work", "spare"})
        for row in rows:
            self.assertLessEqual({"profile", "blocked", "available_at"}, set(row))

        data = self.nxt("work")
        self.assertFields(data, ROTATION_NEXT_FIELDS)
        self.assertIn(data["action"], {"none", "switch", "wait", "resume"})
        self.assertIsInstance(data["reason"], str)
        self.assertIsInstance(data["current"], str)
        self.assertIsInstance(data["candidates"], list)
        for name in data["candidates"]:
            self.assertIsInstance(name, str)
        self.assertTrue(data["target"] is None or isinstance(data["target"], str))
        self.assertTrue(data["resume_at"] is None or isinstance(data["resume_at"], str))

        data = self.call("work", "rotation", "wait", "--session", ROOT_SID, "--target", "personal",
                         "--resume-at", at(dt.timedelta(hours=1)))
        self.assertEqual(set(data), OK_FIELDS)
        self.assertIs(data["ok"], True)

        data = self.call("work", "rotation", "resumed", "--session", ROOT_SID)
        self.assertEqual(set(data), OK_FIELDS)

        data = self.call("work", "unbind", "--session", ROOT_SID)
        self.assertFields(data, UNBIND_FIELDS)
        self.assertEqual(data["session_id"], ROOT_SID)

        data = self.call("work", "unbind", "--session", ROOT_SID)
        self.assertIs(data["ok"], True)
        self.assertIs(self.call("work", "bindings", "--session", ROOT_SID)["bound"], False)

    def test_bindings_without_session_is_an_array(self):
        self.bind("work", "personal")
        rows = self.call("work", "bindings")
        self.assertIsInstance(rows, list)
        self.assertEqual([r["session_id"] for r in rows], [ROOT_SID])

    def test_rotation_next_without_binding_is_none_unbound(self):
        data = self.nxt("work")
        self.assertFields(data, ROTATION_NEXT_FIELDS)
        self.assertIs(data["ok"], True)
        self.assertEqual((data["action"], data["reason"]), ("none", "unbound"))
        self.assertEqual(data["candidates"], [])

    def assertRefusal(self, data):
        self.assertIs(data["ok"], False)
        self.assertIsInstance(data["error"], str)
        self.assertTrue(data["error"])

    def test_refusals_are_json_with_exit_3(self):
        cases = [
            ("bind", "--session", ROOT_SID, "--pid", str(self.sleeper.pid), "nope", "work"),
            ("bind", "--session", ROOT_SID, "--pid", str(self.sleeper.pid), "work"),
            ("bind", "--session", ROOT_SID, "--pid", str(self.sleeper.pid), "work,personal"),
            ("bind", "--session", ROOT_SID, "--pid", "abc", "work", "personal"),
            ("bind", "work", "personal"),
            ("rotation", "wait", "--session", ROOT_SID, "--target", "personal", "--resume-at",
             at(dt.timedelta(hours=1))),
            ("rotation", "resumed", "--session", ROOT_SID),
            ("rotation", "next"),
            ("limits", "report", "--session", ROOT_SID, "--window", "five_hour"),
        ]
        for args in cases:
            with self.subTest(args=args):
                self.assertRefusal(self.call("work", *args, code=3))

    def test_wait_refuses_unknown_target_and_bad_time_when_bound(self):
        self.bind("work", "personal")
        for extra in (["--target", "nope", "--resume-at", at(dt.timedelta(hours=1))],
                      ["--target", "personal", "--resume-at", "tomorrow"]):
            with self.subTest(extra=extra):
                self.assertRefusal(self.call("work", "rotation", "wait", "--session", ROOT_SID, *extra, code=3))

    def test_unknown_config_dir_reports_profile_null_and_writes_nothing(self):
        data = self.call("work", "limits", "report", "--session", SUB_SID, "--exhausted",
                         CLAUDE_CONFIG_DIR=str(self.tmp / "elsewhere"))
        self.assertEqual(data["profile"], None)
        self.assertIs(data["blocked"], False)
        self.assertFalse((self.state / "usage").exists() and any((self.state / "usage").iterdir()))

    def test_subagent_snapshot_is_seen_by_the_root_in_another_process(self):
        self.bind("work", "personal")
        self.assertEqual((self.nxt("work")["action"], self.nxt("work")["reason"]), ("none", "ok"))

        sub = self.report("work", [("five_hour", 100.0, at(dt.timedelta(hours=2)))], sid=SUB_SID, agent="a1",
                          HERDR_AGENT_ID="a1", HERDR_ROOT_SESSION_ID="ROOT")
        self.assertIs(sub["blocked"], True)
        self.assertEqual(sub["profile"], "work")

        snap = json.loads((self.state / "usage" / "work.json").read_text())
        self.assertEqual(snap["reported_by"], {"session_id": SUB_SID, "agent_id": "a1"})

        data = self.nxt("work")
        self.assertEqual(data["action"], "switch")
        self.assertEqual(data["reason"], "blocked")
        self.assertEqual(data["current"], "work")
        self.assertEqual(data["candidates"][0], "personal")
        self.assertEqual(data["target"], "personal")

    def test_window_with_colons_in_iso_time_is_parsed(self):
        when = "2026-12-19T15:00:00+00:00"
        self.report("work", [("five_hour", 55.0, when)], exhausted=False)
        snap = json.loads((self.state / "usage" / "work.json").read_text())
        self.assertEqual(snap["windows"]["five_hour"]["percent_used"], 55.0)
        self.assertEqual(parse(snap["windows"]["five_hour"]["resets_at"]), parse(when))

    def test_all_blocked_waits_for_the_earliest_profile_then_switches(self):
        self.bind("work", "personal")
        self.report("work", [("five_hour", 100.0, at(dt.timedelta(hours=3)))])
        personal_reset = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=1)
        self.report("personal", [("five_hour", 100.0, personal_reset.isoformat(timespec="seconds"))], exhausted=False)

        data = self.nxt("work")
        self.assertEqual((data["action"], data["reason"]), ("wait", "all_blocked"))
        self.assertEqual(data["target"], "personal")
        gap = parse(data["resume_at"]) - personal_reset
        self.assertAlmostEqual(gap.total_seconds(), 60, delta=2)

        self.call("work", "rotation", "wait", "--session", ROOT_SID, "--target", data["target"],
                  "--resume-at", data["resume_at"])
        bound = self.call("work", "bindings", "--session", ROOT_SID)
        self.assertEqual(bound["wait_target"], "personal")
        self.assertEqual(parse(bound["resume_at"]), parse(data["resume_at"]))

        data = self.nxt("work")
        self.assertEqual((data["action"], data["reason"]), ("none", "waiting"))

        self.call("work", "rotation", "wait", "--session", ROOT_SID, "--target", "personal",
                  "--resume-at", at(-dt.timedelta(minutes=1)))
        self.report("personal", [("five_hour", 10.0, at(-dt.timedelta(minutes=5)))], exhausted=False)
        data = self.nxt("work")
        self.assertEqual((data["action"], data["reason"]), ("switch", "wait_over"))
        self.assertEqual(data["target"], "personal")
        self.assertEqual(data["candidates"][0], "personal")

    def test_all_blocked_with_the_current_profile_earliest_resumes(self):
        self.bind("work", "personal")
        work_reset = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=1)
        self.report("work", [("five_hour", 100.0, work_reset.isoformat(timespec="seconds"))], exhausted=False)
        self.report("personal", [("five_hour", 100.0, at(dt.timedelta(hours=3)))])

        data = self.nxt("work")
        self.assertEqual((data["action"], data["reason"]), ("wait", "all_blocked"))
        self.assertEqual(data["target"], "work")

        self.call("work", "rotation", "wait", "--session", ROOT_SID, "--target", "work",
                  "--resume-at", at(-dt.timedelta(minutes=1)))
        self.report("work", [("five_hour", 5.0, at(-dt.timedelta(minutes=5)))], exhausted=False)
        data = self.nxt("work")
        self.assertEqual((data["action"], data["reason"]), ("resume", "wait_over"))
        self.assertEqual(data["target"], "work")

        self.call("work", "rotation", "resumed", "--session", ROOT_SID)
        bound = self.call("work", "bindings", "--session", ROOT_SID)
        self.assertIsNone(bound["resume_at"])
        self.assertIsNone(bound["wait_target"])

    def test_refused_switch_in_a_bound_session_leaves_last_target_empty(self):
        self.bind("work", "personal")
        self.report("work", [("five_hour", 100.0, at(dt.timedelta(hours=2)))])
        data = self.call("work", "switch", "personal", "--session", ROOT_SID, "--pid", str(self.sleeper.pid),
                         "--continue", code=3)
        self.assertRefusal(data)
        bound = self.call("work", "bindings", "--session", ROOT_SID)
        self.assertIsNone(bound["last_target"])


if __name__ == "__main__":
    unittest.main()
