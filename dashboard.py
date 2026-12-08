"""NotmyFault 的独立 Dashboard 进程，通过 HTTP API 与引擎通信"""
import os
import sys
import threading
import json
import time
import urllib.request
import urllib.error
import urllib.parse
import functools
import http.server
import socketserver
import socket
import secrets
import re
import shutil
from pathlib import Path

DASHBOARD_PORT = 19199
DASHBOARD_CONTROL_PORT = 19197
_CONTROL_SHOW = b"NMF_DASHBOARD_SHOW_V2"
_CONTROL_OK = b"NMF_DASHBOARD_OK_V1"
_CONTROL_QUIT = b"NMF_DASHBOARD_QUIT_V2"

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)


def _preload_webview() -> None:
    """先加载 WebView 的 .NET 程序集，窗口创建只等这一步"""
    # PYWEBVIEW_GUI 指定渲染后端时要等 initialize 导入，先导入 winforms 会把后端定死
    if sys.platform != "win32" or os.environ.get("PYWEBVIEW_GUI"):
        return
    try:
        from webview.platforms import winforms  # noqa: F401
    except Exception:
        pass



def _patch_qt_permission_policy():
    try:
        from webview.platforms import qt
    except ImportError:
        return

    page = qt.BrowserView.WebPage
    policy = page.PermissionPolicy
    feature = page.Feature
    media_features = (
        feature.MediaAudioCapture,
        feature.MediaVideoCapture,
        feature.MediaAudioVideoCapture,
    )

    def handle_permission(self, url, requested_feature):
        local_page = url.scheme() == "http" and url.host() in {"127.0.0.1", "localhost"}
        allowed = local_page and (
            requested_feature in media_features or requested_feature == feature.ClipboardReadWrite
        )
        permission = (
            policy.PermissionGrantedByUser if allowed else policy.PermissionDeniedByUser
        )
        self.setFeaturePermission(url, requested_feature, permission)

    page.onFeaturePermissionRequested = handle_permission


API = "http://127.0.0.1:19198"


def _read_control_secret(path) -> bytes:
    try:
        value = path.read_text(encoding="utf-8").strip()
        if len(value) != 64:
            return b""
        int(value, 16)
        return value.encode("ascii")
    except (OSError, UnicodeError, ValueError):
        return b""


def _send_control_command(path, command: bytes, port: int) -> bool:
    secret = _read_control_secret(path)
    if not secret:
        return False
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1) as client:
            client.settimeout(1)
            client.sendall(secret + b" " + command + b"\n")
            response = client.makefile("rb").readline(64).rstrip(b"\r\n")
            return response == _CONTROL_OK
    except OSError:
        return False


def _remove_control_secret(path, expected: str) -> None:
    try:
        if secrets.compare_digest(path.read_text(encoding="utf-8").strip(), expected):
            path.unlink()
    except OSError:
        pass


def _claim_dashboard_instance(control_token_path, port: int = DASHBOARD_CONTROL_PORT):
    """占用 Dashboard 控制端口，已有实例时通知它恢复到前台"""
    from notmyfault.host.api.auth import ApiTokenStore

    show_requested = threading.Event()
    quit_requested = threading.Event()
    control_secret = secrets.token_hex(32)

    class ControlHandler(socketserver.BaseRequestHandler):
        def handle(self):
            try:
                self.request.settimeout(1)
                message = self.request.makefile("rb").readline(128).rstrip(b"\r\n")
                candidate, separator, command = message.partition(b" ")
                authenticated = separator and secrets.compare_digest(
                    candidate.decode("ascii"), control_secret,
                )
                if authenticated and command == _CONTROL_SHOW:
                    show_requested.set()
                    self.request.sendall(_CONTROL_OK + b"\n")
                elif authenticated and command == _CONTROL_QUIT:
                    # 引擎或托盘退出时让 Dashboard 一起退出
                    quit_requested.set()
                    self.request.sendall(_CONTROL_OK + b"\n")
            except (OSError, UnicodeDecodeError):
                pass

    class ControlServer(socketserver.ThreadingTCPServer):
        # Windows 的 SO_REUSEADDR 会允许多个进程绑定同一端口，监听 socket 需保持独占
        allow_reuse_address = False
        allow_reuse_port = False
        daemon_threads = True

        def server_bind(self):
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                self.socket.setsockopt(
                    socket.SOL_SOCKET,
                    socket.SO_EXCLUSIVEADDRUSE,
                    1,
                )
            super().server_bind()

    last_error = None
    for attempt in range(5):
        try:
            server = ControlServer(
                ("127.0.0.1", port),
                ControlHandler,
            )
            break
        except OSError as error:
            last_error = error
            if _send_control_command(control_token_path, _CONTROL_SHOW, port):
                return None, None, None, None
            if attempt < 4:
                time.sleep(0.1)
    else:
        raise RuntimeError(
            f"Dashboard 控制端口 {port} 被其他程序占用"
        ) from last_error

    try:
        token_store = ApiTokenStore(control_token_path, token=control_secret)
        token_store.repair_file()
    except Exception as error:
        server.server_close()
        raise RuntimeError(f"Dashboard 控制令牌无法安全写入: {error}") from error
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, show_requested, quit_requested, control_secret


