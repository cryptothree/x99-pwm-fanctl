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
- The management script uses `flock` from `util-linux` to prevent concurrent changes.
- An NVIDIA driver providing `libnvidia-ml.so.1`. The service reads NVML directly without launching `nvidia-smi`.
- Exactly one Linux hwmon controller named `nct6798`. Load its driver at boot. On the chosen channel `N`, both `pwmN_mode` and `pwmN_enable` must be `1` (manual PWM).
- The reference setup uses an externally powered fan controller. The motherboard's SYS_FAN header supplies PWM and receives one tachometer signal. Only `fanN_input` is monitored, so the service cannot detect each fan stopping independently. Do not run another controller that writes to `pwmN`.

## BIOS setup and boot behavior

1. In the BIOS, select the connected SYS_FAN header and set it to **manual PWM**. Disable the BIOS fan curve for that header. This lets the Ubuntu service control the output, even in AUTO.
2. For cooling before Ubuntu starts, choose the fixed setting that produces the **highest verified fan RPM** while keeping manual PWM enabled. Check the tachometer. Do not blindly select 100% duty: an inverted controller runs faster at lower PWM values.
3. After installation, systemd starts `fanctl` at boot. The service first requests maximum speed, then takes over in AUTO using GPU temperatures. No SSH session is required.

If the channel is unavailable in the installer, check that `pwmN_mode` and `pwmN_enable` are both `1`. The [Linux NCT6775 driver](https://github.com/torvalds/linux/blob/v6.8/drivers/hwmon/nct6775-core.c#L830-L835) can report `pwmN_enable=0` at PWM 255. In that case, use the highest verified speed that still leaves the channel in manual PWM mode.

## Installation

Install with the GPUs idle. **Installation starts the service immediately** and enables it at boot.

```bash
cd ~
git clone https://github.com/cryptothree/x99-pwm-fanctl.git
cd x99-pwm-fanctl
sudo ./fanctl.sh
```

1. Choose **1. Install**. If a previous uninstall left `/opt/fanctl/config.toml`, press Enter to reuse it after a hardware check, or answer `n` to start with the checkout's configuration.
2. For a fresh setup, choose a channel from the RPM and PWM readings (default: `1`). At `Invert PWM?`, enter `y` for inverted (default) or `n` for normal. The scan cannot verify wiring or polarity. Press `q` at a prompt to cancel without saving.
3. Check the first readings and confirm the fans spin reliably at the lowest configured speed before increasing the load. If startup or the first sample fails, the installed files remain available for troubleshooting.

If the menu reports **Incomplete installation**, stop the service if it is running, fix the reported error, then choose **1. Install** again from the same checkout. You can reuse the saved configuration. Disabling auto start alone does not make an installation incomplete.

## Service management

```bash
sudo /opt/fanctl/fanctl.sh
```

Run the manager as root or with sudo. Only the monitoring panel, `fanctl`, is linked globally. Once the service is active and `fanctl status` shows valid readings, you can delete the original checkout. Keep `/opt/fanctl` even if you cloned directly into that directory.

| Option | Behavior |
| --- | --- |
| 1. Install | Installs, enables and starts in AUTO. Refuses duplicate installations. |
| 2. Uninstall | Confirms removal and asks whether to purge the configuration (default: keep). |
| 3 / 4. Start / stop | Starts a stopped service or stops a running one. Stopping requests full speed. |
| 5. Restart | Requires a running service. Returns to AUTO. |
| 6. Configure fan | Selects a channel and PWM polarity while stopped. Start manually with option 3. |
| 7 / 8. Enable / disable auto start | Changes startup at boot without starting or stopping the service. |
| 9. Check hardware | Checks sensors and configuration against the saved GPU inventory when available. Does not change PWM or the inventory. |
| 0. Exit | Leaves the service unchanged. |

The menu refreshes after each action. Only one manager can make changes at a time, including while waiting for confirmation. If the manager is busy, finish or cancel the other operation and retry. Option 9 remains available.

The selected channel and polarity are saved together in `/opt/fanctl/config.toml`. For example, `fan_channel = 2` pairs `fan2_input` with `pwm2`. All modes use PWM values 1 to 254. Older configurations without `pwm_inverted` retain inverted operation.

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

To adjust the curve, edit `/opt/fanctl/config.toml`, run the hardware check (9), then restart (5) or start (3). For diagnostics use `journalctl -u fanctl -n 50 --no-pager`.

## Uninstall

Select **2** in `sudo /opt/fanctl/fanctl.sh`. Confirm removal, then press Enter to keep the configuration or `y` to purge it. The manager disables auto start. If the service is running, stopping it requests full speed using the active channel and polarity. If already stopped, the manager only checks the hardware and leaves PWM unchanged. Check the fans immediately if a warning appears. **Reboot to restore your BIOS fan settings.**

## Local tests

Tests use simulated sensors and temporary files. They do not require NVIDIA hardware or root access and never write to real PWM controls.

```bash
python3 -IB -m unittest discover -s tests -v
bash -n fanctl.sh
```

## License

[MIT](LICENSE)
