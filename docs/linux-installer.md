# Linux 安装、升级与卸载

Ubuntu 26.04 amd64 安装包基于系统 Python 3.14 与 systemd，打包为标准 `.deb` 安装包，内置应用代码、Python 运行环境及构建后的 Dashboard 页面。

## 安装、升级与卸载

安装或覆盖升级安装包：

```bash
sudo apt install ./notmyfault_<版本号>_amd64.deb
```

卸载安装包：

```bash
sudo apt remove notmyfault
```

卸载时 `prerm` 会停用并停止 `notmyfault-platform.socket` 及活动服务实例，`postrm` 会执行 `systemctl daemon-reload`。用户配置目录 `$XDG_CONFIG_HOME/notmyfault/`（默认 `~/.config/notmyfault/`）以及管理员手动配置的 `/etc/notmyfault/platform.conf` 会保留在原位。

## 安装内容与命令入口

安装目录位于 `/usr/lib/notmyfault/`，桌面与命令行入口位于系统路径：

- `/usr/bin/notmyfault`：默认打开 Dashboard；`notmyfault engine` 启动引擎；`notmyfault init-keys` 生成并加密本地授权私钥。不允许以 root 运行。
- `/usr/bin/nmf`：插件 CLI，对应 `nmf.py` 的参数格式。
- `/usr/lib/notmyfault/app/`：程序源码、内置插件签名、随包 `dashboard/dist/`、`build.json` 与 `notmyfault/integrity.json`，不含 `.private/`。
- `/usr/lib/notmyfault/venv/`：隔离的 Python 3.14 运行环境与运行依赖。
- `/usr/share/applications/notmyfault.desktop` 与图标：桌面应用入口。
- `/usr/lib/systemd/system/notmyfault-platform.socket` 与 `notmyfault-platform@.service`：可选系统服务单元，安装后默认处于停用状态。服务配置见 [Linux 系统服务](linux-platform-service.md)。

启动脚本使用 `-E -s` 运行内置 Python 解释器，隔离插件子进程同样保留这两个参数。从 Snap 版 VSCode 终端启动时，入口与子进程启动会按 `*_VSCODE_SNAP_ORIG` 还原宿主机环境变量。

## 用户数据、本地密钥与开机自启

配置、规则、运行记录、日志、用户插件与 API 令牌存放在 `$XDG_CONFIG_HOME/notmyfault/`（默认 `~/.config/notmyfault/`）。

`.deb` 安装目录只读且不包含开发私钥。需要审批管理员规则或对作者插件副签时，用普通用户执行：

```bash
notmyfault init-keys
```

该命令等效于在只读安装目录下执行 `build.py init-keys --encrypt`，把加密私钥与公钥写入用户配置目录的 `.private/` 下。安装包下的 `init-keys` 不支持 `--builtin`、`--pin` 或 `--force`，也不会覆盖已有密钥。用户配置目录下的本地公钥只用于本机插件副签与管理员规则密码校验，不用于校验 `build.json` 或内置插件签名。

开机自启由 `~/.config/autostart/notmyfault.desktop` 管理。`.deb` 安装写入 `Exec=/usr/bin/notmyfault engine`；从源码运行写入当前 Python 解释器与 `engine.py` 路径。

## 从源码构建 `.deb` 包

构建需要 Ubuntu 26.04 amd64、`/usr/bin/python3.14`、`python3.14-venv`、Node.js、npm、`dpkg-deb` 与 `installer/linux/control` 所列运行依赖。

开发构建会在临时目录生成加密签名密钥并清理 `.private/`，输出版本号带 `~development`：

```bash
python3.14 installer/linux/build_deb.py --development-key
```

正式构建使用指定的加密签名私钥：

```bash
NOTMYFAULT_SIGNING_PASSPHRASE='<私钥密码>' python3.14 installer/linux/build_deb.py --signing-key .private/signing_private_key.pem
```

产物默认输出到 `agent_files/linux-deb/`，同时生成 `build.log`。

## 桌面会话限制

- Wayland 全局热键需要 `gdbus`、`dbus-next` 和桌面提供的 `GlobalShortcuts` 门户。手动填写热键后由门户注册，Hyprland 还需绑定 `global` 调度器。
- Hyprland 安装 `hyprctl` 后可枚举、激活和移动窗口。最小化、隐藏和调整透明度不可用。其他 Wayland 会话缺少窗口枚举和控制后端。NotmyFault 在 Wayland 下停用托盘。
- Wayland 截图使用 `xdg-desktop-portal` 与 `dbus-next`，首次或非交互以外的调用需要桌面授权；键鼠发送需要 `ydotool` 与运行中的 `ydotoold`。
- 非 GNOME/KDE 的 Wayland 会话没有显示器开关后端。DankMaterialShell 壁纸后端可用时支持填充样式。空闲时间查询尝试 `org.freedesktop.ScreenSaver.GetSessionIdleTime`，是否可用取决于桌面提供的接口。
