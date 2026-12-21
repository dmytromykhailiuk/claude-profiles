import datetime as dt
import json
import os
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from _base import ProfileCase

from claude_profiles import auth, rotation, supervisor, switch
from claude_profiles.config import ROTATION_DEFAULTS, Config

SID = "f1a3b623-f4b4-4437-bc2f-597e8cdebc69"
NOW = dt.datetime(2026, 12, 19, 12, 0, tzinfo=dt.timezone.utc)
CFG = dict(ROTATION_DEFAULTS)


def at(**delta) -> str:
    return rotation.iso(NOW + dt.timedelta(**delta))


def snap(five=None, seven=None, exhausted=None):
    windows = {}
    if five is not None:
        windows["five_hour"] = {"percent_used": five[0], "resets_at": five[1]}
    if seven is not None:
        windows["seven_day"] = {"percent_used": seven[0], "resets_at": seven[1]}
    return {"version": 1, "windows": windows, "exhausted_at": exhausted}


def binding(*profiles, **extra):
    b = rotation.new_binding(SID, list(profiles), NOW)
    b.update(extra)
    return b


class ConfigRotationTests(unittest.TestCase):
    def test_defaults_and_bad_values(self):
        self.assertEqual(Config({}).rotation, CFG)
        data = {"rotation": {"threshold_pct": 90, "poll_seconds": 0, "resume_margin_seconds": "x",
                             "error_cooldown_seconds": True}}
        cfg = Config(data)
        self.assertEqual(cfg.rotation, {**CFG, "threshold_pct": 90})
        self.assertEqual(cfg.data["rotation"], {"threshold_pct": 90, "poll_seconds": 0,
                                                "resume_margin_seconds": "x", "error_cooldown_seconds": True})
        self.assertNotIn("rotation", Config({}).data)


class AvailabilityTests(unittest.TestCase):
    def test_no_data_is_available(self):
        self.assertIsNone(rotation.available_at(None, NOW, CFG))
        self.assertFalse(rotation.is_blocked(snap(), NOW, CFG))

    def test_window_at_threshold_blocks_until_reset(self):
        self.assertEqual(rotation.available_at(snap(five=(100, at(hours=2))), NOW, CFG), NOW + dt.timedelta(hours=2))
        self.assertFalse(rotation.is_blocked(snap(five=(99.5, at(hours=2))), NOW, CFG))

    def test_seven_day_blocks_longer_than_five_hour(self):
        s = snap(five=(100, at(hours=2)), seven=(100, at(days=3)))
        self.assertEqual(rotation.available_at(s, NOW, CFG), NOW + dt.timedelta(days=3))

    def test_past_reset_means_fresh_window(self):
        self.assertFalse(rotation.is_blocked(snap(five=(100, at(minutes=-1)), seven=(100, at(hours=-3))), NOW, CFG))

    def test_rate_limit_below_threshold_is_cooldown_not_week(self):
        s = snap(five=(30, at(hours=2)), seven=(41, at(days=6)), exhausted=at(minutes=-1))
        self.assertEqual(rotation.available_at(s, NOW, CFG), NOW + dt.timedelta(seconds=900 - 60))
        self.assertFalse(rotation.is_blocked(s, NOW + dt.timedelta(seconds=841), CFG))

    def test_exhausted_without_windows_is_cooldown(self):
        s = snap(exhausted=rotation.iso(NOW))
        self.assertEqual(rotation.available_at(s, NOW, CFG), NOW + dt.timedelta(seconds=900))

    def test_exhausted_with_confirmed_window_uses_reset(self):
        s = snap(five=(100, at(hours=3)), exhausted=rotation.iso(NOW))
        self.assertEqual(rotation.available_at(s, NOW, CFG), NOW + dt.timedelta(hours=3))


