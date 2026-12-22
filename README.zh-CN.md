# x99-pwm-fanctl

[English](README.md) | **简体中文**

在 Ubuntu 上控制一组共用的显卡散热风扇。systemd 服务在后台独立运行，无需登录。通过 SSH 运行 `fanctl`，即可查看 NVIDIA GPU 的温度、功耗、利用率和风扇转速。无需桌面、虚拟环境或 pip 依赖。

## 控制模式

- **AUTO 自动温控（默认）**：按所有显卡中的最高温度和可配置的温控曲线调速。默认达到 40°C 时升至最高档。
- **MANUAL 手动模式**：固定在所选档位，范围为 25% 至 100%，每档相差 12.5 个百分点。关闭面板或断开 SSH 后仍然生效。过热或传感器故障时保护机制优先，服务重启后恢复 AUTO。

**两种模式都支持正向和反向 PWM。** 正反指的是 PWM 数值与转速的关系，不是风扇的旋转方向。

| PWM 极性 | `pwm_inverted` | 转速变化 | 100% 档的 PWM 值 |
| --- | --- | --- | ---: |
| 正向 | `false` | PWM 越高，转速越高 | 254 |
| 反向（默认） | `true` | PWM 越低，转速越高 | 1 |

> **启动前务必确认 PWM 极性。** 默认设置适用于本项目参考 X99 上的反向调速器。如果选反，GPU 升温时风扇反而可能减速，过热保护和停服保护也会受影响。

## 硬件与系统

- Ubuntu、systemd、系统 Python 3.11+（含 `curses`、`tomllib`）及 `sudo` 用户组。
- NVIDIA 驱动提供 `libnvidia-ml.so.1`。后台直接调用 NVML，不启动 `nvidia-smi`。
- Linux hwmon 中有且仅有一个名为 `nct6798` 的控制器，驱动需在开机时加载。所选通道 `N` 的 `pwmN_mode` 和 `pwmN_enable` 必须均为 `1`（手动 PWM）。
- 参考接线为外置供电的调速器，主板 SYS_FAN 提供 PWM 控制并接收一条测速信号。只读取 `fanN_input`，无法逐个检测其他风扇是否停转。不要让其他调速程序同时写入 `pwmN`。

## BIOS 设置与开机接管

1. 在 BIOS 中找到风扇连接的 SYS_FAN 接口，设为**手动 PWM**，关闭该接口的 BIOS 自动温控曲线。这样 Ubuntu 服务才能调节输出，包括在 AUTO 模式下。
2. 为保证 Ubuntu 启动前的散热，建议在保持手动 PWM 的前提下，将风扇设为**实测转速最高的固定档位**。请查看 RPM 确认，不要直接把占空比设为 100%。反向调速器的 PWM 数值越低，转速反而越高。
3. 安装完成后，每次开机由 systemd 自动启动 `fanctl`。服务先请求最高档，再进入 AUTO，根据 GPU 温度接管调速，无需登录 SSH。

