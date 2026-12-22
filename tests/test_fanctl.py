"""No root access, NVML or sysfs required. Never use real fan controls."""
from contextlib import ExitStack
import curses
import io
import os
from pathlib import Path
import runpy
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

BASE = Path(__file__).resolve().parents[1]
daemon = runpy.run_path(str(BASE / "daemon.py"))
cli = runpy.run_path(str(BASE / "fanctl"))


def config():
    return dict(fan_channel=1, pwm_inverted=True, poll_seconds=2, cooldown_seconds=15,
                hysteresis_c=2, emergency_c=65,
                curve=[[25, 25], [30, 50], [35, 75], [40, 100]])


def config_text():
    return "".join(f"{k} = {str(v).lower()}\n" for k, v in config().items())


class PolicyTest(unittest.TestCase):
    def setUp(self):
        self.policy = daemon["Policy"](config())

    def test_config(self):
        daemon["load_config"]()
        with TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "config.toml"
            for key, value in (("fan_channel", "0"), ("fan_channel", "-1"),
                               ("fan_channel", "true"), ("fan_channel", "2.0"),
                               ("pwm_inverted", "1"), ("pwm_inverted", '"false"'),
                               ("poll_seconds", "0"), ("poll_seconds", "true"),
                               ("curve", "[[20, 100], [30, 25], [40, 100]]"),
                               ("curve", "[[20, 25], [40, 99]]"),
                               ("curve", "[[20, 25], [40, nan]]")):
                with self.subTest(key=key, value=value):
                    cfg.write_text(config_text().replace(f"{key} = {str(config()[key]).lower()}",
                                                         f"{key} = {value}"))
                    with self.assertRaises(ValueError):
                        daemon["load_config"](cfg)

    def test_auto_curve_inverted(self):
        self.assertEqual(self.policy.mode, "auto")
        for temp, level, pwm in [(20, 25, 191), (30, 50, 127), (35, 75, 63),
                                 (37, 85, 38), (40, 100, 1), (50, 100, 1)]:
            self.assertEqual(self.policy.select(temp, 0), (level, ""))
            self.assertEqual(daemon["to_pwm"](level, True), pwm)
        self.assertEqual(daemon["to_pwm"](62.5, True), 95)

    def test_pwm_direction_and_endpoints(self):
        for inverted, first, last in [(True, 191, 1), (False, 63, 254)]:
            pwm = [daemon["to_pwm"](level, inverted) for level in range(25, 101)]
            self.assertEqual((pwm[0], pwm[-1]), (first, last))
            self.assertEqual(pwm, sorted(pwm, reverse=inverted))
            self.assertTrue(all(1 <= value <= 254 for value in pwm))

    def test_fractional_curve_endpoints_are_exact(self):
        points = [[25, 25], [38.9, 100]]
        policy = daemon["Policy"]({**config(), "curve": points})
        self.assertEqual(daemon["interpolate"](points, 38.9), 100)
        for temp in (39, 50, 64):
            level, problem = policy.select(temp, 0)
            self.assertEqual((level, problem), (100, ""))
            self.assertEqual(daemon["to_pwm"](level, True), 1)
            self.assertEqual(daemon["to_pwm"](level, False), 254)

    def test_decrease_requires_continuous_cooldown(self):
        for sec, temp in [(0, 47), (1, 38), (12, 39), (13, 38), (27, 36)]:
            self.policy.command(b"auto")
            self.assertEqual(self.policy.select(temp, sec), (100, ""))
        self.assertEqual(self.policy.select(36, 28), (80, ""))
        self.assertEqual(self.policy.select(40, 29), (100, ""))

    def test_commands_manual_and_emergency(self):
        self.assertEqual(daemon["LEVELS"], cli["LEVELS"])
        for index, level in enumerate(cli["LEVELS"], start=1):
            self.policy.command(str(index).encode())
            self.assertEqual(self.policy.select(45, 0), (level, ""))
        self.policy.command(b"1")
        self.policy.command(b"90")
        self.assertEqual(self.policy.select(64, 1), (25, ""))
        self.assertEqual(self.policy.select(65, 2)[0], 100)
        self.policy.command(b"2")
        self.assertEqual(self.policy.select(64, 18)[0], 100)
        self.assertEqual(self.policy.select(63, 20)[0], 100)
        self.assertEqual(self.policy.select(60, 34)[0], 100)
        self.assertEqual(self.policy.select(60, 35), (37.5, ""))
        self.policy.command(b"auto")
        self.assertEqual(self.policy.select(41, 36), (100, ""))

    def test_mode_change_restarts_safety_hold_without_clearing_protection(self):
        for first, second, expected in [(b"1", b"auto", 50), (b"auto", b"1", 25)]:
            with self.subTest(first=first, second=second):
                policy = daemon["Policy"](config())
                policy.command(first)
                policy.select(65, 0)
                policy.select(60 if first == b"1" else 30, 2)
                policy.command(second)
                self.assertEqual(policy.select(30, 18), (100, "Safety hold"))
                policy.command(second)
                self.assertEqual(policy.select(30, 32), (100, "Safety hold"))
                self.assertEqual(policy.select(30, 33), (expected, ""))


class HardwareTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.run = Path(tmp.name)
        self.root = self.run / "hwmon7"
        self.root.mkdir()
        (self.root / "name").write_text("nct6798\n")
        self.cfg = self.run / "config.toml"
        self.cfg.write_text(config_text())
        self.add_fan(1, 12345)
        self.pwm = self.root / "pwm1"
        self.gpus = [dict(index=0, name="GPU A", temp=25, uuid="A"),
                     dict(index=1, name="GPU B", temp=41, uuid="B")]
        self.nvml = Mock()
        self.nvml.device_count.side_effect = lambda: len(self.gpus)
        self.nvml.identify.side_effect = lambda i: (i, self.gpus[i]["uuid"])
        self.nvml.telemetry.side_effect = lambda i, handle, uuid: self.gpus[i]
        self.enterContext(patch.dict(daemon["main"].__globals__, HWMON=self.run, RUN=self.run,
                                     CONFIG=self.cfg, NVML=lambda: self.nvml, serve=Mock()))
        self.inventory = daemon["GPUInventory"](self.run)
        self.policy = daemon["Policy"](config())

    def add_fan(self, channel, rpm, mode=1, enabled=1):
        for key, value in ((f"fan{channel}_input", rpm), (f"pwm{channel}", 95),
                           (f"pwm{channel}_mode", mode), (f"pwm{channel}_enable", enabled)):
            (self.root / key).write_text(f"{value}\n")

    def command(self, *args):
        with patch.object(sys, "argv", ["daemon.py", *args]), patch.object(os, "geteuid", return_value=0), \
                patch.dict(os.environ, RUNTIME_DIRECTORY=str(self.run)), patch.object(sys, "stdout", io.StringIO()) as out:
            daemon["main"]()
            return out.getvalue()

    def tick(self):
        return daemon["tick"](self.policy, self.nvml, self.inventory)

    def test_unreadable_hwmon_names_do_not_block_cooling_or_shutdown(self):
        # A directory raises OSError on read even when tests run as root.
        (self.run / "hwmon0" / "name").mkdir(parents=True)
        self.command()
        self.policy.command(b"1")
        self.assertEqual(self.tick()["pwm"], 191)
        self.gpus[0]["temp"] = 70
        self.tick()
        self.assertEqual(self.pwm.read_text(), "1\n")
        self.pwm.write_text("191\n")
        self.command("--failsafe")
        self.assertEqual(self.pwm.read_text(), "1\n")

    def test_missing_or_duplicate_controller_blocks_writes(self):
        other = self.run / "hwmon1"
        other.mkdir()
        (other / "name").write_text("nct6798\n")
        with self.assertRaisesRegex(RuntimeError, "Expected one nct6798"):
            self.tick()
        (other / "name").write_text("nvme\n")
        (self.root / "name").write_bytes(b"\xff")
        with self.assertRaisesRegex(RuntimeError, "Expected one nct6798"):
            self.tick()
        self.assertEqual(self.pwm.read_text(), "95\n")

    def test_select_fan_then_check_and_control_only_that_channel(self):
        self.add_fan(2, 4500)
        before = self.cfg.read_text().replace("fan_channel = 1", "fan_channel = 1  # external controller")
        self.cfg.write_text(before)
        with patch("builtins.input", side_effect=["2", "Y"]):
            output = self.command("--select-fan")
        self.assertIn("12345 RPM", output)
        self.assertIn("4500 RPM", output)
        self.assertEqual(self.cfg.read_text(), before.replace("fan_channel = 1", "fan_channel = 2"))
        self.assertIn("fan2: 4500 RPM", self.command("--check"))
        self.assertFalse((self.run / "gpu-inventory.json").exists())
        self.assertEqual((self.root / "pwm2").read_text(), "95\n")
        self.policy = daemon["Policy"](daemon["load_config"](self.cfg))
        state = self.tick()
        self.assertEqual((state["fan_channel"], state["rpm"]), (2, 4500))
        self.assertEqual((self.root / "pwm2").read_text(), "1\n")
        self.assertEqual(self.pwm.read_text(), "95\n")

    def test_default_and_reinstall(self):
        self.add_fan(2, 5000)
        self.cfg.write_text(config_text().replace("fan_channel = 1\npwm_inverted = true\n", ""))
        self.assertTrue(daemon["load_config"](self.cfg)["pwm_inverted"])
        with patch("builtins.input", side_effect=["", "", "2", "invalid", "no", "", ""]):
            self.assertIn("Selected fan1", self.command("--select-fan"))
            self.assertIn("pwm_inverted = true", self.cfg.read_text())
            self.command("--select-fan")
            self.assertIn("Selected fan2", self.command("--select-fan"))
            self.assertIn("pwm_inverted = false", self.cfg.read_text())
            self.assertIn("normal (100% = 254)", self.command("--check"))
        self.assertEqual((self.root / "pwm2").read_text(), "95\n")
        self.assertEqual(self.pwm.read_text(), "95\n")

    def test_cancel_polarity_does_not_save_either_choice(self):
        self.add_fan(2, 5000)
        before = self.cfg.read_bytes()
        for cancel in ("q", EOFError, KeyboardInterrupt):
            with patch("builtins.input", side_effect=["2", cancel]), self.assertRaises(SystemExit):
                self.command("--select-fan")
            self.assertEqual(self.cfg.read_bytes(), before)

    def test_invalid_candidates_do_not_trigger_fallback(self):
        self.add_fan(1, 0)
        self.add_fan(2, 4000, mode=0)
        self.add_fan(3, 4100, enabled=2)
        self.add_fan(4, 4200)
        (self.root / "pwm4").unlink()
        with self.assertRaisesRegex(RuntimeError, "No usable"):
            self.command("--select-fan")
        self.add_fan(5, 4300)
        before = self.cfg.read_text()
        with patch("builtins.input", side_effect=["", "2", "3", "4", "q"]), self.assertRaises(SystemExit):
            self.command("--select-fan")
        self.assertEqual(self.cfg.read_text(), before)
        with patch("builtins.input", side_effect=EOFError), self.assertRaises(SystemExit):
            self.command("--select-fan")

    def test_shutdown_uses_active_channel_and_polarity_even_if_config_changes(self):
        self.add_fan(2, 4000)
        with patch("builtins.input", side_effect=["2", "n"]):
            self.command("--select-fan")
        self.command()
        self.assertEqual((self.root / "pwm2").read_text(), "254\n")
        (self.root / "pwm2").write_text("127\n")
        self.cfg.write_text(config_text())
        self.command("--failsafe")
        self.assertEqual((self.root / "pwm2").read_text(), "254\n")
        self.assertEqual(self.pwm.read_text(), "95\n")

    def test_legacy_shutdown_uses_inverted_pwm(self):
        (self.run / "fan-channel").write_text("1")
        self.cfg.write_text(config_text().replace("true", "false"))
        self.command("--failsafe")
        self.assertEqual(self.pwm.read_text(), "1\n")

    def test_offline_check_never_applies_edited_polarity_or_channel(self):
        self.command()
        self.command("--failsafe")
        (self.run / "fan-channel").unlink()
        self.add_fan(2, 4500)
        for channel in ("1", "2"):
            with patch("builtins.input", side_effect=[channel, "n"]):
                self.command("--select-fan")
            with patch.object(Path, "write_text", side_effect=AssertionError):
                self.assertIn("PWM unchanged", self.command("--check"))
            self.assertEqual(self.pwm.read_text(), "1\n")
            self.assertEqual((self.root / "pwm2").read_text(), "95\n")

    def test_normal_auto_manual_and_failsafe(self):
        self.policy.cfg["pwm_inverted"] = False
        self.policy.cfg["cooldown_seconds"] = 0
        state = self.tick()
        self.assertIs(state["pwm_inverted"], False)
        self.assertEqual(self.pwm.read_text(), "254\n")
        self.gpus[1]["temp"] = 35
        self.assertEqual(self.tick()["pwm"], 191)
        self.policy.command(b"1")
        self.assertEqual(self.tick()["pwm"], 63)
        self.gpus[1]["temp"] = 65
        self.assertEqual(self.tick()["pwm"], 254)
        self.gpus[1]["temp"] = 30
        self.assertEqual(self.tick()["pwm"], 63)
        self.nvml.device_count.side_effect = RuntimeError("NVML error")
        self.assertEqual(self.tick()["pwm"], 254)
        self.assertEqual(self.pwm.read_text(), "254\n")

    def test_mode_change_blocks_writes(self):
        self.add_fan(2, 4500, enabled=2)
        self.policy.cfg["fan_channel"] = 2
        with self.assertRaisesRegex(RuntimeError, "pwm2"):
            self.tick()
        self.assertEqual((self.root / "pwm2").read_text(), "95\n")
        self.assertEqual(self.pwm.read_text(), "95\n")

    def test_hottest_and_missing_gpu(self):
        self.assertEqual(self.tick()["temperature"], 41)
        self.assertEqual(self.pwm.read_text(), "1\n")
        self.policy.command(b"1")
        self.assertEqual(self.tick()["level"], 25)
        self.gpus.pop()
        self.assertIn("GPU missing", self.tick()["problem"])
        self.assertEqual(self.pwm.read_text(), "1\n")
        self.gpus.append(dict(temp=25, uuid="B"))
        self.assertEqual(self.tick()["problem"], "Safety hold")

    def test_check_compares_saved_inventory_without_updating_it(self):
        self.tick()
        missing = self.gpus.pop()
        with self.assertRaisesRegex(RuntimeError, "GPU missing"):
            self.command("--check")
        self.gpus.extend([missing, dict(index=2, name="GPU C", uuid="C", temp=27)])
        with patch.object(Path, "write_text", side_effect=AssertionError):
            self.assertIn("GPU C", self.command("--check"))
        saved = daemon["GPUInventory"](self.run)
        self.assertEqual((saved.max_count, saved.uuids), (2, {"A", "B"}))

    def test_check_rejects_replaced_gpu_even_at_the_same_count(self):
        self.tick()
        self.gpus[0]["uuid"] = "C"
        with self.assertRaisesRegex(RuntimeError, "GPU missing"):
            self.command("--check")
        self.assertEqual(daemon["GPUInventory"](self.run).uuids, {"A", "B"})

    def test_first_temperature_failure_keeps_both_gpus_across_restart(self):
        def fail_first(index, handle, uuid):
            saved = daemon["GPUInventory"](self.run)
            self.assertEqual(saved.uuids, {"A", "B"})
            if index == 0:
                raise RuntimeError("Temperature unavailable")
            return self.gpus[index]

        self.gpus[1]["temp"] = 25
        with patch.object(self.nvml, "telemetry", side_effect=fail_first):
            state = self.tick()
        self.assertEqual(state["level"], 100)
        self.assertIn("Temperature unavailable", state["problem"])
        self.assertEqual(state["gpus"], [self.gpus[1]])

        self.inventory = daemon["GPUInventory"](self.run)
        self.policy = daemon["Policy"](config())
        self.policy.command(b"1")
        missing = self.gpus.pop(0)
        for now in (2, 18):
            with patch("time.monotonic", return_value=now):
                state = self.tick()
                self.assertIn("GPU missing", state["problem"])
                self.assertEqual(state["level"], 100)
        # Reordered devices are valid. Only healthy samples count toward cooldown.
        self.gpus.append(missing)
        for now, level in ((30, 100), (44, 100), (45, 25)):
            with patch("time.monotonic", return_value=now):
                self.assertEqual(self.tick()["level"], level)

    def test_first_uuid_failure_preserves_count_and_other_uuids(self):
        failure = RuntimeError("UUID unavailable")
        with patch.object(self.nvml, "identify", side_effect=[failure, (1, "B")]):
            state = self.tick()
        self.assertIn("UUID unavailable", state["problem"])
        self.assertEqual(state["level"], 100)
        self.inventory = daemon["GPUInventory"](self.run)
        self.assertEqual(self.inventory.max_count, 2)
        self.assertEqual(self.inventory.uuids, {"B"})
        self.gpus.pop(0)
        self.gpus[0]["temp"] = 25
        self.policy = daemon["Policy"](config())
        self.assertEqual(self.tick()["level"], 100)

    def test_changed_uuid_at_same_count_and_legacy_inventory(self):
        (self.run / "gpu-uuids").write_text("A\nC")
        self.inventory = daemon["GPUInventory"](self.run)
        self.policy.command(b"1")
        self.assertIn("GPU missing", self.tick()["problem"])
        self.assertEqual(self.pwm.read_text(), "1\n")
        saved = daemon["GPUInventory"](self.run)
        self.assertEqual(saved.uuids, {"A", "B", "C"})
        self.assertEqual(saved.max_count, 2)

    def test_empty_duplicate_and_missing_gpu_ids_trigger_protection(self):
        for ids in ([], [""], ["A", "A"]):
            with self.subTest(ids=ids):
                self.gpus = [dict(temp=25, uuid=uuid) for uuid in ids]
                state = self.tick()
                self.assertTrue(state["problem"])
                self.assertEqual(state["level"], 100)

    def test_inventory_save_failure_retries_without_forgetting_count(self):
        self.policy.command(b"1")
        with patch.object(Path, "replace", side_effect=OSError("Save failed")):
            state = self.tick()
        self.assertIn("Save failed", state["problem"])
        self.assertEqual(state["level"], 100)
        self.gpus.pop()
        self.assertIn("GPU missing", self.tick()["problem"])
        self.assertEqual(daemon["GPUInventory"](self.run).max_count, 2)
        with patch.object(Path, "replace") as replace:
            self.assertEqual(self.tick()["level"], 100)
            replace.assert_not_called()

    def test_sensor_faults(self):
        self.policy.command(b"1")
        self.nvml.device_count.side_effect = RuntimeError("NVML error")
        (self.root / "fan1_input").write_text("0")
        state = self.tick()
        self.assertIn("NVML error", state["problem"])
        self.assertIn("stalled", state["problem"])
        self.assertEqual(self.pwm.read_text(), "1\n")

    def test_unreadable_pwm_falls_back_to_full_speed(self):
        for inverted, full in [(True, 1), (False, 254)]:
            self.pwm.write_text("unavailable")
            with self.assertRaises(ValueError):
                daemon["Fan"](self.root, 1).set_level(50, inverted=inverted)
            self.assertEqual(self.pwm.read_text(), f"{full}\n")

    def test_failed_write_and_bounds(self):
        for inverted, full in [(True, 1), (False, 254)]:
            with patch.object(Path, "write_text") as write:
                with self.assertRaisesRegex(RuntimeError, "mismatch"):
                    daemon["Fan"](self.root, 1).set_level(50, inverted=inverted)
                write.assert_called_with(f"{full}\n")
            for value in (0, 24, 101, 255):
                with self.assertRaises(ValueError):
                    daemon["Fan"](self.root, 1).set_level(value, inverted=inverted)

    def test_start_outside_service_rejected_before_io(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(sys, "argv", ["daemon.py"]), \
                patch.object(sys, "stderr"), patch.object(os, "geteuid", return_value=0), \
                patch.dict(daemon["main"].__globals__, controller=Mock(side_effect=AssertionError)):
            with self.assertRaises(SystemExit):
                daemon["main"]()


class PanelTest(unittest.TestCase):
    def setUp(self):
        self.state = dict(fan_channel=2, pwm_inverted=True, mode="auto", manual=62.5, rpm=11157, pwm=95, level=62.5,
                          temperature=33, interval=2, problem="",
                          gpus=[dict(index=i, name="Tesla P100", temp=33,
                                     watts=175, limit=250, usage=80) for i in range(8)])
        self.win = Mock(encoding="utf-8")
        self.win.getmaxyx.return_value = (20, 60)

    def test_render(self):
        for height, width in ((20, 60), (24, 80), (40, 160)):
            self.win.getmaxyx.return_value = height, width
            def draw(y, x, text, *_):
                self.assertTrue(0 <= y < height)
                self.assertTrue(0 <= x <= width - len(text))

            self.win.addstr.side_effect = draw
            self.win.addnstr.side_effect = lambda y, x, text, n, *_: draw(y, x, text[:n])
            with patch.object(curses, "has_colors", return_value=False):
                cli["panel"](self.win, self.state, None, 99, "")
        self.win.refresh.assert_called()
        self.assertTrue(any("FAN 2" in c.args[2] for c in self.win.addnstr.call_args_list))
        self.assertTrue(any("INVERTED PWM" in c.args[2] for c in self.win.addnstr.call_args_list))
        self.state["pwm_inverted"] = False
        with patch.object(sys, "stdout", io.StringIO()) as out:
            cli["print_status"](self.state)
            self.assertIn("fan2: 11157 RPM", out.getvalue())
            self.assertIn("(normal)", out.getvalue())

    def test_arrows_cancel_and_confirm(self):
        send = Mock()
        keys = [curses.KEY_DOWN, curses.KEY_LEFT, 27, 10,
                curses.KEY_DOWN, curses.KEY_RIGHT, 10, ord("q")]
        self.win.getch.side_effect = keys
        with ExitStack() as stack:
            for name in ("has_colors", "curs_set", "set_escdelay"):
                stack.enter_context(patch.object(curses, name, return_value=False))
            stack.enter_context(patch.dict(cli["run"].__globals__, status=lambda: self.state, send=send))
            cli["run"](self.win)
        send.assert_called_once_with("manual", 75)


if __name__ == "__main__":
    unittest.main()
