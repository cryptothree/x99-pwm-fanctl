# x99-pwm-fanctl

**English** | [简体中文](README.zh-CN.md)

Control a shared set of fans on Ubuntu using the temperature of the hottest NVIDIA GPU. A systemd service manages the fans. Run `fanctl` over SSH to monitor GPU temperature, power draw, utilization, and fan RPM, or to switch between automatic and manual control. No desktop, virtual environment, or pip packages required.

> **Use only with verified inverted PWM wiring.** This is not a general-purpose X99 fan controller. On the reference hardware, `pwm1=1` means full speed, `95` corresponds to the 62.5% setting, and `191` to 25%. Standard PWM controllers may behave in the opposite direction. Verify the channel, polarity, and lowest stable setting before installing or starting the service. The shutdown safeguard also depends on this polarity.

## Requirements

- Ubuntu with systemd, a `sudo` group, and system Python 3.11 or later with `curses` and `tomllib`.
- An NVIDIA driver providing `libnvidia-ml.so.1`. The service reads NVML directly without launching `nvidia-smi`.
- Exactly one Linux hwmon controller named `nct6798`, with both `pwm1_mode` and `pwm1_enable` set to `1`. Load the driver at boot.
- The reference setup uses an externally powered fan controller. The motherboard's SYS_FAN header supplies PWM and receives one tachometer signal. Only `fan1_input` is monitored, so the service cannot detect each fan stopping independently. Do not run another controller that writes to `pwm1`.

## Check and install

Clone the repository into your home directory and run the read-only check. It verifies that the service can read the hardware, telemetry, and configuration. **It cannot verify the wiring or PWM polarity.**

```bash
cd ~
git clone https://github.com/cryptothree/x99-pwm-fanctl.git
cd x99-pwm-fanctl
/usr/bin/python3 -IB daemon.py --check
```

Once you have confirmed that the hardware matches, install and start the service:

```bash
sudo ./install.sh install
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

After editing `/opt/fanctl/config.toml`, check the configuration before restarting:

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