class DecideTests(unittest.TestCase):
    def decide(self, b, current, snaps=None, switching=False, now=NOW):
        return rotation.decide(b, current, snaps or {}, switching, now, CFG)

    def test_unbound_and_ok(self):
        r = self.decide(None, "work")
        self.assertEqual((r["action"], r["reason"]), ("none", "unbound"))
        r = self.decide(binding("work", "personal"), "work")
        self.assertEqual((r["action"], r["reason"], r["candidates"], r["target"]), ("none", "ok", [], None))

    def test_round_robin_from_the_middle(self):
        b = binding("a", "b", "c", "d")
        r = self.decide(b, "c", {"c": snap(five=(100, at(hours=1)))})
        self.assertEqual((r["action"], r["reason"]), ("switch", "blocked"))
        self.assertEqual(r["candidates"], ["d", "a", "b"])
        self.assertEqual(r["target"], "d")
        self.assertEqual(set(r), {"ok", "action", "reason", "current", "candidates", "target", "resume_at"})

    def test_current_not_in_list_starts_from_first_available(self):
        b = binding("a", "b", "c")
        snaps = {"x": snap(exhausted=rotation.iso(NOW)), "a": snap(five=(100, at(hours=1)))}
        r = self.decide(b, "x", snaps)
        self.assertEqual((r["action"], r["candidates"], r["target"]), ("switch", ["b", "c"], "b"))
        self.assertEqual(self.decide(b, "x")["action"], "none")

    def test_skips_blocked(self):
        b = binding("a", "b", "c")
        snaps = {"a": snap(five=(100, at(hours=1))), "b": snap(seven=(100, at(days=2)))}
        r = self.decide(b, "a", snaps)
        self.assertEqual((r["candidates"], r["target"]), (["c"], "c"))

    def test_all_blocked_waits_for_other_profile(self):
        b = binding("a", "b", "c")
        snaps = {"a": snap(five=(100, at(hours=3))), "b": snap(five=(100, at(hours=1))),
                 "c": snap(five=(100, at(hours=1)), seven=(100, at(days=2)))}
        r = self.decide(b, "a", snaps)
        self.assertEqual((r["action"], r["reason"], r["candidates"]), ("wait", "all_blocked", []))
        self.assertEqual(r["target"], "b")
        self.assertEqual(r["resume_at"], at(hours=1, seconds=60))

    def test_all_blocked_waits_on_current(self):
        b = binding("a", "b")
        snaps = {"a": snap(five=(100, at(minutes=30))), "b": snap(five=(100, at(hours=4)))}
        r = self.decide(b, "a", snaps)
        self.assertEqual((r["action"], r["target"], r["resume_at"]), ("wait", "a", at(minutes=31)))

    def test_wait_then_switch_after_resume_at(self):
        b = binding("a", "b", "c", resume_at=at(minutes=5), wait_target="b")
        snaps = {"a": snap(five=(100, at(hours=1))), "b": snap(five=(100, at(minutes=4)))}
        r = self.decide(b, "a", snaps)
        self.assertEqual((r["action"], r["reason"], r["target"], r["resume_at"]),
                         ("none", "waiting", "b", at(minutes=5)))
        r = self.decide(b, "a", snaps, now=NOW + dt.timedelta(minutes=5))
        self.assertEqual((r["action"], r["reason"], r["target"]), ("switch", "wait_over", "b"))
        self.assertEqual(r["candidates"], ["b", "c"])

    def test_wait_then_resume_on_current(self):
        b = binding("a", "b", resume_at=at(minutes=5), wait_target="a")
        r = self.decide(b, "a", {"a": snap(five=(100, at(minutes=4)))}, now=NOW + dt.timedelta(minutes=6))
        self.assertEqual((r["action"], r["target"], r["candidates"]), ("resume", "a", []))

    def test_wait_target_blocked_again_after_resume_at_switches_elsewhere(self):
        b = binding("a", "b", "c", resume_at=at(minutes=-1), wait_target="b")
        snaps = {"a": snap(five=(100, at(hours=1))), "b": snap(five=(100, at(hours=2)))}
        r = self.decide(b, "a", snaps)
        self.assertEqual((r["action"], r["reason"], r["target"], r["candidates"]), ("switch", "blocked", "c", ["c"]))

    def test_wait_target_blocked_again_with_all_blocked_waits_anew(self):
        b = binding("a", "b", resume_at=at(minutes=-1), wait_target="b")
        snaps = {"a": snap(five=(100, at(hours=3))), "b": snap(five=(100, at(hours=1)))}
        r = self.decide(b, "a", snaps)
        self.assertEqual((r["action"], r["reason"], r["target"], r["resume_at"]),
                         ("wait", "all_blocked", "b", at(hours=1, seconds=60)))

    def test_resume_on_current_ignored_while_current_still_blocked(self):
        b = binding("a", "b", resume_at=at(minutes=-1), wait_target="a")
        snaps = {"a": snap(five=(100, at(hours=1))), "b": snap(five=(100, at(hours=2)))}
        r = self.decide(b, "a", snaps)
        self.assertEqual((r["action"], r["reason"], r["target"]), ("wait", "all_blocked", "a"))

    def test_resume_on_current_falls_to_switch_when_other_is_free(self):
        b = binding("a", "b", resume_at=at(minutes=-1), wait_target="a")
        r = self.decide(b, "a", {"a": snap(five=(100, at(hours=1)))})
        self.assertEqual((r["action"], r["reason"], r["target"]), ("switch", "blocked", "b"))

    def test_wait_target_outside_binding_is_ignored(self):
        b = binding("a", "b", resume_at=at(minutes=-1), wait_target="gone")
        r = self.decide(b, "a")
        self.assertEqual((r["action"], r["reason"]), ("none", "ok"))
        r = self.decide(b, "a", {"a": snap(five=(100, at(hours=1)))})
        self.assertEqual((r["action"], r["reason"], r["target"]), ("switch", "blocked", "b"))

    def test_switching_wins_over_everything_but_unbound(self):
        b = binding("a", "b", resume_at=at(minutes=-5), wait_target="b")
        r = self.decide(b, "a", {"a": snap(exhausted=rotation.iso(NOW))}, switching=True)
        self.assertEqual((r["action"], r["reason"]), ("none", "switching"))