class DashboardAPI:
    """提供给前端 JavaScript 调用的 Python 接口"""

    def __init__(
        self,
        paths: "ApplicationPaths | None" = None,
    ) -> None:
        from notmyfault.application_paths import ApplicationPaths
        from notmyfault.host.log_files import LogFiles

        self._paths = paths or ApplicationPaths.default()

        self._logs = LogFiles(str(self._paths.logs_dir))
        self._http_opener = urllib.request.OpenerDirector()
        for handler in (
            urllib.request.HTTPHandler(),
            urllib.request.HTTPDefaultErrorHandler(),
            urllib.request.HTTPRedirectHandler(),
            urllib.request.HTTPErrorProcessor(),
        ):
            self._http_opener.add_handler(handler)
        self._dashboard_settings_lock = threading.Lock()

        self._dashboard_settings = {"resident_on_close": True}
        self._dashboard_settings_error = ""
        self._load_dashboard_settings()
        self._window = None

    def _load_dashboard_settings(self) -> None:
        try:
            settings = json.loads(
                self._paths.dashboard_settings_file.read_text(encoding="utf-8")
            )
            if not isinstance(settings, dict):
                raise ValueError("设置文件根值必须是对象")
            if (
                "resident_on_close" in settings
                and type(settings["resident_on_close"]) is not bool
            ):
                raise ValueError("resident_on_close 必须是布尔值")
            with self._dashboard_settings_lock:
                self._dashboard_settings = settings
                self._dashboard_settings.setdefault("resident_on_close", True)
        except FileNotFoundError:
            return
        except (OSError, UnicodeError, ValueError, TypeError) as error:
            message = str(error)
            with self._dashboard_settings_lock:
                self._dashboard_settings_error = message
            print(f"[Dashboard] 无法读取桌面设置: {message}", file=sys.stderr)

    def get_dashboard_settings(self) -> dict:
        with self._dashboard_settings_lock:
            return {
                "ok": not self._dashboard_settings_error,
                "resident_on_close": self._dashboard_settings["resident_on_close"],
                **(
                    {"error": self._dashboard_settings_error}
                    if self._dashboard_settings_error else {}
                ),
            }

    def set_dashboard_settings(self, resident_on_close: bool) -> dict:
        if type(resident_on_close) is not bool:
            return {
                "ok": False,
                "resident_on_close": self.get_dashboard_settings()["resident_on_close"],
                "error": "resident_on_close 必须是布尔值",
            }
        with self._dashboard_settings_lock:
            settings = dict(self._dashboard_settings)
            settings["resident_on_close"] = resident_on_close
            temp_path = None
            try:
                import tempfile

                target = self._paths.dashboard_settings_file
                target.parent.mkdir(parents=True, exist_ok=True)
                descriptor, temp_path = tempfile.mkstemp(
                    prefix=f".{target.name}.",
                    suffix=".tmp",
                    dir=str(target.parent),
                )
                with os.fdopen(descriptor, "w", encoding="utf-8") as output:
                    json.dump(settings, output, ensure_ascii=False)
                    output.flush()
                    os.fsync(output.fileno())
                os.replace(temp_path, target)
            except Exception as error:
                if temp_path is not None:
                    try:
                        os.unlink(temp_path)
                    except OSError:
                        pass
                message = str(error)
                self._dashboard_settings_error = message
                print(f"[Dashboard] 无法保存桌面设置: {message}", file=sys.stderr)
                return {
                    "ok": False,
                    "resident_on_close": self._dashboard_settings["resident_on_close"],
                    "error": message,
                }
            self._dashboard_settings = settings
            self._dashboard_settings_error = ""
            return {"ok": True, "resident_on_close": resident_on_close}

    def set_window_state(self, action: str) -> dict:
        if action not in ("minimize", "restore"):
            return {"ok": False, "error": "不支持的窗口操作"}
        if self._window is None:
            return {"ok": False, "error": "Dashboard 窗口尚未就绪"}
        try:
            if action == "minimize":
                self._window.minimize()
            else:
                self._window.restore()
                self._window.show()
            return {"ok": True, "action": action}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def launch_engine(self) -> dict:
        """保证后台服务在线，并启动自动化核心"""
        status = self.get_engine_status()
        if status.get("api_alive"):
            if status.get("engine_state") in ("running", "starting"):
                return {"ok": True, **status}
            return self._auth_request("/api/engine/start")

        if getattr(sys, "frozen", False):
            try:
                import subprocess
                executable_dir = os.path.dirname(sys.executable)
                current = os.path.normcase(os.path.abspath(sys.executable))
                sibling_names = (
                    ("NotmyFault.exe", "engine.exe")
                    if os.name == "nt"
                    else ("NotmyFault", "engine", "notmyfault-engine")
                )
                sibling = next(
                    (
                        candidate
                        for candidate in (
                            os.path.join(executable_dir, name)
                            for name in sibling_names
                        )
                        if os.path.isfile(candidate)
                        and os.path.normcase(os.path.abspath(candidate)) != current
                    ),
                    None,
                )
                if sibling:
                    command = [sibling]
                elif os.path.exists(os.path.join(PROJECT_ROOT, "engine.py")):
                    command = [sys.executable, "--engine"]
                else:
                    return {
                        "ok": False,
                        "error": "打包目录中缺少 NotmyFault 引擎入口",
                    }
                subprocess.Popen(
                    command,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except Exception as e:
                return {"ok": False, "error": str(e)}
        else:
            engine_entry = os.path.join(PROJECT_ROOT, "engine.py")
            if not os.path.exists(engine_entry):
                return {"ok": False, "error": f"找不到 {engine_entry}"}
            try:
                from notmyfault.platform.platform_support import launch_python_entry

                launch_python_entry(engine_entry)
            except Exception as e:
                return {"ok": False, "error": str(e)}

        # 启动与令牌文件发布均为异步，bridge 在这里统一等待让 Vue 只维护一套状态
        deadline = time.monotonic() + 15
        last_error = ""
        while time.monotonic() < deadline:
            status = self.get_engine_status()
            if status.get("api_alive"):
                return {"ok": True, **status}
            last_error = status.get("error", "")
            time.sleep(0.25)
        return {"ok": False, "error": last_error or "后台服务启动超时"}

    def get_config(self) -> dict:
        return self.request_api("/api/rules", value_encoding="typed-v1")

    def save_config(self, rules: list, admin_key_password: str = "", value_encoding: str = "") -> dict:
        return self.request_api("/api/rules", "PUT", {
            "rules": rules, "admin_key_password": admin_key_password,
        }, value_encoding=value_encoding)

    def _get_api_token(self) -> str:
        try:
            with open(self._paths.api_token_file, "r") as f:
                return f.read().strip()
        except (OSError, IOError):
            return ""

    def _auth_request(
        self,
        path: str,
        method: str = "POST",
        data: dict = None,
        timeout: float = 5,
        value_encoding: str = "",
    ) -> dict:
        """发送带认证的 HTTP 请求，认证失败时重读令牌并重试一次"""
        last_error = ""
        for attempt in range(2):
            token = self._get_api_token()
            try:
                body = json.dumps(data).encode("utf-8") if data is not None else None
                req = urllib.request.Request(
                    f"{API}{path}",
                    data=body,
                    method=method,
                )
                if token:
                    req.add_header("Authorization", f"Bearer {token}")
                if data is not None:
                    req.add_header("Content-Type", "application/json")
                if value_encoding:
                    req.add_header("X-NMF-Value-Encoding", value_encoding)
                with self._http_opener.open(req, timeout=timeout) as response:
                    return json.loads(response.read())
            except urllib.error.HTTPError as e:
                detail = e.read().decode("utf-8", errors="replace")
                try:
                    error_payload = json.loads(detail)
                except (TypeError, ValueError):
                    error_payload = {}
                if not isinstance(error_payload, dict):
                    error_payload = {}
                last_error = error_payload.get("error") or f"HTTP {e.code}: {detail}"
                if e.code == 403 and attempt == 0:
                    time.sleep(0.05)
                    continue
                return {
                    **error_payload,
                    "ok": False,
                    "error": last_error,
                    "status": e.code,
                    "token_found": bool(token),
                }
            except Exception as e:
                return {
                    "ok": False,
                    "error": str(e),
                    "status": 0,
                    "token_found": bool(token),
                }
        return {"ok": False, "error": last_error, "status": 403}

    def request_api(self, path: str, method: str = "GET", data: dict = None, value_encoding: str = "") -> dict:
        """通过 pywebview bridge 转发 Dashboard 的 JSON API 请求"""
        if not isinstance(path, str) or not path.startswith("/api/"):
            return {"ok": False, "error": "无效的 API 路径", "status": 400}
        timeout = 125 if path == "/api/rules/draft/ai" else 30
        return self._auth_request(path, method.upper(), data, timeout=timeout, value_encoding=value_encoding)

    def get_engine_status(self) -> dict:
        result = self._auth_request("/api/engine/status", "GET")
        if result.get("api_alive"):
            return result
        return {
            "api_alive": False,
            "engine_running": False,
            "engine_state": "offline",
            "error": result.get("error", "后台服务未运行"),
        }

    def get_api_token(self) -> str:
        return self._get_api_token()

    def get_platform_service_status(self) -> dict:
        from notmyfault.platform.linux.service_install import status

        return status()

    def install_platform_service(self) -> dict:
        from notmyfault.platform.linux.service_install import install

        return install()

    def get_auto_start(self) -> dict:
        try:
            if sys.platform == "win32":
                from notmyfault.host.tray import _is_auto_start_enabled
                enabled = _is_auto_start_enabled()
            else:
                from notmyfault.platform.platform_support import linux_autostart_path
                enabled = linux_autostart_path().exists()
            return {"ok": True, "enabled": enabled}
        except Exception as error:
            return {"ok": False, "error": str(error)}

    def set_auto_start(self, enabled: bool) -> dict:
        if not isinstance(enabled, bool):
            return {"ok": False, "error": "开机启动选项必须是布尔值"}
        try:
            if sys.platform == "win32":
                from notmyfault.host.tray import _register_auto_start, _unregister_auto_start
                saved = (_register_auto_start if enabled else _unregister_auto_start)()
            else:
                from notmyfault.platform.platform_support import set_linux_autostart
                saved = set_linux_autostart(enabled, PROJECT_ROOT)
            if not saved:
                return {"ok": False, "error": "无法保存开机启动设置，请重试"}
            return {"ok": True, "enabled": enabled}
        except Exception as error:
            return {"ok": False, "error": str(error)}

    def select_folder(self, initial_path: str = "") -> str:
        """通过桌面窗口选择本地目录并返回路径"""
        if self._window is None:
            return ""
        try:
            import webview

            result = self._window.create_file_dialog(
                webview.FOLDER_DIALOG,
                directory=initial_path if os.path.isdir(initial_path) else "",
            )
            return result[0] if result else ""
        except Exception:
            return ""

    def stop_engine(self) -> dict:
        return self._auth_request("/api/engine/stop")

    def shutdown_engine(self) -> dict:
        """彻底退出引擎进程"""
        return self._auth_request("/api/engine/shutdown")

    def read_log_entries(self, lines: int = 500) -> list:
        return self._logs.entries(lines)

    def read_log_raw(self, lines: int = 300) -> str:
        return self._logs.raw(lines)

    def list_log_files(self) -> list:
        return self._logs.list_files()

    def read_log_file_entries(self, name: str, lines: int = 600) -> list:
        return self._logs.entries(lines, name)


class _DashboardStaticHandler(http.server.SimpleHTTPRequestHandler):
    def end_headers(self):
        path = urllib.parse.urlsplit(self.path).path
        if path.startswith("/assets/") and re.search(r"-[A-Za-z0-9_-]{8,}\.[^/]+$", path):
            self.send_header("Cache-Control", "public, max-age=31536000, immutable")
        else:
            self.send_header("Cache-Control", "no-store, max-age=0")
        super().end_headers()


class _DashboardStaticHTTPServer(http.server.ThreadingHTTPServer):
    allow_reuse_address = False

    def server_bind(self):
        if os.name == "nt":
            self.socket.setsockopt(
                socket.SOL_SOCKET,
                socket.SO_EXCLUSIVEADDRUSE,
                1,
            )
        super().server_bind()


def _start_static_server(directory, port=DASHBOARD_PORT):
    """pywebview 从 file:// 加载 ES 模块会被 CORS 拦截，因此用本地 HTTP 服务托管并在端口占用时递增重试"""
    Handler = functools.partial(_DashboardStaticHandler, directory=directory)
    for p in range(port, port + 20):
        try:
            httpd = _DashboardStaticHTTPServer(("127.0.0.1", p), Handler)
            httpd.daemon_threads = True
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            version = int(os.path.getmtime(os.path.join(directory, "index.html")))
            return httpd, f"http://127.0.0.1:{p}/?v={version}"
        except OSError:
            continue
    return None, None


def _ensure_dashboard_build():
    """源码或构建配置比 index.html 新时重新构建，发行包直接使用随包产物。"""
    from notmyfault.application_paths import is_deb_installation

    project = Path(PROJECT_ROOT)
    root = project / "dashboard"
    index = root / "dist" / "index.html"
    if getattr(sys, "frozen", False) or is_deb_installation(project):
        return index.is_file()
    if index.is_file():
        inputs = [root / name for name in (
            "index.html", "package.json", "package-lock.json", "vite.config.js",
        )]
        inputs.append(root.parent / "notmyfault" / "version.py")
        for directory in (root / "src", root / "public"):
            inputs.append(directory)
            if directory.is_dir():
                inputs.extend(directory.rglob("*"))
        built_at = index.stat().st_mtime_ns
        if all(path.stat().st_mtime_ns <= built_at for path in inputs if path.exists()):
            return True
    npm = os.path.join(PROJECT_ROOT, "dashboard")
    if not os.path.exists(os.path.join(npm, "package.json")):
        return False
    print("[Dashboard] 构建产物缺失或已过期，自动 npm run build...")
    try:
        import subprocess
        result = subprocess.run(
            [shutil.which("npm") or "npm", "run", "build"],
            cwd=npm,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
        if result.returncode == 0:
            print("[Dashboard] npm run build 成功")
            return index.is_file()
        print(f"[Dashboard] npm run build 失败 (code={result.returncode}): {result.stderr.strip()[:200]}")
    except FileNotFoundError:
        print("[Dashboard] npm 未安装，无法自动构建")
    except subprocess.TimeoutExpired:
        print("[Dashboard] npm run build 超时")
    except Exception as e:
        print(f"[Dashboard] npm run build 异常: {e}")
    return False


def _resolve_dashboard_url():
    """准备构建产物和静态服务器并返回 Dashboard 地址"""
    dist = os.path.join(PROJECT_ROOT, "dashboard", "dist")
    if not _ensure_dashboard_build():
        return None, None
    if os.path.isdir(dist) and os.path.exists(os.path.join(dist, "index.html")):
        httpd, url = _start_static_server(dist)
        if url:
            return url, httpd
    return None, None

def main():
    if sys.platform.startswith("linux"):
        from notmyfault.platform.platform_support import restore_snap_host_environ

        restore_snap_host_environ()
        _patch_qt_permission_policy()

    preload = threading.Thread(target=_preload_webview, name="webview-preload", daemon=True)
    preload.start()

    from notmyfault.application_paths import ApplicationPaths

    paths = ApplicationPaths.default()
    try:
        control_server, show_requested, quit_requested, control_secret = (
            _claim_dashboard_instance(paths.dashboard_control_token_file)
        )
    except RuntimeError as error:
        print(f"[Dashboard] {error}", file=sys.stderr)
        if os.name == "nt":
            try:
                import ctypes
                ctypes.windll.user32.MessageBoxW(
                    None,
                    str(error),
                    "NotmyFault Dashboard",
                    0x10,
                )
            except Exception:
                pass
        return
    if control_server is None:
        return

    static_httpd = None
    try:
        if os.name == "nt":
            # 每次启动都调用协议注册器，注册器内部保持幂等
            try:
                from Win_toaster.AUMID_Register import register_protocol
                register_protocol()
            except Exception:
                pass

        dashboard_url, static_httpd = _resolve_dashboard_url()
        if not dashboard_url:
            print("[Dashboard] 找不到 dashboard/dist 构建产物", file=sys.stderr)
            return
        if "--first-run" in sys.argv:
            dashboard_url += "&first_run=1"

        preload.join()
        import webview

        api = DashboardAPI(paths)

        window = webview.create_window(
            title="NotmyFault",
            url=dashboard_url,
            js_api=api,
            width=960,
            height=720,
            min_size=(640, 480),
            confirm_close=False,
            background_color='#1b1b21',
        )
        api._window = window

        def watch_show_requests():
            while True:
                show_requested.wait()
                show_requested.clear()
                try:
                    window.restore()
                    window.show()
                except Exception:
                    pass

        threading.Thread(target=watch_show_requests, daemon=True).start()

        def watch_quit_requests():
            quit_requested.wait()
            try:
                window.destroy()
            except Exception as error:
                print(f"[Dashboard] 关闭窗口失败: {error}", file=sys.stderr)

        threading.Thread(target=watch_quit_requests, daemon=True).start()

        if os.name == "nt":
            try:
                import ctypes
                ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
                    "notmyfault.dashboard"
                )
            except Exception:
                pass

        def on_closing():
            print("[Dashboard] 窗口正在关闭...")
            if quit_requested.is_set():
                return
            if os.name == "nt":
                try:
                    import ctypes

                    if ctypes.windll.user32.GetSystemMetrics(0x2000):
                        return
                except Exception as error:
                    print(f"[Dashboard] 无法检查 Windows 关机状态: {error}", file=sys.stderr)
                    return
            with api._dashboard_settings_lock:
                if not api._dashboard_settings["resident_on_close"]:
                    return
            window.hide()
            print("[Dashboard] 窗口已隐藏")
            return False
        window.events.closing += on_closing
        window.events.closed += lambda: print("[Dashboard] 窗口已关闭")

        try:
            webview_options = {
                "private_mode": False,
                "storage_path": str(paths.config_dir / "dashboard-webview"),
            }
            if sys.platform.startswith("linux"):
                webview.start(gui="qt", **webview_options)
            else:
                webview.start(**webview_options)
        except KeyboardInterrupt:
            pass
        print("[Dashboard] 已退出")
    finally:
        try:
            if static_httpd is not None:
                try:
                    static_httpd.shutdown()
                finally:
                    static_httpd.server_close()
        finally:
            try:
                control_server.shutdown()
            finally:
                try:
                    control_server.server_close()
                finally:
                    _remove_control_secret(
                        paths.dashboard_control_token_file,
                        control_secret,
                    )


if __name__ == "__main__":
    if "--engine" in sys.argv:
        engine_entry = os.path.join(PROJECT_ROOT, "engine.py")
        if not os.path.exists(engine_entry):
            raise SystemExit("找不到 engine.py 引擎入口")
        import runpy
        runpy.run_path(engine_entry, run_name="__main__")
    else:
        if "--protocol" in sys.argv:
            print("[Dashboard] 通过协议启动")
        main()
