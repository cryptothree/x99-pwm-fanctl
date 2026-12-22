# x99-pwm-fanctl

**English** | [简体中文](README.zh-CN.md)

Control a shared set of GPU cooling fans on Ubuntu. The systemd service runs without a login. Open `fanctl` over SSH to monitor NVIDIA GPU temperatures, power draw, utilization, and fan RPM. No desktop, virtual environment, or pip packages required.

## Control modes

- **AUTO (default):** Follows a configurable temperature curve using the hottest GPU. With the default settings, the fans reach the highest setting at 40°C.
- **MANUAL:** Holds a fixed setting from 25% to 100% in 12.5% steps. Closing the panel or disconnecting SSH leaves it in effect. Overheating or sensor faults override it. Restarting the service returns to AUTO.

**Both modes support normal and inverted PWM.** Polarity determines how the control signal affects speed, not which way the fan spins.

| PWM polarity | `pwm_inverted` | Faster when PWM is | PWM at the 100% setting |
| --- | --- | --- | ---: |
| Normal | `false` | Higher | 254 |
| Inverted (default) | `true` | Lower | 1 |

> **Verify polarity before starting the service.** The default matches the inverted external controller on the reference X99. Choosing the wrong polarity can slow the fans down when cooling is needed most, including during emergency cooling and shutdown.

## Requirements

- Ubuntu with systemd, a `sudo` group, and system Python 3.11 or later with `curses` and `tomllib`.
- An NVIDIA driver providing `libnvidia-ml.so.1`. The service reads NVML directly without launching `nvidia-smi`.
- Exactly one Linux hwmon controller named `nct6798`. Load its driver at boot. On the chosen channel `N`, both `pwmN_mode` and `pwmN_enable` must be `1` (manual PWM).
- The reference setup uses an externally powered fan controller. The motherboard's SYS_FAN header supplies PWM and receives one tachometer signal. Only `fanN_input` is monitored, so the service cannot detect each fan stopping independently. Do not run another controller that writes to `pwmN`.

## BIOS setup and boot behavior

1. In the BIOS, select the connected SYS_FAN header and set it to **manual PWM**. Disable the BIOS fan curve for that header. This lets the Ubuntu service control the output, even in AUTO.
2. For cooling before Ubuntu starts, choose the fixed setting that produces the **highest verified fan RPM** while keeping manual PWM enabled. Check the tachometer. Do not blindly select 100% duty: an inverted controller runs faster at lower PWM values.
3. After installation, systemd starts `fanctl` at boot. The service first requests maximum speed, then takes over in AUTO using GPU temperatures. No SSH session is required.

If the channel is unavailable in the installer, check that `pwmN_mode` and `pwmN_enable` are both `1`. The [Linux NCT6775 driver](https://github.com/torvalds/linux/blob/v6.8/drivers/hwmon/nct6775-core.c#L830-L835) can report `pwmN_enable=0` at PWM 255. In that case, use the highest verified speed that still leaves the channel in manual PWM mode.

## Check and install

If the service is already running, stop it with `sudo systemctl stop fanctl` before reinstalling. The installer will not stop it for you. It checks the service state before prompting and again before installation. Cancelling either prompt leaves the installation directory untouched.

Clone the repository into your home directory and run the installer:

```bash
cd ~
git clone https://github.com/cryptothree/x99-pwm-fanctl.git
cd x99-pwm-fanctl
sudo ./install.sh install
```

The installer reads the fan channels once and shows RPM, PWM, and any reason a channel is unavailable. Enter the channel number, press Enter for the default (initially `1`, then the saved channel), or type `q` to cancel. If the default is unavailable, you must choose an available channel explicitly. The scan does not change PWM and **cannot verify wiring or polarity**.

At `Invert PWM? (y/n)`, enter `y` for inverted PWM or `n` for normal PWM. Press Enter to accept the displayed default (initially `y`, then the saved setting). Use `q` at either prompt to cancel without saving either selection.

Both settings are saved together in `/opt/fanctl/config.toml`. For example, `fan_channel = 2` pairs `fan2_input` with `pwm2`. The driver receives values from 1 to 254, never 0 or 255. AUTO, manual control, and the safeguards all use the same polarity. Older configurations without `pwm_inverted` retain inverted operation.

The installer enables automatic startup on future boots but does not start the service immediately. Run the read-only check before starting it for the first time:

```bash
/usr/bin/python3 -IB /opt/fanctl/daemon.py --check
```

Confirm that the reported channel and polarity match your hardware. Start the service with the GPUs idle and verify that the fans spin reliably at the lowest configured setting before increasing the load:

```bash
sudo systemctl start fanctl
systemctl is-active fanctl
fanctl status
fanctl
```

The installer copies the runtime files to `/opt/fanctl` and links the global command at `/usr/local/bin/fanctl`. If run from `/opt/fanctl`, it installs in place.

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

By default, AUTO increases speed on the next sample and waits until the temperature stays at least 2°C below the current control reference for 15 seconds before reducing speed. MANUAL bypasses the curve, but the service still requests maximum speed at the emergency threshold (65°C by default). Switching modes during a safety hold restarts the cooldown under the new mode's temperature threshold.

A missing GPU, a failed GPU identification or temperature reading, or a tachometer fault triggers a full-speed request. The service records the highest GPU count reported by the driver and all known UUIDs before reading temperatures. A service restart preserves this inventory. A reboot or an explicit stop followed by a start resets it. The service cannot detect a GPU the driver never reports.

When the service stops or crashes, systemd also attempts to set full speed rather than restore BIOS control. Software cannot guarantee fan rotation if the controller is inaccessible, the wiring is incorrect, or the hardware fails.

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
