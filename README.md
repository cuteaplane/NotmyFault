# NotmyFault

> [!WARNING]
> ## alpha-0.16.0 包含破坏性更改
>
> 本版本重构了规则执行、触发器生命周期、插件接口和事件系统，与旧版本不兼容。
>
> 规则改为 v2.1 平面图，插件清单改为现行协议；启动入口由 `NOTMYFAULT.pyw`、`dashboard.pyw` 改为 `engine.py`、`dashboard.py`。
>
> 升级前请备份配置和规则。旧结构、旧协议和部分旧权限不再读取，具体变化见 [变更记录](docs/CHANGELOG-master.md)。

闲着没事儿写的自动化工具......

NotmyFault 顾名思义是一个自动化（废话），由各种条件出发，以各种方式执行。
当前版本 `alpha-0.16.0`。项目站点：[https://www.marshmallowmc.cn/](https://www.marshmallowmc.cn/)

## 亮点

自动化软件，能干的事还是有些少的，并且很零碎......为了解决这个问题，NotmyFault最大的亮点就是可扩展性！
只要会Python，你随时可以编写一个属于自己的插件，让NotmyFault帮你办成任何事！
通过插件，NotmyFault可以拓展出强大的能力，接入任何服务/接口/设备，构建一个更通用的自动化。

## 平台支持

| 平台 | 状态 | 说明 |
| --- | --- | --- |
| Windows | 主要开发平台 | 引擎、Dashboard 和大多数内置插件可用，提供 x64 安装包 |
| Linux | 试验性支持 | 提供 Ubuntu 26.04 amd64 `.deb` 包与可选系统服务。Wayland 热键依赖桌面门户，Hyprland 可通过 `hyprctl` 操作窗口 |
| macOS | 暂不，也可能是永不支持 | 插件协议预留了平台字段，尚未适配 |

## 快速开始

Windows x64 预览安装包和 Ubuntu 26.04 amd64 `.deb` 包不需要本机单独配置源码环境。从源码运行需要：

- Python 3.11+（Linux 打包构建使用 Python 3.14）
- Node.js 18+
- Windows 10/11，或较新的 Linux 桌面环境

### Windows

Windows x64 可以安装预览包。下载见项目站点。安装后从开始菜单打开 NotmyFault。

从源码运行：

```powershell
git clone https://github.com/cuteaplane/notmyfault.git
cd notmyfault

python -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements-dev.txt

cd dashboard
npm install
npm run build
cd ..
```

```powershell
python build.py
.\.venv\Scripts\python dashboard.py
```

`dashboard.py` 会拉起引擎进程 `engine.py`，用来日常管理规则和安装插件。
首次运行源码前需要执行构建。缺少有效 build.json 时安全模式为 strict；启动还会检查程序完整性及内置插件签名。安装文件异常时，设置里的安全页会引导重新安装 NotmyFault。

### Linux

Ubuntu 26.04 amd64 提供 `.deb` 安装包：

```bash
sudo apt install ./notmyfault_<版本号>_amd64.deb
notmyfault
```

安装说明、本地密钥初始化及可选的 `NotmyFault Platform` 系统服务见 [docs/linux-installer.md](docs/linux-installer.md) 和 [docs/linux-platform-service.md](docs/linux-platform-service.md)。

从源码运行（以 Ubuntu 系桌面为例）：

```bash
git clone https://github.com/cuteaplane/notmyfault.git
cd notmyfault

python3 -m venv .venv
./.venv/bin/python -m pip install -r requirements-dev.txt

cd dashboard
npm install
npm run build
cd ..
```

```bash
./.venv/bin/python build.py
./.venv/bin/python dashboard.py
```

根据桌面环境，剪贴板、截图、图片文字识别接口、空闲检测、亮度、按键、鼠标和窗口功能还可能需要：

```bash
sudo apt install wl-clipboard xclip xdotool ydotool wmctrl xprop xrandr gnome-screenshot brightnessctl xprintidle tesseract-ocr tesseract-ocr-chi-sim
```

Wayland 会话提供 `GlobalShortcuts` 门户时，可以手动填写并注册全局热键。Hyprland 还需绑定 `global` 调度器。Hyprland 可通过 `hyprctl` 查询、激活和移动窗口；其他 Wayland 会话的窗口枚举和控制不可用。NotmyFault 在 Wayland 下停用托盘。

## 构建

构建入口是 `build.py`，负责管理安全模式。

| 命令 | 作用 |
| --- | --- |
| `python build.py build` | strict 构建：使用已加密私钥，签名全部插件和 build.json。不带子命令时默认执行它 |
| `python build.py build --security-mode=permissive` | 本地开发构建：不要求私钥加密 |
| `python build.py verify` | 校验所有插件签名，有缺失或无效时以非零退出码结束；`--core` 同时验证 `build.json` 与核心文件清单 |
| `python build.py init-keys` | 生成 Ed25519 密钥对；`--encrypt` 加密私钥，`--pin` 写入用户公钥，`--force` 覆盖已有密钥 |
| `python build.py version` | 查看密钥状态、公钥指纹和插件签名数量 |

- 修改内置插件或核心源码后需要重新 build，签名和完整性清单必须匹配当前文件。
- 安全模式有 strict 和 permissive 两种。签名验证通过的 build.json 决定模式，缺失时为 strict。环境变量 `NOTMYFAULT_MODE` 只能提高安全等级：`alpha` 对应 permissive，`stable` 和 `master` 对应 strict。
- permissive 不要求私钥加密，适合本地开发和测试。
- permissive 允许加载签名缺失或无效的插件；配置与规则的签名验证、插件结构检查和管理员执行确认仍然生效。

Windows 安装包由 `installer/windows/build_installer.py`（或 `build.ps1`）构建，Ubuntu 26.04 `.deb` 包由 `installer/linux/build_deb.py` 构建。

## 规则模型

规则格式为 v2.1 平面图，使用 `workflow.nodes` 和 `workflow.edges` 保存节点及连线。
触发器直接连接 AND / OR / NOT 或 IF / ELIF / ELSE，可以随事件组嵌套与折叠。
执行顺序由控制连线确定；动作失败可以连接补救动作组，完成后按停止／继续设置返回。
补救成功后停止的运行显示“已补救”；补救成功并继续完成主流程的运行记成功。

触发器和动作带稳定的 `binding_id`，保存时为缺少身份的新节点分配 ID。
后续动作使用 `$ref` 引用节点输出，例如：

```json
{"$ref": {"scope": "step", "node": "a_append01", "path": ["file"]}}
```

事件判断读取收到的事件。流程内判断使用执行到该节点为止收到的记录，等待期间的新
事件也计入；持续未发生的时间不足时条件不成立。显式等待由等待事件组设置。

Dashboard 侧栏是首页、自动化、插件和设置。运行记录在自动化里，安全在设置里。
规则在自动化页编辑和校验，也可以选用 AI 服务起草草稿。
规则支持只读常量和单次运行内的变量，参数可传递路径、时间、精确数字、结构化数据
及插件声明的共享类型。格式与类型协议见 [docs/data-types.md](docs/data-types.md)。

平面图和数据引用格式见 [docs/rule-schema-v2.md](docs/rule-schema-v2.md)。

## 数据位置

| 平台 | 目录 |
| --- | --- |
| Windows | `%APPDATA%\NotmyFault\` |
| Linux | `$XDG_CONFIG_HOME/notmyfault/`，未设置时为 `~/.config/notmyfault/` |

该目录下：

- `config.json`：引擎配置。
- `rules.json`：规则。
- `run-events.jsonl`：运行记录。
- `plugin_manifest.json`：已安装用户插件清单。
- `logs/`：执行日志。
- `plugins/`：用户安装的插件。
- `.api_token`：Dashboard 与本地 API 之间共享的认证令牌。

本地 API 监听 `127.0.0.1:19198`。除 `OPTIONS` 外，`/api/` 请求需要发送
`Authorization: Bearer <token>`；令牌保存在配置目录的 `.api_token` 中。
令牌缺失或不匹配时返回 403。
Dashboard 是 pywebview 桌面客户端，只能在本机使用。

## 开发与验证

后端测试：

```bash
python -m pytest -q
```

测试目录为 `notmyfault/tests/`（pytest.ini 的 testpaths）。默认不跑
`system_native` 和 `linux_smoke`。

Dashboard 构建与挂载测试：

```bash
cd dashboard
npm test
```

包含 Vite 构建、组件挂载、操作宏页面、条件、分组、布局和画布指针交互检查。

验证插件签名：

```bash
python build.py verify
```

检查、测试和打包用户插件：

```bash
python nmf.py plugin check path/to/plugin
python nmf.py plugin test path/to/plugin -q
python nmf.py plugin pack path/to/plugin --output-dir dist
```

`notmyfault/simulator/` 提供模拟环境，可以在不接触真实系统的情况下跑规则。

开发文档：

- [文档目录](docs/index.md)
- [Windows 安装、升级与卸载](docs/windows-installer.md)
- [Linux 安装、升级与卸载](docs/linux-installer.md)
- [Linux 系统服务](docs/linux-platform-service.md)
- [Dashboard 操作与恢复](docs/dashboard-behavior.md)
- [项目开发与验证](docs/DEVELOPMENT.md)
- [插件 API v1](docs/plugin-api-v1.md)
- [插件扩展 API](docs/plugin-extension-api.md)
- [插件开发命令](docs/plugin-cli.md)
- [插件多文件、二进制与签名](docs/plugin-author-guide-extensions.md)
- [插件索引](docs/plugin-registry.md)
- [内置系统动作与状态触发器](docs/builtin-system-behavior.md)
- [文件、数据处理与状态触发插件](docs/builtin-utilities.md)
- [UIA 自动化插件](docs/uia-automation-plugin.md)
- [动作运行摘要](docs/run-summary-policy.md)
- [API 后端结构](docs/api-backend-architecture.md)
- [变量与数据类型](docs/data-types.md)
- [规则格式 v2.1](docs/rule-schema-v2.md)
- [Windows 原生调用安全](docs/native-safety.md)

## 已知限制

- 这是 Alpha；我可能哪天不高兴就把配置格式改了
- Linux 基本上就是个可用，部分能力依赖桌面会话和外部工具，当然可以自己写插件。
- 部分插件名称和参数仍然偏开发，比如你看到的这一堆文档。
- 显示器亮度、蓝牙、睡眠等系统功能会受到驱动、权限和硬件能力限制，当然你真的可以自己写插件来绕过。
- 目前没有稳定版。Windows x64 有预览安装包，Ubuntu 26.04 amd64 有 `.deb` 包；其他发行版从源码运行仍需要 Python 和 Node.js。

遇到问题时，请附上操作系统、复现步骤以及 `logs/` 里最新的日志文件？真的会有人来提Issue吗...

## License

[GNU General Public License v3.0](LICENSE)
