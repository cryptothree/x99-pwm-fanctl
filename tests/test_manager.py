"""Run the real Bash actions in a disposable directory with simulated systemd."""
import os
from pathlib import Path
import select
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

BASE = Path(__file__).resolve().parents[1]

HARNESS = r'''
source "$1/fanctl.sh"
base=$PWD/opt
unit=$PWD/unit
wants=$PWD/wants
bin_dir=$PWD
cli=$PWD/cli
lock_file=$PWD/manager.lock
export TMPDIR=$PWD/staging

# Use the real utility on Ubuntu and the equivalent kernel lock on macOS.
if ! command -v flock >/dev/null; then
    flock() {
        [[ $1 == -n ]] || return 2
        "$TEST_PYTHON" -IB -c '
import fcntl, sys
try:
    fcntl.flock(int(sys.argv[1]), fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    sys.exit(1)
' "$2"
    }
fi

# No privileged commands or GNU-only flags are needed on the test host.
chown() { :; }
systemd-analyze() { :; }
readlink() {
    if [[ -L $3 ]]; then command readlink "$3"; else echo "$3"; fi
}
stat() { printf '1\n'; }
mv() { command mv "$3" "$4"; }
rmdir() { command rmdir "$2"; }
install() {
    if [[ $1 == -d ]]; then mkdir -p "$8"; else cp "$3" "$4"; fi
}
run_daemon() {
    echo "$2" >>calls
    if [[ $2 == --select-fan ]]; then echo selected >"$1/config.toml"; fi
    if [[ $FAULT == race ]]; then echo active >state; fi
    [[ $FAULT != "$2" ]]
}
systemctl() {
    case "$1" in
        show)
            if [[ $FAULT == query ]]; then return 1; fi
            case "$2" in
                --property=ActiveState) cat state ;;
                --property=FragmentPath)
                    if [[ $FAULT == foreign ]]; then echo /other/fanctl.service
                    elif [[ -L $unit ]]; then echo "$base/fanctl.service"; fi ;;
                --property=Result) echo success ;;
                *) return 2 ;;
            esac
            return ;;
        *) echo "$1" >>calls ;;
    esac
    if [[ ,$FAULT, == *,"$1",* ]]; then return 1; fi
    case "$1" in
        daemon-reload) ;;
        enable|link)
            if [[ ! -L $unit ]]; then ln -s "$2" "$unit"; fi
            if [[ $1 == enable ]]; then ln -s "$2" "$wants"; fi ;;
        disable) rm -f "$unit" "$wants" ;;
        start|restart) [[ -L $unit ]] && echo active >state ;;
        stop) echo inactive >state ;;
        *) return 2 ;;
    esac
}
if [[ $2 == menu ]]; then menu; else run_action "$2"; fi
'''


class ManagerTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.app = self.root / "opt"
        self.src = self.root / "src"
        self.src.mkdir()
        self.stage = self.root / "staging"
        self.stage.mkdir()
        self.state = self.root / "state"
        self.state.write_text("inactive")
        self.calls = self.root / "calls"
        self.cfg = self.app / "config.toml"
        for name in ("fanctl.sh", "daemon.py", "config.toml"):
            shutil.copy(BASE / name, self.src)
        unit = (BASE / "fanctl.service").read_text().replace("/opt/fanctl", str(self.app))
        (self.src / "fanctl.service").write_text(unit)
        (self.src / "fanctl").write_text('#!/bin/bash\necho "$1" >>calls\n[[ $FAULT != status ]]\n')

    def action(self, name, answers="", fault="", *, failed=False, installed=False):
        self.calls.write_text("")
        run = subprocess.run(
            ["/bin/bash", "-c", HARNESS, "test", self.app if installed else self.src, name],
            cwd=self.root, env=dict(os.environ, FAULT=fault, TEST_PYTHON=sys.executable), capture_output=True,
            input=answers, text=True, timeout=10,
        )
        output = run.stdout + run.stderr
        self.assertEqual(run.returncode != 0, failed, output)
        self.assertEqual(list(self.stage.iterdir()), [])
        return output

    def test_menu_recovers_from_rejections_and_refreshes_state(self):
        output = self.action("menu", "3\n1\n1\n3\n6\n5\n4\n4\n5\n6\n9\n0\n")
        self.assertIn("Not installed", output)
        self.assertIn("Already installed", output)
        self.assertIn("Service: active | Boot: enabled", output)
        self.assertIn("Service: inactive", output)
        self.assertEqual(self.calls.read_text().splitlines(), [
            "--select-fan", "daemon-reload", "enable", "start", "status",
            "restart", "status", "stop", "--select-fan", "--check",
        ])

    def test_install_failure_does_not_report_success(self):
        for fault in ("query", "foreign", "--select-fan"):
            self.action("install", fault=fault, failed=True)
            self.assertFalse(self.app.exists())
        output = self.action("menu", "1\n0\n", "start")
        self.assertIn("Cannot start", output)
        self.assertNotIn("running in AUTO", output)
        self.assertTrue(self.cfg.is_file())
        self.action("start", fault="status", failed=True)

    def test_retry_partial_registration_and_keep_settings(self):
        for fault in ("daemon-reload", "enable"):
            with self.subTest(fault=fault):
                self.action("install", fault=fault, failed=True)
                self.assertTrue((self.root / "cli").is_symlink())
                self.assertIn("Incomplete", self.action("menu", "0\n"))
                self.assertIn("Incomplete", self.action("start", failed=True))
                self.cfg.write_text("previous")
                self.action("install", "\n", installed=True)
                self.assertEqual(self.cfg.read_text(), "previous")
                self.assertIn("--check", self.calls.read_text())
                self.assertTrue((self.root / "unit").is_symlink())
                self.assertEqual(self.state.read_text().strip(), "active")
                self.action("uninstall", "y\ny\n")

    def test_retry_does_not_replace_conflicting_files(self):
        self.action("install", fault="enable", failed=True)
        target = self.app / "daemon.py"
        target.write_text("other version")
        self.assertIn("Different file", self.action("install", failed=True))
        self.assertEqual(target.read_text(), "other version")

    def test_uninstall_excludes_concurrent_start_until_cleanup(self):
        self.action("install")
        self.action("disable")
        self.action("stop")
        # Pause at the confirmation prompt with a second manager ready to start.
        with subprocess.Popen(
            ["/bin/bash", "-c", HARNESS, "test", self.app, "uninstall"],
            cwd=self.root, env=dict(os.environ, FAULT="", TEST_PYTHON=sys.executable),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        ) as removal:
            try:
                self.assertTrue(select.select([removal.stdout], [], [], 5)[0], "No uninstall prompt")
                self.assertEqual(removal.stdout.read(9), "Uninstall")
                self.assertIn("busy", self.action("start", failed=True))
                self.assertEqual(self.state.read_text().strip(), "inactive")
                self.action("check")
                self.assertEqual(self.calls.read_text().splitlines(), ["--check"])
            finally:
                removal.communicate("n\n", timeout=5)
            self.assertEqual(removal.returncode, 0)
        self.action("start")
        self.assertEqual(self.state.read_text().strip(), "active")

    def test_auto_start_toggle_preserves_manual_control(self):
        self.action("install")
        self.action("enable", failed=True)
        self.action("disable")
        self.assertEqual(self.state.read_text().strip(), "active")
        self.action("disable", failed=True)
        self.action("stop")
        self.assertIn("Already installed", self.action("install", failed=True))
        self.action("start")
        self.action("enable")
        self.assertTrue((self.root / "wants").is_symlink())

    def test_failed_relink_restores_auto_start_and_manual_control(self):
        self.action("install")
        self.action("disable", fault="link", failed=True)
        self.assertEqual(self.calls.read_text().splitlines(), ["disable", "link", "enable"])
        self.assertTrue((self.root / "unit").is_symlink())
        self.assertTrue((self.root / "wants").is_symlink())
        self.assertEqual(self.state.read_text().strip(), "active")
        self.action("stop")
        self.action("start")

    def test_failed_rollback_warns_and_returns_to_menu(self):
        self.action("install")
        output = self.action("menu", "8\n0\n", fault="link,enable", installed=True)
        self.assertIn("WARNING: Cannot restore", output)
        self.assertNotIn("Auto start disabled.", output)
        self.assertEqual(self.state.read_text().strip(), "active")

    def test_configure_rechecks_service_before_saving(self):
        self.action("install")
        self.action("stop")
        self.cfg.write_text("previous")
        self.action("configure", fault="race", failed=True)
        self.assertEqual(self.cfg.read_text(), "previous")

    def test_uninstall_defaults_and_config_reuse(self):
        self.action("uninstall", failed=True)
        self.action("install")
        self.cfg.write_text("previous")
        for answers in ("\n", "y\nq\n", "y\n"):
            self.action("uninstall", answers)
            self.assertEqual(self.calls.read_text(), "")
        self.action("menu", "2\ny\n\n", installed=True)
        self.assertEqual(self.calls.read_text().splitlines(), ["disable", "stop", "daemon-reload"])
        self.assertEqual(list(self.app.iterdir()), [self.cfg])
        self.action("install", "\n", "--check", failed=True)
        self.assertEqual(self.cfg.read_text(), "previous")
        self.action("install", "\n")
        self.assertEqual(self.calls.read_text().splitlines()[0], "--check")
        self.assertEqual(self.cfg.read_text(), "previous")
        self.action("uninstall", "y\nn\n")
        self.action("install", "n\n")
        self.assertEqual(self.cfg.read_text(), "selected\n")

    def test_stopped_uninstall_checks_without_writing_pwm(self):
        self.action("install")
        self.action("stop")
        self.action("configure")
        self.action("uninstall", "y\nn\n")
        self.assertEqual(self.calls.read_text().splitlines(), ["disable", "--check", "daemon-reload"])
        self.assertTrue(self.cfg.exists())

    def test_stopped_uninstall_warns_on_failed_check_and_purges(self):
        self.action("install")
        self.action("stop")
        output = self.action("uninstall", "y\ny\n", "--check")
        self.assertIn("WARNING", output)
        self.assertIn("Reboot", output)
        self.assertFalse(self.app.exists())

    def test_failed_stop_or_foreign_link_blocks_removal(self):
        self.action("install")
        self.action("uninstall", "y\ny\n", "stop", failed=True)
        self.assertTrue(self.cfg.exists())
        self.assertTrue((self.root / "wants").is_symlink())
        self.assertTrue((self.root / "unit").is_symlink())
        self.action("stop", fault="foreign", failed=True)
        (self.root / "unit").unlink()
        (self.root / "unit").symlink_to(self.src / "fanctl.service")
        self.action("uninstall", "y\ny\n", failed=True)
        self.assertTrue(self.cfg.exists())
        self.assertEqual(self.calls.read_text(), "")
