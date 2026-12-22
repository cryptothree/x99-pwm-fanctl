# x99-pwm-fanctl

[English](README.md) | **简体中文**

在 Ubuntu 上按多张 NVIDIA GPU 的最高温度控制一组共用的散热风扇。后台由 systemd 管理，SSH 中运行 `fanctl` 查看 GPU 温度、功耗、利用率和所选通道的风扇转速，并切换自动或手动档。无需桌面、虚拟环境或 pip 依赖。

> **启动前务必确认 PWM 极性。** 默认设置适用于本项目参考 X99 上的反向调速器。如果选反，GPU 升温时风扇反而可能减速，过热保护和停服保护也会受影响。安装程序无法验证接线和最低稳定档位。

## 硬件与系统

- Ubuntu、systemd、系统 Python 3.11+（含 `curses`、`tomllib`）及 `sudo` 用户组。
- NVIDIA 驱动提供 `libnvidia-ml.so.1`。后台直接调用 NVML，不启动 `nvidia-smi`。
- Linux hwmon 中有且仅有一个名为 `nct6798` 的控制器，驱动需在开机时加载。所选通道 `N` 的 `pwmN_mode` 和 `pwmN_enable` 必须均为 `1`（手动 PWM）。
- 参考接线为外置供电的调速器，主板 SYS_FAN 提供 PWM 控制并接收一条测速信号。只读取 `fanN_input`，无法逐个检测其他风扇是否停转。不要让其他调速程序同时写入 `pwmN`。

## 检查与安装

先把仓库克隆到用户主目录，运行安装脚本：

```bash
cd ~
git clone https://github.com/cryptothree/x99-pwm-fanctl.git
cd x99-pwm-fanctl
sudo ./install.sh install
```

安装时会扫描一次风扇通道，显示转速、PWM 值和不可选的原因。输入通道编号，或直接回车使用默认值（首次为 `1`，重装时为已保存的通道），输入 `q` 取消。如果默认通道不可用，必须明确选择其他可用通道。扫描不会改动 PWM，也**无法验证接线或极性**。

接下来根据调速器实际表现回答 `Invert PWM? (y/n)`。回车接受显示的默认值（首次为 `y`，重装时为上次保存的设置）。任一步输入 `q` 取消，两项选择都不会保存。

| 选择 | `pwm_inverted` | 转速变化 | 100% 档的 PWM 值 |
| --- | --- | --- | ---: |
| `y`（反向） | `true` | PWM 越低，转速越高 | 1 |
| `n`（正向） | `false` | PWM 越高，转速越高 | 254 |

两项设置一起写入 `/opt/fanctl/config.toml`。例如 `fan_channel = 2` 表示读取 `fan2_input`、控制 `pwm2`。程序只写入 1 至 254 之间的值，避开 0 和 255。自动档、手动档和保护动作都使用相同的极性。旧配置未指定 `pwm_inverted` 时，沿用反向设置。

启动前先对安装后的配置做只读检查，确认输出的极性是否正确：

```bash
/usr/bin/python3 -IB /opt/fanctl/daemon.py --check
sudo systemctl start fanctl
systemctl is-active fanctl
fanctl status
fanctl
```

安装脚本将运行文件放在 `/opt/fanctl`，注册 systemd 服务和全局命令 `/usr/local/bin/fanctl`，启用开机自启，但不立即启动。已位于 `/opt/fanctl` 时就地安装。首次启动请在 GPU 空闲时检查转速反馈，再逐步增加负载。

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

升温时立即提速。降温需比当前控制基准低至少 2°C 并持续 15 秒。手动档不跟随曲线，但到 65°C 仍强制全速。检测到显卡缺失、温度读取失败或测速异常时请求全速。服务停止或异常退出时也会尝试请求全速，不会恢复 BIOS 控制。控制器不可访问、接线异常或硬件故障时，软件不能保证风扇实际转动。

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