class RotationCliCase(ProfileCase):
    def setUp(self):
        super().setUp()
        for var in [v for v in os.environ if v.startswith("HERDR_")]:
            os.environ.pop(var, None)
        for var in (supervisor.SUPERVISOR_PID_ENV, supervisor.DISABLE_DIALOG_ENV, switch.JOB_ENV):
            os.environ.pop(var, None)
        self.run_cli("init", "--default", "personal")
        self.run_cli("add", "work")
        self.run_cli("add", "spare")
        self.work = self.home / ".claude-work"
        self.sleeper = subprocess.Popen(["sleep", "30"])
        self.addCleanup(self.sleeper.wait)
        self.addCleanup(self.sleeper.kill)
        self.as_profile("work")

    def as_profile(self, name):
        if name == "personal":
            os.environ.pop("CLAUDE_CONFIG_DIR", None)
        else:
            os.environ["CLAUDE_CONFIG_DIR"] = str(self.home / f".claude-{name}")

    def cli(self, *argv, code=0):
        out, _ = self.run_cli(*argv, "--json", code=code)
        lines = out.strip().splitlines()
        self.assertEqual(len(lines), 1, out)
        data = json.loads(lines[0])
        if code == 3:
            self.assertIs(data["ok"], False)
            self.assertTrue(data["error"])
        return data

    def bind(self, *names, code=0):
        return self.cli("bind", "--session", SID, "--pid", str(self.sleeper.pid), *names, code=code)


