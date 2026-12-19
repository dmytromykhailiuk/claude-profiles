import json
import os
import shutil
import subprocess
import sys
import unittest

from _base import ROOT, ProfileCase

FAKE_CLAUDE = """#!/bin/sh
echo "dir=${CLAUDE_CONFIG_DIR-UNSET} args=$*"
if [ -n "$FAKE_ENV_OUT" ]; then
  echo "sup=${CLAUDE_PROFILES_SUPERVISOR_PID-UNSET} ppid=$PPID dialog=${CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG-UNSET}" > "$FAKE_ENV_OUT"
  ps -o args= -p "$PPID" >> "$FAKE_ENV_OUT"
fi
exit "${FAKE_EXIT:-0}"
"""


def make_fake_claude(directory):
    fake = directory / "claude"
    fake.write_text(FAKE_CLAUDE)
    fake.chmod(0o755)


class LauncherTests(ProfileCase):
    def setUp(self):
        super().setUp()
        self.fake_dir = self.tmp / "fake"
        self.fake_dir.mkdir()
        make_fake_claude(self.fake_dir)
        py = self.tmp / "py"
        py.mkdir()
        (py / "python3").symlink_to(sys.executable)
        os.environ["PATH"] = f"{self.bin}:{self.fake_dir}:{py}:/usr/bin:/bin"
        self.run_cli("init", "--default", "personal")

    def test_profile_commands(self):
        self.run_cli("add", "work")
        rc, out, _ = self.run_bin(self.bin / "work-claude", "--resume", "abc")
        self.assertEqual((rc, out), (0, f"dir={self.home / '.claude-work'} args=--resume abc"))
        rc, out, _ = self.run_bin(self.bin / "personal-claude", "-p", "hi",
                                  env={"CLAUDE_CONFIG_DIR": str(self.home / ".claude-work")})
        self.assertEqual((rc, out), (0, "dir=UNSET args=-p hi"))

    def launch(self, path, *args, env):
        out_file = self.tmp / "env.out"
        e = dict(os.environ, FAKE_ENV_OUT=str(out_file), **env)
        p = subprocess.Popen([str(path), *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=e)
        out, err = p.communicate(timeout=30)
        info, ps_args = out_file.read_text().splitlines()
        return p, out.strip(), err, info, ps_args.strip()

    def test_exit_code_and_supervisor_env_through_launcher(self):
        self.run_cli("add", "work")
        p, out, err, info, ps_args = self.launch(self.bin / "work-claude", "--version", env={"FAKE_EXIT": "3"})
        self.assertEqual(p.returncode, 3, err)
        self.assertEqual(out, f"dir={self.home / '.claude-work'} args=--version")
        self.assertEqual(info, f"sup={p.pid} ppid={p.pid} dialog=UNSET")
        self.assertTrue(ps_args.endswith(f"{self.bin}/claude-profile run work -- --version"), ps_args)
        p, out, err, info, _ = self.launch(self.bin / "personal-claude", "--version",
                                           env={"FAKE_EXIT": "0", "CLAUDE_CONFIG_DIR": str(self.home / ".claude-work")})
        self.assertEqual(p.returncode, 0, err)
        self.assertEqual(out, "dir=UNSET args=--version")
        self.assertEqual(info, f"sup={p.pid} ppid={p.pid} dialog=UNSET")

    def test_launch_repairs_links(self):
        self.run_cli("add", "work")
        (self.home / ".claude-work" / "skills").unlink()
        rc, _, _ = self.run_bin(self.bin / "work-claude")
        self.assertEqual(rc, 0)
        self.assertTrue((self.home / ".claude-work" / "skills").is_symlink())

    def test_removed_profile_command_fails(self):
        (self.bin / "ghost-claude").symlink_to(self.bin / "claude-profile-launch")
        rc, out, err = self.run_bin(self.bin / "ghost-claude")
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("no profile ghost", err)

    def test_record_hook_through_bin_exits_zero(self):
        rc, out, err = self.run_bin(self.bin / "claude-profile", "record", "--hook", stdin="garbage")
        self.assertEqual((rc, out, err), (0, "", ""))


class InstallTests(ProfileCase):
    link_bins = False

    def setUp(self):
        super().setUp()
        self.fake_dir = self.tmp / "fake"
        self.fake_dir.mkdir()
        make_fake_claude(self.fake_dir)
        py = self.tmp / "py"
        py.mkdir()
        (py / "python3").symlink_to(sys.executable)
        self.path = f"{self.fake_dir}:{py}:/usr/bin:/bin"
        os.environ["PATH"] = self.path
        self.root = self.home / ".local" / "share" / "claude-profiles"

    def install(self, *, source=True, script=ROOT / "install.sh"):
        env = dict(os.environ)
        if source:
            env["CLAUDE_PROFILES_SOURCE"] = str(ROOT)
        return subprocess.run(["sh", str(script)], capture_output=True, text=True, env=env)

    def test_install_from_local_source(self):
        r = self.install()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue((self.root / "lib" / "claude_profiles" / "cli.py").is_file())
        self.assertFalse((self.root / ".git").exists())
        for name in ("claude-profile", "claude-profile-launch"):
            self.assertEqual(os.readlink(self.bin / name), str(self.root / "bin" / name))
        self.assertIn("is not on your PATH", r.stdout)
        self.assertIn("claude-profile init --default", r.stdout)
        self.assertIn("node is not on PATH", r.stderr)

        os.environ["PATH"] = f"{self.bin}:{self.path}"
        rc, out, err = self.run_bin(self.bin / "claude-profile", "init", "--default", "personal")
        self.assertEqual(rc, 0, err)
        rc, out, err = self.run_bin(self.bin / "claude-profile", "add", "work")
        self.assertEqual(rc, 0, err)
        rc, out, _ = self.run_bin(self.bin / "work-claude", "x")
        self.assertEqual(out, f"dir={self.home / '.claude-work'} args=x")

        plugin = self.root / "plugin"
        for rel in (".claude-plugin/plugin.json", "hooks/hooks.json", "hooks/switch-profile.ts", "types/index.d.ts"):
            self.assertEqual((plugin / rel).read_bytes(), (ROOT / "plugin" / rel).read_bytes(), rel)
        self.assertIn(f"/switch-profile plugin: {plugin}", r.stdout)
        self.assertIn("claude-profile setup --plugin", r.stdout)

        (self.root / "stale.txt").write_text("old")
        (plugin / "hooks" / "stale.ts").write_text("old")
        r = self.install()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse((self.root / "stale.txt").exists())
        self.assertFalse((plugin / "hooks" / "stale.ts").exists())
        self.assertTrue((plugin / "hooks" / "switch-profile.ts").is_file())
        rc, out, _ = self.run_bin(self.bin / "work-claude", "y", env={"FAKE_EXIT": "4"})
        self.assertEqual((rc, out), (4, f"dir={self.home / '.claude-work'} args=y"))
        self.assertEqual(sorted(p.name for p in self.root.parent.iterdir()), ["claude-profiles"])

    def test_install_detects_clone_without_env(self):
        r = self.install(source=False)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("downloading", r.stdout)
        self.assertTrue((self.bin / "claude-profile").is_symlink())

    def test_install_from_installed_copy_and_custom_bin(self):
        custom = self.tmp / "mybin"
        os.environ["CLAUDE_PROFILE_BIN_DIR"] = str(custom)
        os.environ["PATH"] = f"{custom}:{self.path}"
        self.assertEqual(self.install().returncode, 0)
        r = self.install(source=False, script=self.root / "install.sh")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("using the installed copy", r.stdout)
        self.assertNotIn("is not on your PATH", r.stdout)
        self.assertTrue((custom / "claude-profile").is_symlink())

    def test_install_records_custom_bin_dir(self):
        custom = self.tmp / "mybin2"
        os.environ["CLAUDE_PROFILE_BIN_DIR"] = str(custom)
        self.assertEqual(self.install().returncode, 0)
        cfg = json.loads((self.home / ".config" / "claude-profiles" / "config.json").read_text())
        self.assertEqual(cfg["bin_dir"], str(custom))

    def test_add_after_custom_bin_install_runs_init(self):
        custom = self.tmp / "mybin3"
        os.environ["CLAUDE_PROFILE_BIN_DIR"] = str(custom)
        os.environ["PATH"] = f"{custom}:{self.path}"
        self.assertEqual(self.install().returncode, 0)
        rc, _, err = self.run_bin(custom / "claude-profile", "add", "work")
        self.assertEqual(rc, 0, err)
        self.assertTrue((custom / "default-claude").is_symlink())
        self.assertTrue((custom / "work-claude").is_symlink())
        cfg = json.loads(self.config_file.read_text())
        self.assertEqual(cfg["default_profile"], "default")
        self.assertEqual(cfg["bin_dir"], str(custom))

    def test_install_makes_relative_bin_dir_absolute(self):
        os.environ["CLAUDE_PROFILE_BIN_DIR"] = "relbin"
        cwd = self.tmp / "cwd"
        cwd.mkdir()
        env = dict(os.environ, CLAUDE_PROFILES_SOURCE=str(ROOT))
        r = subprocess.run(["sh", str(ROOT / "install.sh")], capture_output=True, text=True, env=env, cwd=cwd)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue((cwd / "relbin" / "claude-profile").is_symlink())
        self.assertEqual(json.loads(self.config_file.read_text())["bin_dir"], str(cwd.resolve() / "relbin"))

    def test_install_with_default_bin_dir_drops_recorded_one(self):
        self.config_file.parent.mkdir(parents=True)
        self.config_file.write_text(json.dumps({"bin_dir": str(self.tmp / "old"), "x": 1}))
        self.assertEqual(self.install().returncode, 0)
        self.assertEqual(json.loads(self.config_file.read_text()), {"x": 1})

    def test_install_refuses_real_file_in_bin(self):
        (self.bin / "claude-profile").write_text("mine")
        r = self.install()
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual((self.bin / "claude-profile").read_text(), "mine")

    def test_install_rejects_bad_source(self):
        bad = self.tmp / "bad"
        bad.mkdir()
        env = dict(os.environ, CLAUDE_PROFILES_SOURCE=str(bad))
        r = subprocess.run(["sh", str(ROOT / "install.sh")], capture_output=True, text=True, env=env)
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse(self.root.exists())

    def test_piped_install_downloads_tarball(self):
        stage = self.tmp / "stage"
        shutil.copytree(ROOT, stage / "claude-profiles-main", ignore=shutil.ignore_patterns(".git", "__pycache__", "node_modules"))
        tarball = self.tmp / "main.tar.gz"
        subprocess.run(["tar", "-czf", str(tarball), "-C", str(stage), "claude-profiles-main"], check=True)
        env = dict(os.environ, CLAUDE_PROFILES_TARBALL_URL=tarball.as_uri())
        with open(ROOT / "install.sh", "rb") as f:
            r = subprocess.run(["sh"], stdin=f, capture_output=True, text=True, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("downloading", r.stdout)
        self.assertTrue((self.root / "bin" / "claude-profile").is_file())
        self.assertEqual(os.readlink(self.bin / "claude-profile"), str(self.root / "bin" / "claude-profile"))

    def test_piped_install_with_local_source(self):
        env = dict(os.environ, CLAUDE_PROFILES_SOURCE=str(ROOT))
        with open(ROOT / "install.sh", "rb") as f:
            r = subprocess.run(["sh"], stdin=f, capture_output=True, text=True, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue((self.bin / "claude-profile").is_symlink())


if __name__ == "__main__":
    unittest.main()
