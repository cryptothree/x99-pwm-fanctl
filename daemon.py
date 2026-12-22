#!/usr/bin/python3 -IB
"""X99 / NCT6798 fan1 controller. The external PWM controller is inverted."""

import argparse
import ctypes as c
import grp
import json
import logging
import math
import os
from pathlib import Path
import socket
import time
import tomllib

CONFIG = Path(__file__).resolve().with_name("config.toml")
RUN = Path("/run/fanctl")
SOCKET = RUN / "control.sock"
FULL_PWM = 1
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

    def read(self):
        count = c.c_uint()
        self.check(self.count, c.byref(count))
        if not count.value:
            raise RuntimeError("No NVIDIA GPU detected")
        rows = []
        for i in range(count.value):
            handle = c.c_void_p()
            self.check(self.device, i, c.byref(handle))
            uuid, name = c.create_string_buffer(128), c.create_string_buffer(128)
            self.check(self.uuid, handle, uuid, len(uuid))
            self.check(self.name, handle, name, len(name))
            temp, power, limit, usage = c.c_uint(), c.c_uint(), c.c_uint(), Utilization()
            self.check(self.temperature, handle, 0, c.byref(temp))
            if not 0 < temp.value < 150:
                raise RuntimeError(f"GPU {i} invalid temperature")
            # Power and utilization are display-only; older GPUs may not report them.
            rows.append(dict(index=i, name=name.value.decode(errors="replace"),
                             uuid=uuid.value.decode(), temp=temp.value,
                             watts=None if self.power(handle, c.byref(power)) else power.value / 1000,
                             limit=None if self.limit(handle, c.byref(limit)) else limit.value / 1000,
                             usage=None if self.usage(handle, c.byref(usage)) else usage.gpu))
        return rows


def load_config(path=CONFIG):
    with path.open("rb") as source:
        config = tomllib.load(source)
    bounds = {"poll_seconds": (1, 3), "cooldown_seconds": (0, 120),
              "hysteresis_c": (0, 5), "emergency_c": (40, 70)}
    if config.keys() != bounds.keys() | {"curve"}:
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


def interpolate(points, temp):
    if temp <= points[0][0]:
        return points[0][1]
    for (a, low), (b, high) in zip(points, points[1:]):
        if temp <= b:
            return low + (high - low) * (temp - a) / (b - a)
    return 100


def to_pwm(level):
    # Verified on this external controller: PWM 1 is full speed, 95 is the 62.5% setting.
    return max(FULL_PWM, int(255 * (100 - level) / 100))


class Policy:
    def __init__(self, config):
        self.cfg = config
        self.mode = "auto"
        self.manual = 62.5
        self.anchor = None
        self.cool_since = None
        self.protected = False

    def command(self, data):
        if data == b"auto" and self.mode != "auto":
            self.mode = "auto"
            self.anchor = None
            if not self.protected:
                self.cool_since = None
        elif data in (b"1", b"2", b"3", b"4", b"5", b"6", b"7"):
            self.mode = "manual"
            self.manual = LEVELS[int(data) - 1]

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
    matches = [p.parent.resolve() for p in Path("/sys/class/hwmon").glob("hwmon*/name")
               if p.read_text().strip() == "nct6798"]
    if len(matches) != 1:
        raise RuntimeError("Expected one nct6798 controller")
    root = matches[0]
    if any((root / key).read_text().strip() != "1" for key in ("pwm1_mode", "pwm1_enable")):
        raise RuntimeError("Set SYS_FAN to manual PWM in BIOS first")
    return root


def set_pwm(root, target):
    if not FULL_PWM <= target <= to_pwm(25):
        raise ValueError("Invalid PWM")
    path = root / "pwm1"
    try:
        if int(path.read_text()) == target:
            return
        path.write_text(f"{target}\n")
        if int(path.read_text()) != target:
            raise RuntimeError("PWM readback mismatch")
    except (OSError, ValueError, RuntimeError):
        # Manual PWM is already verified. Request full speed even if readback fails.
        path.write_text(f"{FULL_PWM}\n")
        raise


def read_rpm(root):
    rpm = int((root / "fan1_input").read_text())
    if rpm <= 0:
        raise RuntimeError("Fan1 stalled or no tachometer signal")
    return rpm


def notify(message):
    address = os.environ.get("NOTIFY_SOCKET")
    if address:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.sendto(message.encode(), address.replace("@", "\0", 1) if address.startswith("@") else address)


def tick(policy, nvml, expected):
    root = controller()
    rpm, rows, problem = None, [], ""
    try:
        rows = nvml.read()
        visible = {row["uuid"] for row in rows}
        if not visible or not all(visible) or len(visible) != len(rows) or expected - visible:
            raise RuntimeError("GPU missing or unidentified")
        expected.update(visible)
    except (OSError, RuntimeError, ValueError) as error:
        problem = str(error)
    try:
        rpm = read_rpm(root)
    except (OSError, RuntimeError, ValueError) as error:
        problem = (problem + "; " if problem else "") + str(error)

    temp = max((row["temp"] for row in rows), default=None)
    if problem:
        policy.protect()
        level = 100
    else:
        level, problem = policy.select(temp, time.monotonic())
    pwm = to_pwm(level)
    set_pwm(root, pwm)
    return dict(mode=policy.mode, manual=policy.manual, level=level, pwm=pwm, rpm=rpm,
                temperature=temp, gpus=rows, problem=problem, interval=policy.cfg["poll_seconds"],
                sampled=time.monotonic())


def serve(config, nvml):
    policy = Policy(config)
    # Keep GPU IDs across service restarts, but rediscover after a stop or reboot.
    inventory = RUN / "gpu-uuids"
    expected = set(inventory.read_text().splitlines()) if inventory.exists() else set()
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
            count = len(expected)
            state = tick(policy, nvml, expected)
            if len(expected) != count:
                tmp = RUN / "gpu-uuids.tmp"
                tmp.write_text("\n".join(sorted(expected)))
                tmp.replace(inventory)
            current = (policy.mode, policy.manual, state["problem"])
            if current != previous:
                logging.info("mode=%s level=%g%% pwm=%d %s", policy.mode, state["level"],
                             state["pwm"], state["problem"])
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
    options.add_argument("--failsafe", action="store_true", help="force verified high speed")
    args = parser.parse_args()
    if not args.check:
        if os.geteuid() != 0 or os.environ.get("RUNTIME_DIRECTORY") != str(RUN):
            parser.error("Use the installed systemd service")
        set_pwm(controller(), FULL_PWM)
        if args.failsafe:
            return
    config = load_config()
    nvml = NVML()
    try:
        if args.check:
            root = controller()
            rows = nvml.read()
            for gpu in rows:
                print(f"GPU {gpu['index']} {gpu['name']}: {gpu['temp']} C")
            peak = max(g["temp"] for g in rows)
            print(f"fan1: {read_rpm(root)} RPM, PWM {(root / 'pwm1').read_text().strip()}/255")
            print(f"Auto target: {interpolate(config['curve'], peak):g}% | read-only, no change")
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
