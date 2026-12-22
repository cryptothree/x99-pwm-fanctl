# x99-pwm-fanctl

**English** | [简体中文](README.zh-CN.md)

Control a shared set of fans on Ubuntu using the temperature of the hottest NVIDIA GPU. A systemd service manages the fans. Run `fanctl` over SSH to monitor GPU temperature, power draw, utilization, and fan RPM, or to switch between automatic and manual control. No desktop, virtual environment, or pip packages required.

> **Verify the PWM polarity before starting the service.** The default matches the inverted external controller on the reference X99. Choosing the wrong polarity can slow the fans down when the GPU gets hotter, including during emergency cooling and shutdown. The installer does not test the wiring or the lowest stable speed.

## Requirements

- Ubuntu with systemd, a `sudo` group, and system Python 3.11 or later with `curses` and `tomllib`.
- An NVIDIA driver providing `libnvidia-ml.so.1`. The service reads NVML directly without launching `nvidia-smi`.
- Exactly one Linux hwmon controller named `nct6798`. Load its driver at boot. On the chosen channel `N`, both `pwmN_mode` and `pwmN_enable` must be `1` (manual PWM).
- The reference setup uses an externally powered fan controller. The motherboard's SYS_FAN header supplies PWM and receives one tachometer signal. Only `fanN_input` is monitored, so the service cannot detect each fan stopping independently. Do not run another controller that writes to `pwmN`.

## Check and install

Clone the repository into your home directory and run the installer:

```bash
cd ~
git clone https://github.com/cryptothree/x99-pwm-fanctl.git
cd x99-pwm-fanctl
sudo ./install.sh install
```

The installer reads the fan channels once and shows RPM, PWM, and any reason a channel is unavailable. Enter the channel number, press Enter for the default (initially `1`, then the saved channel), or type `q` to cancel. If the default is unavailable, you must choose an available channel explicitly. The scan does not change PWM and **cannot verify wiring or polarity**.

Next, answer `Invert PWM? (y/n)` based on how your controller responds. Press Enter to accept the displayed default (initially `y`, then the saved setting). Use `q` at either prompt to cancel without saving either selection.

| Answer | `pwm_inverted` | Faster when PWM is | PWM at 100% |
| --- | --- | --- | ---: |
| `y` (inverted) | `true` | Lower | 1 |
| `n` (normal) | `false` | Higher | 254 |

Both settings are saved together in `/opt/fanctl/config.toml`. For example, `fan_channel = 2` pairs `fan2_input` with `pwm2`. The driver receives values from 1 to 254, never 0 or 255. AUTO, manual control, and the safeguards all use the same polarity. Older configurations without `pwm_inverted` retain inverted operation.

Check the installed configuration and the reported polarity without writing PWM, then start the service:

```bash
/usr/bin/python3 -IB /opt/fanctl/daemon.py --check
sudo systemctl start fanctl
systemctl is-active fanctl
fanctl status
fanctl
```

The installer copies the runtime files to `/opt/fanctl`, registers the systemd service, and links the global command at `/usr/local/bin/fanctl`. It enables the service at boot but does not start it immediately. If run from `/opt/fanctl`, it installs in place. On first startup, check fan RPM with the GPUs idle before gradually increasing the load.

**Can I delete the clone after installation?** Yes. With the layout above, once the service reports `active` and `fanctl status` shows valid readings, you can delete `~/x99-pwm-fanctl`. Keep `/opt/fanctl`: it contains the running software, configuration, and uninstaller. If you cloned directly into `/opt/fanctl`, do not delete that checkout.

## Controls

| Key | Action |
| --- | --- |
| ↑ / ↓ | Select automatic or manual mode |
| ← / → | Adjust the manual setting from 25% to 100% in 12.5% steps |
| Enter / Esc | Send the selection or cancel an unsent change |
| PgUp / PgDn | Scroll through the GPU list |
| Q | Close the panel without changing the active mode |

The terminal must be at least 60 columns by 20 rows. Anyone can view status. Only root and members of the `sudo` group can change settings. The service processes commands on the next sample and starts in AUTO every time. Manual settings are not saved to disk. Use `fanctl status` for non-interactive output.

## Fan curve and safeguards

By default, the service samples every 2 seconds. AUTO interpolates linearly between these points. Percentages are control settings, not measured RPM as a fraction of maximum RPM.

| Hottest GPU | ≤25°C | 30°C | 35°C | ≥40°C |
| --- | ---: | ---: | ---: | ---: |
| AUTO | 25% | 50% | 75% | 100% |

The service increases speed as soon as it detects a temperature rise. To reduce speed, the temperature must stay at least 2°C below the current control reference for 15 seconds. Manual mode bypasses the curve, but the service still requests full speed at 65°C.

A missing GPU, a failed temperature reading, or a tachometer fault triggers a full-speed request. When the service stops or crashes, systemd also attempts to set full speed rather than restore BIOS control. Software cannot guarantee fan rotation if the controller is inaccessible, the wiring is incorrect, or the hardware fails.

To change the channel or PWM polarity, stop the service first, then run `sudo /usr/bin/python3 -IB /opt/fanctl/daemon.py --select-fan`. You can also edit `/opt/fanctl/config.toml` directly. Check the configuration before restarting:

```bash
/usr/bin/python3 -IB /opt/fanctl/daemon.py --check
sudo systemctl restart fanctl
journalctl -u fanctl -n 50 --no-pager
```

## Uninstall

Choose one command:

```bash
sudo /opt/fanctl/install.sh uninstall          # Keep config.toml
sudo /opt/fanctl/install.sh uninstall --purge  # Also remove config.toml
```

## Local tests

Tests use simulated sensors and temporary files. They do not require NVIDIA hardware or root access and never write to real PWM controls.

```bash
python3 -IB -m unittest discover -s tests -v
bash -n install.sh
```

## License

[MIT](LICENSE)
