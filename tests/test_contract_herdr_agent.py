import os
import shutil
import tempfile
import unittest
from pathlib import Path

from _base import ROOT

from claude_profiles import switch

SIBLING = ROOT.parent / "herdr-agents"
AGENT_BIN = SIBLING / "skills" / "herdr-agent" / "bin" / "herdr-agent"
FAKES = SIBLING / "tests" / "fakes"
FAKE_HERDR = FAKES / "herdr"

SCRUB_PREFIXES = ("HERDR_", "CLAUDE_", "ANTHROPIC_")
KEYS = ("switched", "skipped", "failed", "untrusted", "live")


@unittest.skipUnless(AGENT_BIN.is_file() and FAKE_HERDR.is_file(), "sibling herdr-agents checkout not found")
class HerdrAgentContractTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(os.path.realpath(tempfile.mkdtemp(prefix="cp-contract-")))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.home = self.root / "home"
        self.tmp = self.root / "tmp"
        self.state = self.root / "state"
        self.data = self.root / "data"
        for d in (self.home, self.tmp, self.state, self.data, self.root / "agents"):
            d.mkdir(parents=True)
        env = {k: v for k, v in os.environ.items() if not k.startswith(SCRUB_PREFIXES)}
        env.update(
            HOME=str(self.home),
            XDG_CONFIG_HOME=str(self.home / ".config"),
            XDG_STATE_HOME=str(self.home / ".local" / "state"),
            XDG_DATA_HOME=str(self.home / ".local" / "share"),
            XDG_CACHE_HOME=str(self.home / ".cache"),
            TMPDIR=str(self.tmp),
            HERDR_ENV="1",
            HERDR_WORKSPACE_ID="w1",
            HERDR_PANE_ID="w1:p1",
            HERDR_TAB_ID="w1:t1",
            HERDR_AGENT=str(AGENT_BIN),
            HERDR_AGENTS_STATE_DIR=str(self.state),
            HERDR_AGENTS_DATA_DIR=str(self.data),
            HERDR_AGENT_ROOT=str(self.root / "agents"),
            HERDR_CONFIG_PATH=str(self.home / ".config" / "herdr" / "config.toml"),
            FAKE_HERDR_STATE=str(self.root / "fake-herdr.json"),
            PATH=f"{FAKES}:/usr/bin:/bin",
            PYTHONDONTWRITEBYTECODE="1",
        )
        self.env = env

    def test_locator_returns_sibling_binary(self):
        self.assertEqual(switch.locate_herdr_agent(self.env), str(AGENT_BIN))
        self.assertEqual(switch.herdr_agent_for(self.env), str(AGENT_BIN))

    def test_check_with_unknown_root_has_nothing_to_block(self):
        code, data = switch.run_herdr_switch("unknown-root", "", "personal", True, env=self.env, timeout=60)
        self.assertEqual(code, 0, data)
        self.assertNotIn("error", data)
        for key in KEYS:
            self.assertEqual(data[key], [], key)

    def test_switch_with_unknown_root_switches_no_agents(self):
        code, data = switch.run_herdr_switch("unknown-root", "", "personal", False, env=self.env, timeout=60)
        self.assertEqual(code, 0, data)
        self.assertNotIn("error", data)
        for key in KEYS:
            self.assertEqual(data[key], [], key)
        self.assertEqual(len(data["switched"]), 0)

    def test_explicit_config_dir_is_accepted(self):
        target = self.root / "personal"
        target.mkdir()
        code, data = switch.run_herdr_switch("unknown-root", str(target), "personal", True, env=self.env,
                                             timeout=60)
        self.assertEqual(code, 0, data)
        self.assertEqual(sorted(k for k in data if k != "error"), sorted(KEYS))


if __name__ == "__main__":
    unittest.main()
