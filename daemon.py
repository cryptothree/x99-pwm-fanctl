#!/usr/bin/python3 -IB
"""X99 / NCT6798 fan controller with configurable PWM polarity."""

import argparse
import ctypes as c
import grp
import json
import logging
import math
import os
from pathlib import Path
import re
import socket
from tempfile import NamedTemporaryFile
import time
import tomllib

CONFIG = Path(__file__).resolve().with_name("config.toml")
HWMON = Path("/sys/class/hwmon")
RUN = Path("/run/fanctl")
SOCKET = RUN / "control.sock"
LEVELS = (25, 37.5, 50, 62.5, 75, 87.5, 100)


class Utilization(c.Structure):
    _fields_ = [("gpu", c.c_uint), ("memory", c.c_uint)]


class NVML:
    """Bind the installed driver directly. Only telemetry is accessed."""

    def __init__(self):
        lib = c.CDLL("libnvidia-ml.so.1")
        uint, handle, ptr = c.c_uint, c.c_void_p, c.POINTER

        def bind(name, *types):
            func = getattr(lib, "nvml" + name)
            func.argtypes = types
            func.restype = c.c_int
            return func

        self.count = bind("DeviceGetCount_v2", ptr(uint))
        self.device = bind("DeviceGetHandleByIndex_v2", uint, ptr(handle))
        self.uuid = bind("DeviceGetUUID", handle, ptr(c.c_char), uint)
        self.name = bind("DeviceGetName", handle, ptr(c.c_char), uint)
        self.temperature = bind("DeviceGetTemperature", handle, c.c_int, ptr(uint))
        self.power = bind("DeviceGetPowerUsage", handle, ptr(uint))
        self.limit = bind("DeviceGetPowerManagementLimit", handle, ptr(uint))
        self.usage = bind("DeviceGetUtilizationRates", handle, ptr(Utilization))
        self.close = bind("Shutdown")
        self.check(bind("Init_v2"))

    @staticmethod
    def check(func, *args):
        code = func(*args)
        if code:
            raise RuntimeError(f"{func.__name__}: NVML error {code}")

    def device_count(self):
        count = c.c_uint()
        self.check(self.count, c.byref(count))
        return count.value

    def identify(self, index):
        handle = c.c_void_p()
        self.check(self.device, index, c.byref(handle))
        uuid = c.create_string_buffer(128)
        self.check(self.uuid, handle, uuid, len(uuid))
        return handle, uuid.value.decode()

    def telemetry(self, index, handle, uuid):
        name = c.create_string_buffer(128)
        self.check(self.name, handle, name, len(name))
        temp, power, limit, usage = c.c_uint(), c.c_uint(), c.c_uint(), Utilization()
        self.check(self.temperature, handle, 0, c.byref(temp))
        if not 0 < temp.value < 150:
            raise RuntimeError(f"GPU {index} invalid temperature")
        # Power and utilization are display-only; older GPUs may not report them.
        return dict(index=index, name=name.value.decode(errors="replace"),
                    uuid=uuid, temp=temp.value,
                    watts=None if self.power(handle, c.byref(power)) else power.value / 1000,
                    limit=None if self.limit(handle, c.byref(limit)) else limit.value / 1000,
                    usage=None if self.usage(handle, c.byref(usage)) else usage.gpu)


class GPUInventory:
    """Remember GPUs across service restarts, but not an explicit stop or reboot."""

    def __init__(self, directory=None, *, read_only=False):
        self.max_count = 0
        self.uuids = set()
        self.dirty = False
        self.read_only = read_only
        self.path = directory / "gpu-inventory.json" if directory else None
        if self.path and self.path.exists():
            saved = json.loads(self.path.read_text())
            self.max_count = saved["max_count"]
            self.uuids = set(saved["uuids"])
        elif directory and (directory / "gpu-uuids").exists():
            # Older daemons stored only the UUIDs.
            self.uuids = set((directory / "gpu-uuids").read_text().splitlines())
            self.max_count = len(self.uuids)

    def remember(self, count, visible=frozenset()):
        if count > self.max_count or not visible <= self.uuids:
            self.max_count = max(self.max_count, count)
            self.uuids.update(visible)
            self.dirty = True
        if self.path and self.dirty and not self.read_only:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(dict(max_count=self.max_count, uuids=sorted(self.uuids))))
            tmp.replace(self.path)
            self.dirty = False

    def read(self, nvml):
        # Save the count even if the first handle or UUID lookup fails.
        count = nvml.device_count()
        if not count:
            raise RuntimeError("No NVIDIA GPU detected")
        self.remember(count)
        devices, visible, problems = [], set(), []
        for index in range(count):
            try:
                handle, uuid = nvml.identify(index)
                if not uuid or uuid in visible:
                    raise RuntimeError(f"GPU {index} missing or duplicate UUID")
                visible.add(uuid)
                devices.append((index, handle, uuid))
            except (OSError, RuntimeError, ValueError) as error:
                problems.append(str(error) or f"GPU {index} identification failed")

        # A failed temperature read must never erase evidence of a GPU.
        self.remember(count, visible)
        if count < self.max_count or self.uuids - visible:
            problems.append("GPU missing")
        rows = []
        for index, handle, uuid in devices:
            try:
                rows.append(nvml.telemetry(index, handle, uuid))
            except (OSError, RuntimeError, ValueError) as error:
                problems.append(str(error) or f"GPU {index} telemetry failed")
        return rows, "; ".join(problems)