class CliTests(RotationCliCase):
    def test_bind_puts_current_first_and_keeps_order(self):
        data = self.bind("spare", "personal", "spare")
        self.assertEqual(set(data), {"ok", "session_id", "profiles", "warnings"})
        self.assertEqual(data["profiles"], ["work", "spare", "personal"])
        stored = json.loads(rotation.binding_path(SID).read_text())
        self.assertEqual(set(stored), {"version", "session_id", "profiles", "created_at", "last_switch_at",
                                       "last_target", "resume_at", "wait_target"})
        self.assertEqual(stored["profiles"], ["work", "spare", "personal"])
        data = self.bind("personal", "work")
        self.assertEqual(data["profiles"], ["personal", "work"])

    def test_bind_validation(self):
        self.assertIn("at least two", self.bind(code=3)["error"])
        self.assertIn("at least two", self.bind("work", code=3)["error"])
        self.assertIn("comma", self.bind("work,personal", code=3)["error"])
        self.assertIn("no profile nope", self.bind("nope", code=3)["error"])
        self.assertIn("--session", self.cli("bind", "--pid", str(self.sleeper.pid), "personal", code=3)["error"])
        self.assertIn("process id", self.cli("bind", "--session", SID, "personal", code=3)["error"])
        self.assertFalse(rotation.binding_path(SID).exists())

    def test_bind_warns_about_trust_and_transport(self):
        cwd = Path(os.path.realpath(self.tmp / "project"))
        cwd.mkdir()
        data = self.bind("personal", "--cwd", str(cwd))
        self.assertTrue(any("cannot be switched" in w for w in data["warnings"]), data)
        self.assertTrue(any(f"{cwd} is not trusted in profile work" in w for w in data["warnings"]), data)
        claude_json = self.work / ".claude.json"
        trusted = json.loads(claude_json.read_text()) if claude_json.exists() else {}
        trusted.setdefault("projects", {})[str(cwd)] = {"hasTrustDialogAccepted": True}
        claude_json.write_text(json.dumps(trusted))
        os.environ[supervisor.SUPERVISOR_PID_ENV] = str(os.getpid())
        data = self.bind("personal", "--cwd", str(cwd))
        self.assertEqual(data["warnings"], [f"{cwd} is not trusted in profile personal; run personal-claude there "
                                            f"once and accept the trust dialog"])

    def test_bind_does_not_warn_about_an_inheritable_folder(self):
        parent = Path(os.path.realpath(self.tmp / "mono"))
        cwd = parent / "pkg"
        cwd.mkdir(parents=True)
        (cwd / ".mcp.json").write_text("{}")
        files = [self.home / ".claude.json", self.work / ".claude.json"]
        for claude_json in files:
            data = json.loads(claude_json.read_text()) if claude_json.exists() else {}
            data.setdefault("projects", {})[str(parent)] = {"hasTrustDialogAccepted": True}
            claude_json.write_text(json.dumps(data))
        before = [f.read_bytes() for f in files]
        os.environ[supervisor.SUPERVISOR_PID_ENV] = str(os.getpid())
        self.assertEqual(self.bind("personal", "--cwd", str(cwd))["warnings"], [])
        self.assertEqual([f.read_bytes() for f in files], before)

    def test_unbind_and_bindings(self):
        data = self.cli("bindings", "--session", SID)
        self.assertEqual(data, {"ok": True, "bound": False, "profiles": [], "resume_at": None, "wait_target": None,
                                "last_target": None, "poll_seconds": 15, "warnings": []})
        self.bind("personal")
        data = self.cli("bindings", "--session", SID)
        self.assertEqual(set(data), {"ok", "bound", "profiles", "resume_at", "wait_target", "last_target",
                                     "poll_seconds", "warnings"})
        self.assertEqual((data["bound"], data["profiles"]), (True, ["work", "personal"]))
        out, _ = self.run_cli("bindings", "--json")
        self.assertEqual([b["session_id"] for b in json.loads(out)], [SID])
        self.assertEqual(self.cli("unbind", "--session", SID), {"ok": True, "session_id": SID})
        self.assertFalse(rotation.binding_path(SID).exists())
        self.assertEqual(self.cli("unbind", "--session", SID), {"ok": True, "session_id": SID})

    def test_bindings_warns_about_a_switch_that_did_not_happen(self):
        self.bind("personal")
        b = rotation.load_binding(SID)
        b.update(last_switch_at=rotation.iso(rotation.now_utc() - dt.timedelta(minutes=20)), last_target="personal")
        rotation.save_binding(b)
        [warning] = self.cli("bindings", "--session", SID)["warnings"]
        self.assertIn("did not happen", warning)
        self.assertIn(str(switch.log_path(SID)), warning)
        self.as_profile("personal")
        self.assertEqual(self.cli("bindings", "--session", SID)["warnings"], [])

    def test_limits_report_window_with_iso_colons(self):
        data = self.cli("limits", "report", "--session", SID, "--agent", "a1",
                        "--window", "five_hour=100@2099-12-19T15:00:00+00:00", "--window", "seven_day=41")
        self.assertEqual(data, {"ok": True, "profile": "work", "blocked": True})
        stored = json.loads(rotation.usage_path("work").read_text())
        self.assertEqual(stored["windows"], {"five_hour": {"percent_used": 100.0,
                                                           "resets_at": "2099-12-19T15:00:00+00:00"},
                                             "seven_day": {"percent_used": 41.0, "resets_at": None}})
        self.assertEqual(stored["reported_by"], {"session_id": SID, "agent_id": "a1"})
        self.assertIsNone(stored["exhausted_at"])
        self.cli("limits", "report", "--session", SID, "--window", "seven_day=42@2099-12-25T00:00:00Z")
        stored = json.loads(rotation.usage_path("work").read_text())
        self.assertEqual(stored["windows"]["five_hour"]["percent_used"], 100.0)
        self.assertEqual(stored["windows"]["seven_day"], {"percent_used": 42.0,
                                                          "resets_at": "2099-12-25T00:00:00+00:00"})
        self.assertIsNone(stored["reported_by"]["agent_id"])

    def test_limits_report_refusals(self):
        for spec in ("five_hour", "hourly=5", "five_hour=x", "five_hour=10@tomorrow"):
            with self.subTest(spec=spec):
                self.cli("limits", "report", "--session", SID, "--window", spec, code=3)
        self.cli("limits", "report", "--window", "five_hour=1", code=3)
        self.assertFalse(rotation.usage_path("work").exists())

    def test_unknown_config_dir_reports_nothing(self):
        os.environ["CLAUDE_CONFIG_DIR"] = str(self.home / ".claude-stranger")
        data = self.cli("limits", "report", "--session", SID, "--window", "five_hour=100", "--exhausted")
        self.assertEqual(data, {"ok": True, "profile": None, "blocked": False})
        self.assertFalse(rotation.usage_dir().exists())

    def test_exhausted_at_is_cleared_by_a_later_report(self):
        self.cli("limits", "report", "--session", SID, "--window", "five_hour=30", "--exhausted")
        stored = json.loads(rotation.usage_path("work").read_text())
        self.assertIsNotNone(stored["exhausted_at"])
        self.assertTrue(self.cli("limits", "report", "--session", SID, "--window", "five_hour=31")["blocked"])
        self.assertIsNotNone(json.loads(rotation.usage_path("work").read_text())["exhausted_at"])
        later = rotation.now_utc() + dt.timedelta(seconds=61)
        snap_ = rotation.report("work", SID, None, {"five_hour": (32.0, None)}, False, CFG, later)
        self.assertIsNone(snap_["exhausted_at"])
        self.assertFalse(rotation.is_blocked(snap_, later, CFG))

    def test_exhausted_at_kept_while_a_window_is_at_threshold(self):
        start = rotation.now_utc()
        rotation.report("work", SID, None, {}, True, CFG, start)
        later = start + dt.timedelta(minutes=5)
        kept = rotation.report("work", SID, None, {"five_hour": (100.0, None)}, False, CFG, later)
        self.assertEqual(kept["exhausted_at"], rotation.iso(start))

    def test_limits_lists_every_profile(self):
        self.cli("limits", "report", "--session", SID, "--window", "five_hour=100@2099-12-19T15:00:00+00:00")
        out, _ = self.run_cli("limits", "--json")
        rows = {r["profile"]: r for r in json.loads(out)}
        self.assertEqual(set(rows), {"personal", "work", "spare"})
        self.assertEqual((rows["work"]["blocked"], rows["work"]["available_at"]),
                         (True, "2099-12-19T15:00:00+00:00"))
        self.assertEqual((rows["spare"]["blocked"], rows["spare"]["available_at"]), (False, None))

    def test_rotation_next_switch_wait_resume(self):
        self.assertEqual(self.cli("rotation", "next", "--session", SID)["reason"], "unbound")
        self.bind("personal", "spare")
        data = self.cli("rotation", "next", "--session", SID)
        self.assertEqual(set(data), {"ok", "action", "reason", "current", "candidates", "target", "resume_at"})
        self.assertEqual((data["action"], data["reason"], data["current"]), ("none", "ok", "work"))
        self.cli("limits", "report", "--session", SID, "--window", "five_hour=100@2099-12-19T15:00:00+00:00")
        data = self.cli("rotation", "next", "--session", SID)
        self.assertEqual((data["action"], data["candidates"], data["target"]),
                         ("switch", ["personal", "spare"], "personal"))
        for name, reset in (("personal", "2099-12-19T13:00:00+00:00"), ("spare", "2099-12-19T14:00:00+00:00")):
            self.as_profile(name)
            self.cli("limits", "report", "--session", SID, "--window", f"five_hour=100@{reset}")
        self.as_profile("work")
        data = self.cli("rotation", "next", "--session", SID)
        self.assertEqual((data["action"], data["target"], data["resume_at"]),
                         ("wait", "personal", "2099-12-19T13:01:00+00:00"))
        self.assertEqual(self.cli("rotation", "wait", "--session", SID, "--target", "personal",
                                  "--resume-at", data["resume_at"]), {"ok": True})
        self.assertEqual(self.cli("rotation", "next", "--session", SID)["reason"], "waiting")
        b = rotation.load_binding(SID)
        rotation.save_binding(dict(b, resume_at="2020-01-01T00:00:00+00:00", wait_target="work"))
        self.assertEqual(self.cli("rotation", "next", "--session", SID)["action"], "wait")
        self.cli("limits", "report", "--session", SID, "--window", "five_hour=1@2099-12-19T15:00:00+00:00")
        self.assertEqual(self.cli("rotation", "next", "--session", SID)["action"], "resume")
        self.assertEqual(self.cli("rotation", "resumed", "--session", SID), {"ok": True})
        self.assertIsNone(self.cli("bindings", "--session", SID)["resume_at"])

    def test_rotation_next_unknown_config_dir_has_no_current(self):
        self.bind("personal", "spare")
        self.cli("limits", "report", "--session", SID, "--exhausted")
        os.environ["CLAUDE_CONFIG_DIR"] = str(self.home / ".claude-work-copy")
        data = self.cli("rotation", "next", "--session", SID)
        self.assertEqual(set(data), {"ok", "action", "reason", "current", "candidates", "target", "resume_at"})
        self.assertIsNone(data["current"])
        self.assertEqual((data["action"], data["reason"]), ("none", "ok"))

    def test_rotation_next_switching_when_lock_busy(self):
        self.bind("personal")
        self.cli("limits", "report", "--session", SID, "--exhausted")
        path = switch.lock_path(SID)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"pid": os.getpid()}))
        data = self.cli("rotation", "next", "--session", SID)
        self.assertEqual((data["action"], data["reason"]), ("none", "switching"))
        path.unlink()
        self.assertEqual(self.cli("rotation", "next", "--session", SID)["action"], "switch")

    def test_rotation_refusals(self):
        self.cli("rotation", "wait", "--session", SID, "--target", "personal", "--resume-at",
                 "2099-01-01T00:00:00+00:00", code=3)
        self.cli("rotation", "resumed", "--session", SID, code=3)
        self.bind("personal")
        self.cli("rotation", "wait", "--session", SID, "--target", "personal", "--resume-at", "soon", code=3)
        self.cli("rotation", "wait", "--session", SID, "--target", "nope", "--resume-at",
                 "2099-01-01T00:00:00+00:00", code=3)
        self.cli("rotation", "next", "--session", "a/b", code=3)
        self.cli("rotation", code=3)
        self.cli("bind", "--bogus", code=3)