如果安装时无法选择该通道，请检查 `pwmN_mode` 和 `pwmN_enable` 是否都为 `1`。[Linux NCT6775 驱动](https://github.com/torvalds/linux/blob/v6.8/drivers/hwmon/nct6775-core.c#L830-L835) 在 PWM 为 255 时可能将 `pwmN_enable` 显示为 `0`。遇到这种情况，请改用仍能保持手动 PWM 模式的最高转速档位。

## 检查与安装

重新安装前，如服务正在运行，请先执行 `sudo systemctl stop fanctl`。安装脚本不会代替你停服，选择前和正式安装前都会检查服务状态。在任一步提示中取消，都不会改动安装目录。

先把仓库克隆到用户主目录，运行安装脚本：

```bash
cd ~
git clone https://github.com/cryptothree/x99-pwm-fanctl.git
cd x99-pwm-fanctl
sudo ./install.sh install
```

安装时会扫描一次风扇通道，显示转速、PWM 值和不可选的原因。输入通道编号，或直接回车使用默认值（首次为 `1`，重装时为已保存的通道），输入 `q` 取消。如果默认通道不可用，必须明确选择其他可用通道。扫描不会改动 PWM，也**无法验证接线或极性**。

看到 `Invert PWM? (y/n)` 时，反向输入 `y`，正向输入 `n`。回车接受显示的默认值（首次为 `y`，重装时为上次保存的设置）。任一步输入 `q` 取消，两项选择都不会保存。

两项设置一起写入 `/opt/fanctl/config.toml`。例如 `fan_channel = 2` 表示读取 `fan2_input`、控制 `pwm2`。程序只写入 1 至 254 之间的值，避开 0 和 255。自动档、手动档和保护动作都使用相同的极性。旧配置未指定 `pwm_inverted` 时，沿用反向设置。

安装脚本会启用开机自启，但不会立即启动服务。首次启动前先做只读检查：

```bash
/usr/bin/python3 -IB /opt/fanctl/daemon.py --check
```

确认输出的通道和极性与实际硬件一致后，在 GPU 空闲时启动服务。先确认风扇在配置的最低档位也能稳定运转，再逐步增加负载：

```bash
sudo systemctl start fanctl
systemctl is-active fanctl
fanctl status
fanctl
```

安装脚本将运行文件放在 `/opt/fanctl`，并创建全局命令链接 `/usr/local/bin/fanctl`。已位于 `/opt/fanctl` 时就地安装。

**安装后可以删除克隆目录吗？** 可以。按上面方式安装后，确认服务状态为 `active`、`fanctl status` 读数正常，就可以删除 `~/x99-pwm-fanctl`。后续配置、运行和卸载都使用 `/opt/fanctl`，请保留这个目录。如果直接把仓库克隆到 `/opt/fanctl`，那就是安装目录，不能删除。

## 操作

| 按键 | 操作 |
| --- | --- |
| ↑ / ↓ | 选择自动 / 手动 |
| ← / → | 手动档调整，25% 至 100%，步长 12.5% |
| Enter / Esc | 发送选择 / 取消未提交的选择 |
| PgUp / PgDn | 显卡较多时滚动列表 |
| Q | 关闭面板，不改变后台模式 |

终端至少 60 列、20 行。普通用户可查看，root 或 `sudo` 组成员可以调整。命令在下一次采样时处理。每次服务启动都回到 AUTO，手动设置不会写入配置文件。非交互查看用 `fanctl status`。

## 温控与保护

默认每 2 秒采样一次，自动档在下列节点之间线性插值。百分比是控制档位，不是实测转速与最大转速的比值。

| 最高温度 | ≤25°C | 30°C | 35°C | ≥40°C |
| --- | ---: | ---: | ---: | ---: |
| 自动档 | 25% | 50% | 75% | 100% |

默认情况下，AUTO 在采样检测到升温时提速。温度比当前控制基准低至少 2°C 并持续 15 秒后才降速。MANUAL 不跟随曲线，但达到过热保护阈值（默认 65°C）时仍会请求最高档。保护期间切换模式不会解除保护，冷却时间会按新模式的温度阈值重新计算。

显卡缺失、显卡识别失败、温度读取失败或测速异常时，服务会请求最高档。每次读取温度前，服务会记录驱动曾报告的最大显卡数量和所有已识别的 UUID。重启服务会保留这份清单；重启机器或先停止服务再启动会重新识别。驱动从未报告过的显卡无法被检测到。

服务停止或异常退出时也会尝试请求最高档，不会恢复 BIOS 控制。控制器不可访问、接线异常或硬件故障时，软件不能保证风扇实际转动。

如需更换通道或 PWM 极性，先停止服务，再运行 `sudo /usr/bin/python3 -IB /opt/fanctl/daemon.py --select-fan`。也可以直接编辑 `/opt/fanctl/config.toml`。修改后先检查配置再重启：

```bash
/usr/bin/python3 -IB /opt/fanctl/daemon.py --check
sudo systemctl restart fanctl
journalctl -u fanctl -n 50 --no-pager
```

## 卸载

以下两条命令二选一：

```bash
sudo /opt/fanctl/install.sh uninstall          # 保留 config.toml
sudo /opt/fanctl/install.sh uninstall --purge  # 同时移除 config.toml
```

## 本地测试

使用模拟传感器和临时文件，不需要 NVIDIA 显卡或 root 权限，不会写入实际 PWM。

```bash
python3 -IB -m unittest discover -s tests -v
bash -n install.sh
```

## 许可

[MIT](LICENSE)