def fan_settings(channel, inverted):
    if type(channel) is not int or channel < 1:
        raise ValueError("fan_channel must be a positive integer")
    if type(inverted) is not bool:
        raise ValueError("pwm_inverted must be true or false")
    return {"fan_channel": channel, "pwm_inverted": inverted}


def load_config(path=CONFIG):
    with path.open("rb") as source:
        config = tomllib.load(source)
    # Earlier versions always used inverted PWM.
    fan = fan_settings(config.get("fan_channel", 1), config.get("pwm_inverted", True))
    config.update(fan)
    bounds = {"poll_seconds": (1, 3), "cooldown_seconds": (0, 120),
              "hysteresis_c": (0, 5), "emergency_c": (40, 70)}
    if config.keys() != bounds.keys() | fan.keys() | {"curve"}:
        raise ValueError("Missing or unknown config key")
    for name, (low, high) in bounds.items():
        if type(config[name]) is not int or not low <= config[name] <= high:
            raise ValueError(f"{name} must be an integer in {low}..{high}")
    points = config["curve"]
    if not isinstance(points, list) or len(points) < 2:
        raise ValueError("Need at least two curve points")
    last_temp, last_speed = -1, 0
    for temp, speed in points:
        if (not all(type(x) in (int, float) and math.isfinite(x) for x in (temp, speed))
                or not last_temp < temp <= config["emergency_c"]
                or not max(25, last_speed) <= speed <= 100):
            raise ValueError("Invalid or decreasing fan curve")
        last_temp, last_speed = temp, speed
    if last_speed != 100:
        raise ValueError("Last point must be full speed")
    return config


def save_fan_settings(path, config, settings):
    # tomllib is read-only. Preserve comments and validate the edited file before replacing it.
    text = path.read_text()
    for key, value in settings.items():
        literal = str(value).lower()
        text, count = re.subn(rf"(?m)^([ \t]*{key}[ \t]*=[ \t]*)[^#\s]+",
                              rf"\g<1>{literal}", text)
        if not count:
            text = f"{key} = {literal}\n" + text
    with NamedTemporaryFile("w", dir=path.parent, delete=False) as tmp:
        draft = Path(tmp.name)
        try:
            tmp.write(text)
            tmp.flush()
            if load_config(draft) != {**config, **settings}:
                raise ValueError("Unexpected configuration change")
            draft.chmod(path.stat().st_mode & 0o777)
            draft.replace(path)
        finally:
            draft.unlink(missing_ok=True)


def interpolate(points, temp):
    if temp <= points[0][0]:
        return points[0][1]
    for (a, low), (b, high) in zip(points, points[1:]):
        if temp == b:
            return high
        if temp < b:
            return min(high, low + (high - low) * (temp - a) / (b - a))
    return points[-1][1]


def to_pwm(level, inverted):
    if not 25 <= level <= 100:
        raise ValueError("Fan level must be in 25..100")
    # Avoid both endpoints. The NCT6775 driver can report manual PWM 255 as disabled.
    duty = 100 - level if inverted else level
    return min(254, max(1, int(255 * duty / 100)))


class Policy:
    def __init__(self, config):
        self.cfg = config
        self.mode = "auto"
        self.manual = 62.5
        self.anchor = None
        self.cool_since = None
        self.protected = False

    def command(self, data):
        previous_mode = self.mode
        if data == b"auto":
            self.mode = "auto"
        elif data in (b"1", b"2", b"3", b"4", b"5", b"6", b"7"):
            self.mode = "manual"
            self.manual = LEVELS[int(data) - 1]
        if self.mode != previous_mode:
            # Each mode has its own release threshold. Keep protection active.
            self.anchor = None
            self.cool_since = None

    def protect(self):
        self.protected = True
        self.cool_since = None
        self.anchor = None

    def cooled(self, now):
        if self.cool_since is None:
            self.cool_since = now
        return now - self.cool_since >= self.cfg["cooldown_seconds"]

    def select(self, temp, now):
        limit = self.cfg["emergency_c"]
        gap = self.cfg["hysteresis_c"]
        if temp >= limit:
            self.protect()
            return 100, "High GPU temperature"
        if self.protected:
            release = self.cfg["curve"][-1][0] if self.mode == "auto" else limit
            if temp > release - gap:
                self.cool_since = None
            elif self.cooled(now):
                self.protected = False
                self.cool_since = None
            if self.protected:
                return 100, "Safety hold"
        if self.mode == "manual":
            return self.manual, ""
        points = self.cfg["curve"]
        # Cap the reference at the last curve point. By default, the cooldown
        # timer starts at 38 C even if the GPU peaked well above 40 C.
        current = min(temp, points[-1][0])
        if self.anchor is None or current >= self.anchor:
            self.anchor = current
            self.cool_since = None
        elif current > self.anchor - gap:
            self.cool_since = None
        elif self.cooled(now):
            self.anchor = current
            self.cool_since = None
        return interpolate(points, self.anchor), ""