class SwitchRecordsBindingTests(RotationCliCase):
    def setUp(self):
        super().setUp()
        logged_in = mock.patch.object(auth, "auth_status", return_value=(True, "logged in"))
        logged_in.start()
        self.addCleanup(logged_in.stop)
        os.environ[supervisor.SUPERVISOR_PID_ENV] = str(os.getpid())
        cwd = switch.proc_cwd(self.sleeper.pid) or os.getcwd()
        claude_json = self.home / ".claude.json"
        data = json.loads(claude_json.read_text())
        data["projects"][os.path.realpath(cwd)] = {"hasTrustDialogAccepted": True}
        data["projects"][cwd] = {"hasTrustDialogAccepted": True}
        claude_json.write_text(json.dumps(data))
        self.bind("personal")
        b = rotation.load_binding(SID)
        rotation.save_binding(dict(b, resume_at="2099-01-01T00:00:00+00:00", wait_target="personal"))
        self.before = rotation.binding_path(SID).read_text()

    def switch(self, code):
        out, _ = self.run_cli("switch", "personal", "--session", SID, "--pid", str(self.sleeper.pid), "--json",
                              code=code)
        return json.loads(out)

    def test_switch_records_last_target_before_the_worker(self):
        seen = []

        def fake_worker(job, env=None):
            seen.append(rotation.load_binding(SID))
            return 4242

        with mock.patch.object(switch, "start_worker", fake_worker):
            self.assertIs(self.switch(0)["ok"], True)
        [during] = seen
        self.assertEqual((during["last_target"], during["resume_at"], during["wait_target"]),
                         ("personal", None, None))
        after = rotation.load_binding(SID)
        self.assertEqual(after["last_target"], "personal")
        self.assertIsNotNone(rotation.parse_iso(after["last_switch_at"]))

    def test_worker_refusal_reverts_the_binding(self):
        def refusing(job, env=None):
            raise switch.Refusal("cannot start the switch worker: boom", 1, job)

        with mock.patch.object(switch, "start_worker", refusing):
            data = self.switch(1)
        self.assertIn("boom", data["error"])
        self.assertEqual(rotation.binding_path(SID).read_text(), self.before)

    def test_failed_trust_write_reverts_the_binding(self):
        parent = Path(os.path.realpath(self.tmp / "mono"))
        cwd = parent / "pkg"
        cwd.mkdir(parents=True)
        (cwd / ".mcp.json").write_text("{}")
        claude_json = self.home / ".claude.json"
        data = json.loads(claude_json.read_text())
        data["projects"][str(parent)] = {"hasTrustDialogAccepted": True}
        claude_json.write_text(json.dumps(data))
        with mock.patch.object(switch, "proc_cwd", return_value=str(cwd)), \
                mock.patch.object(switch, "grant_trust", return_value=False):
            self.assertIn("cannot record trust", self.switch(3)["error"])
        self.assertEqual(rotation.binding_path(SID).read_text(), self.before)
        self.assertFalse(switch.lock_path(SID).exists())

    def _noted(self):
        return rotation.note_switch(SID, "personal")

    def test_revert_restores_the_four_fields(self):
        previous = self._noted()
        self.assertNotEqual(rotation.binding_path(SID).read_text(), self.before)
        rotation.revert_switch(SID, previous)
        self.assertEqual(rotation.binding_path(SID).read_text(), self.before)

    def test_revert_keeps_concurrent_profiles_change(self):
        previous = self._noted()
        b = rotation.load_binding(SID)
        rotation.save_binding(dict(b, profiles=["work", "spare"]))
        rotation.revert_switch(SID, previous)
        after = rotation.load_binding(SID)
        self.assertEqual(after["profiles"], ["work", "spare"])
        self.assertEqual((after["resume_at"], after["wait_target"]),
                         ("2099-01-01T00:00:00+00:00", "personal"))

    def test_revert_keeps_concurrent_wait(self):
        previous = self._noted()
        rotation.set_wait(rotation.load_binding(SID), "spare", dt.datetime(2098, 1, 1, tzinfo=dt.timezone.utc))
        rotation.revert_switch(SID, previous)
        after = rotation.load_binding(SID)
        self.assertEqual((after["wait_target"], after["resume_at"]), ("spare", "2098-01-01T00:00:00+00:00"))
        self.assertEqual(after["last_target"], "personal")

    def test_precheck_refusal_does_not_touch_the_binding(self):
        os.environ.pop(supervisor.SUPERVISOR_PID_ENV)
        with mock.patch.object(switch, "start_worker") as worker:
            self.switch(3)
        worker.assert_not_called()
        self.assertEqual(rotation.binding_path(SID).read_text(), self.before)

    def test_unbound_switch_writes_no_binding(self):
        rotation.delete_binding(SID)
        with mock.patch.object(switch, "start_worker", return_value=4242):
            self.switch(0)
        self.assertFalse(rotation.binding_path(SID).exists())


class DetectTransportTests(RotationCliCase):
    def test_detect_transport(self):
        pid = self.sleeper.pid
        self.assertIsNone(switch.detect_transport(pid, {}))
        self.assertEqual(switch.detect_transport(pid, {supervisor.SUPERVISOR_PID_ENV: str(os.getpid())}),
                         {"transport": "supervisor", "supervisor_pid": os.getpid()})
        self.assertIsNone(switch.detect_transport(pid, {supervisor.SUPERVISOR_PID_ENV: "1"}))
        fake = self.tmp / "fakebin"
        fake.mkdir()
        (fake / "herdr").write_text("#!/bin/sh\n")
        (fake / "herdr").chmod(0o755)
        env = {"HERDR_ENV": "1", "HERDR_PANE_ID": "p1", "PATH": str(fake)}
        self.assertEqual(switch.detect_transport(pid, env),
                         {"transport": "herdr-pane", "pane_id": "p1", "herdr": str(fake / "herdr")})
        self.assertIsNone(switch.detect_transport(pid, {**env, "HERDR_PANE_ID": ""}))


if __name__ == "__main__":
    unittest.main()
