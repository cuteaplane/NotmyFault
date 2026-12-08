# NotmyFault Platform Linux 系统服务

Linux 可选安装 NotmyFault Platform 系统服务。管理员按 UID 授权每项操作，授权适用于该 UID 下的本机进程。引擎和 Dashboard 以普通用户身份运行。

## 通过 `.deb` 安装启用

`.deb` 包默认安装服务文件与 Polkit 策略，不启用 `notmyfault-platform.socket`。安装后会放置以下文件：

- `/usr/lib/notmyfault/platform_service.py`
- `/usr/lib/notmyfault/install-platform-service`
- `/usr/lib/systemd/system/notmyfault-platform.socket`
- `/usr/lib/systemd/system/notmyfault-platform@.service`
- `/usr/share/polkit-1/actions/org.notmyfault.platform.install.policy`

在 Dashboard「设置 → 系统与诊断 → Linux 系统服务」点击「安装系统服务」，程序会通过 `pkexec --disable-internal-agent /usr/lib/notmyfault/install-platform-service` 创建系统组 `notmyfault-platform` 并启用 `notmyfault-platform.socket`。也可以在终端手动执行启用：

```bash
sudo /usr/lib/notmyfault/install-platform-service
```

启用服务本身不会把用户加入用户组，也不会授予亮度或电源操作权限，仍需按下方步骤完成授权。

## 从源码手动安装

使用 systemd 248 或更新版本。在仓库根目录执行安装命令：

```bash
getent group notmyfault-platform || sudo groupadd --system notmyfault-platform
sudo install -d -m 0755 /usr/lib/notmyfault /etc/notmyfault
platform_service_dir=notmyfault/platform/linux/system_service
sudo install -m 0644 "$platform_service_dir/platform_service.py" /usr/lib/notmyfault/platform_service.py
sudo install -m 0644 "$platform_service_dir/notmyfault-platform.socket" "$platform_service_dir/notmyfault-platform@.service" /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now notmyfault-platform.socket
```

## 授权与配置

将需要使用系统服务的普通用户加入 `notmyfault-platform` 用户组，并创建 `/etc/notmyfault/platform.conf`：

```bash
sudo usermod -aG notmyfault-platform "$(id -un)"
sudo install -d -m 0755 /etc/notmyfault
sudoedit /etc/notmyfault/platform.conf
```

用 `id -u` 查询当前用户的 UID，并在 `/etc/notmyfault/platform.conf` 中把示例的 `1000` 换成实际值。多个 UID 用空格分隔并整体加引号。空值表示该操作未授权。

```ini
BRIGHTNESS_UIDS=1000
POWER_PROFILE_UIDS=1000
SHUTDOWN_UIDS=
RESTART_UIDS=
SLEEP_UIDS=
HIBERNATE_UIDS=
```

系统同时有多个 `/sys/class/backlight` 设备时，在同一配置文件中用 `BACKLIGHT_DEVICE` 指定设备名。电源档位切换需要系统安装 `powerprofilesctl`。

更新用户组后重新登录，再启动 NotmyFault。Dashboard 的「设置 → 关于 → NotmyFault Platform」显示各项能力及其后端。

## 插件行为

- `platform.display.set_brightness(percent)` 可通过系统服务写入并回读背光设备的 `brightness`。返回值仍包含 `brightness`、`methods` 和 `warnings`。使用系统服务时，`methods` 包含 `NotmyFault Platform`。
- `platform.power.set_profile(plan)` 可由系统服务调用 `powerprofilesctl`。返回值仍为 `balanced`、`performance` 或 `power-saver`。
- `platform.power.system(action, force=False)` 可由系统服务提交关机、重启、挂起和休眠请求，并检查 systemd 抑制器。注销和 `force=True` 使用原有的用户权限路径。

若服务未安装、依赖缺失或当前 UID 未得到相应授权，平台后端尝试原有的用户权限路径。系统服务接收操作后，执行失败或响应超时会报告 `PlatformServiceError`。