def controller():
    matches = []
    for device in HWMON.glob("hwmon*"):
        try:
            name = (device / "name").read_bytes().strip()
        except OSError:
            # A failed or disappearing sensor must not block fan control.
            continue
        if name == b"nct6798":
            matches.append(device.resolve())
    if len(matches) != 1:
        raise RuntimeError(f"Expected one nct6798 controller, found {len(matches)}")
    return matches[0]


class Fan:
    def __init__(self, root, channel):
        self.channel = channel
        self.pwm = root / f"pwm{channel}"
        self.tach = root / f"fan{channel}_input"

    def check_mode(self):
        if not self.pwm.is_file():
            raise RuntimeError(f"Missing {self.pwm.name}")
        for suffix in ("mode", "enable"):
            if self.pwm.with_name(f"{self.pwm.name}_{suffix}").read_text().strip() != "1":
                raise RuntimeError(f"Set {self.pwm.name} to manual PWM in BIOS first")

    def read_rpm(self):
        rpm = int(self.tach.read_text())
        if rpm <= 0:
            raise RuntimeError(f"fan{self.channel} stalled or no tachometer signal")
        return rpm

    def set_level(self, level, *, inverted):
        target = to_pwm(level, inverted)
        self.check_mode()
        try:
            if int(self.pwm.read_text()) != target:
                self.pwm.write_text(f"{target}\n")
                if int(self.pwm.read_text()) != target:
                    raise RuntimeError("PWM readback mismatch")
            return target
        except (OSError, ValueError, RuntimeError):
            # Manual PWM is already verified. Request full speed even if readback fails.
            self.pwm.write_text(f"{to_pwm(100, inverted)}\n")
            raise


def prompt_choice(prompt, choices, default):
    hint = f" [{default}]" if default in choices else ""
    while True:
        try:
            choice = input(f"{prompt}{hint} (q to cancel): ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            raise SystemExit("Fan selection cancelled") from None
        if choice == "q":
            raise SystemExit("Fan selection cancelled")
        if not choice:
            choice = default
        if choice in choices:
            return choices[choice]
        print("Choose one of: " + ", ".join(choices))


def select_fan(root, config):
    channels = sorted(int(m[1]) for p in root.glob("fan*_input")
                      if (m := re.fullmatch(r"fan([1-9]\d*)_input", p.name)))
    available = {}
    print("NCT6798 channels (read-only). Verify the channel and polarity before proceeding.")
    for channel in channels:
        fan = Fan(root, channel)
        label = f"  fan{channel}"
        try:
            label += f"  {fan.read_rpm():5d} RPM"
            label += f"  pwm{channel}={int(fan.pwm.read_text())}/255"
            fan.check_mode()
        except (OSError, RuntimeError, ValueError) as error:
            print(f"{label}  unavailable: {error}")
            continue
        print(label)
        available[str(channel)] = channel
    if not available:
        raise RuntimeError("No usable fan channel. Check RPM feedback and manual PWM mode.")
    channel = prompt_choice("Fan channel", available, str(config["fan_channel"]))
    print(f"  Inverted: lower PWM runs faster (100% = {to_pwm(100, True)})")
    print(f"  Normal:   higher PWM runs faster (100% = {to_pwm(100, False)})")
    inverted = prompt_choice("Invert PWM? (y/n)", {"y": True, "yes": True, "n": False, "no": False},
                             "y" if config["pwm_inverted"] else "n")
    return fan_settings(channel, inverted)


def notify(message):
    address = os.environ.get("NOTIFY_SOCKET")
    if address:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.sendto(message.encode(), address.replace("@", "\0", 1) if address.startswith("@") else address)


def tick(policy, nvml, inventory):
    fan = Fan(controller(), policy.cfg["fan_channel"])
    rpm, rows, problem = None, [], ""
    try:
        rows, problem = inventory.read(nvml)
    except (OSError, RuntimeError, ValueError) as error:
        problem = str(error) or "GPU scan failed"
    try:
        rpm = fan.read_rpm()
    except (OSError, RuntimeError, ValueError) as error:
        problem = (problem + "; " if problem else "") + str(error)

    temp = max((row["temp"] for row in rows), default=None)
    if problem:
        policy.protect()
        level = 100
    else:
        level, problem = policy.select(temp, time.monotonic())
    inverted = policy.cfg["pwm_inverted"]
    pwm = fan.set_level(level, inverted=inverted)
    return dict(fan_channel=fan.channel, pwm_inverted=inverted, mode=policy.mode, manual=policy.manual,
                level=level, pwm=pwm, rpm=rpm,
                temperature=temp, gpus=rows, problem=problem, interval=policy.cfg["poll_seconds"],
                sampled=time.monotonic())


def serve(config, nvml):
    policy = Policy(config)
    inventory = GPUInventory(RUN)
    previous = None
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        SOCKET.unlink(missing_ok=True)
        sock.bind(str(SOCKET))
        os.chown(SOCKET, 0, grp.getgrnam("sudo").gr_gid)
        SOCKET.chmod(0o660)
        sock.setblocking(False)
        while True:
            start = time.monotonic()
            # Limit commands per cycle so clients cannot starve sensor polling.
            for _ in range(32):
                try:
                    policy.command(sock.recv(16))
                except BlockingIOError:
                    break
            state = tick(policy, nvml, inventory)
            current = (policy.mode, policy.manual, state["problem"])
            if current != previous:
                logging.info("fan%d mode=%s level=%g%% pwm=%d %s", state["fan_channel"],
                             policy.mode, state["level"], state["pwm"], state["problem"])
            tmp = RUN / "status.tmp"
            tmp.write_text(json.dumps(state))
            tmp.replace(RUN / "status.json")
            notify("READY=1\nWATCHDOG=1" if previous is None else "WATCHDOG=1")
            previous = current
            time.sleep(max(0, start + config["poll_seconds"] - time.monotonic()))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    options = parser.add_mutually_exclusive_group()
    options.add_argument("--check", action="store_true", help="read-only hardware and config check")
    options.add_argument("--select-fan", action="store_true", help="select a fan channel and PWM polarity")
    options.add_argument("--failsafe", action="store_true", help="force verified high speed")
    args = parser.parse_args()
    inspect = args.check or args.select_fan
    active = RUN / "fan-channel"
    if not inspect:
        if os.geteuid() != 0 or os.environ.get("RUNTIME_DIRECTORY") != str(RUN):
            parser.error("Use the installed systemd service")
        if args.failsafe:
            # Stop with the channel and polarity used at startup, not the edited config.
            if active.exists():
                saved = json.loads(active.read_text())
                # Older services saved only the channel number and always inverted PWM.
                if type(saved) is int:
                    saved = fan_settings(saved, True)
                else:
                    saved = fan_settings(saved["fan_channel"], saved["pwm_inverted"])
                Fan(controller(), saved["fan_channel"]).set_level(100, inverted=saved["pwm_inverted"])
            return
    config = load_config(CONFIG)
    root = controller()
    if not inspect:
        fan = Fan(root, config["fan_channel"])
        if not fan.tach.is_file():
            raise RuntimeError(f"Missing {fan.tach.name}")
        fan.set_level(100, inverted=config["pwm_inverted"])
        active.write_text(json.dumps(fan_settings(fan.channel, config["pwm_inverted"])))
    nvml = NVML()
    try:
        if inspect:
            rows, problem = GPUInventory(RUN, read_only=True).read(nvml)
            if problem:
                raise RuntimeError(problem)
            for gpu in rows:
                print(f"GPU {gpu['index']} {gpu['name']}: {gpu['temp']} C")
            peak = max(g["temp"] for g in rows)
            if args.select_fan:
                settings = select_fan(root, config)
                save_fan_settings(CONFIG, config, settings)
                config.update(settings)
                channel = config["fan_channel"]
                print(f"Selected fan{channel} / pwm{channel}")
            else:
                fan = Fan(root, config["fan_channel"])
                fan.check_mode()
                print(f"fan{fan.channel}: {fan.read_rpm()} RPM, PWM {int(fan.pwm.read_text())}/255")
            inverted = config["pwm_inverted"]
            print(f"PWM polarity: {'inverted' if inverted else 'normal'} (100% = {to_pwm(100, inverted)})")
            print(f"Auto target: {interpolate(config['curve'], peak):g}% | PWM unchanged")
        else:
            serve(config, nvml)
    finally:
        nvml.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        main()
    except (OSError, RuntimeError, ValueError, AttributeError, TypeError) as error:
        raise SystemExit(f"fanctl: {error}") from None
