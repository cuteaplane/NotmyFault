import sys
import os
import signal
import socket
import threading
import time
from datetime import datetime
PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)
from notmyfault.platform.platform_support import (
    launch_python_entry,
    restore_snap_host_environ,
)
if sys.platform.startswith("linux"):
    restore_snap_host_environ()


_DASHBOARD_CONTROL_PORT = 19197
_DASHBOARD_SHOW = b"NMF_DASHBOARD_SHOW_V2"
_DASHBOARD_QUIT = b"NMF_DASHBOARD_QUIT_V2"
_DASHBOARD_OK = b"NMF_DASHBOARD_OK_V1"


def _send_dashboard_command(command: bytes) -> bool:
    from notmyfault.application_paths import ApplicationPaths

    try:
        token = (
            ApplicationPaths.default()
            .dashboard_control_token_file.read_text(encoding="utf-8")
            .strip()
        )
        if len(token) != 64:
            return False
        int(token, 16)
        with socket.create_connection(
            ("127.0.0.1", _DASHBOARD_CONTROL_PORT), timeout=1
        ) as client:
            client.settimeout(1)
            client.sendall(token.encode("ascii") + b" " + command + b"\n")
            return client.makefile("rb").readline(64).rstrip(b"\r\n") == _DASHBOARD_OK
    except (OSError, UnicodeError, ValueError):
        return False


def _open_dashboard():
    if _send_dashboard_command(_DASHBOARD_SHOW):
        return
    dashboard_entry = os.path.join(PROJECT_ROOT, "dashboard.py")
    if os.path.exists(dashboard_entry):
        try:
            launch_python_entry(dashboard_entry)
            return
        except Exception:
            pass
    print("[Dashboard] 找不到可启动的 Dashboard 入口", file=sys.stderr)


if (
    __name__ == "__main__"
    and "--dashboard" in sys.argv
    and "--enable-autostart" not in sys.argv
    and "--disable-autostart" not in sys.argv
):
    _open_dashboard()
    raise SystemExit(0)


from notmyfault.host.app import create_engine
from notmyfault.application_paths import ApplicationPaths
from notmyfault.config import SignedConfigStore
from notmyfault.host.api_server import create_api_server
from notmyfault.host.api.auth import ApiTokenStore
from notmyfault.host.api.events import EventBroker
from notmyfault.host.api.plugin_installation import (
    PendingPreviewStore,
    PluginFileSystem,
    PluginTemporaryStorage,
)
from notmyfault.host.plugin_registry import PluginRegistryClient
from notmyfault.core.run_history import RunHistory
from notmyfault.security.api_key_store import AIKeyStore
from notmyfault.core.logging import init_session_log
from notmyfault.core.runtime_controller import RuntimeController


# 托盘模块导入失败时仍可运行引擎
try:
    if os.name == "nt":
        from notmyfault.host.tray import TrayIcon
        _HAS_TRAY = True
    else:
        from notmyfault.host.tray_linux import TrayIcon, is_tray_supported
        _HAS_TRAY = is_tray_supported()
except Exception:
    _HAS_TRAY = False


def setup_logging(log_dir: str) -> str:
    """创建带时间戳的会话日志，保留最近 7 个文件"""
    log_path = init_session_log(log_dir)
    log_fp = open(log_path, "a", encoding="utf-8", buffering=1)

    # 多线程同时写日志时用同一把锁让时间戳和内容保持在同一行
    _log_io_lock = threading.Lock()

    class _TimestampWriter:
        """在每行前面插入时间戳，同时写到文件和原始 stdout"""
        def __init__(self, file, orig, lock):
            self.file = file
            self.orig = orig
            self._lock = lock
            self._pending = True  # 下一行需要写时间戳

        def _write_terminal(self, text: str) -> None:
            if self.orig is not None:
                try:
                    self.orig.write(text)
                except OSError:
                    self.orig = None

        def write(self, text: str):
            if not text:
                return
            with self._lock:
                ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                for i, line in enumerate(text.splitlines(True)):
                    if i == 0 and not self._pending:
                        self.file.write(line)
                        self._write_terminal(line)
                    elif line.strip():
                        prefix = f"[{ts}] "
                        self.file.write(prefix + line)
                        self._write_terminal(prefix + line)
                        self._pending = False
                    else:
                        self.file.write(line)
                        self._write_terminal(line)
                    if line.endswith("\n"):
                        self._pending = True
                self._flush()

        def isatty(self) -> bool:
            return False  # 日志文件不是终端，uvicorn 不需要输出颜色

        def _flush(self) -> None:
            self.file.flush()
            if self.orig is not None:
                try:
                    self.orig.flush()
                except OSError:
                    self.orig = None

        def flush(self):
            with self._lock:
                self._flush()

    sys.stdout = _TimestampWriter(log_fp, sys.__stdout__, _log_io_lock)
    sys.stderr = _TimestampWriter(log_fp, sys.__stderr__, _log_io_lock)
    print(f"[Log] 会话日志: {log_path}")
    print(f"[Log] Welcome to NotmyFault!")
    return log_path






class EngineRunner:
    """桌面后台连接运行时、HTTP API、托盘与进程"""

    def __init__(self, paths, store, engine_factory=create_engine):
        self._paths = paths
        self._store = store
        self._api = None
        self._run_history = None
        self._tray = None
        self._api_socket = None
        self._force_exit_armed = threading.Event()
        self._shutdown_lock = threading.Lock()
        self._shutdown_deadline = None
        self._cleanup_lock = threading.Lock()
        self._cleanup_done = threading.Event()
        self._worker_shutdown_lock = threading.Lock()
        self._runtime = RuntimeController(
            lambda on_event=None: engine_factory(
                store=self._store,
                on_event=on_event,
            ),
            failure_listener=self._handle_engine_failure,
        )
        self._runtime.add_state_listener(self._handle_engine_state)

        signal.signal(signal.SIGINT, self._signal_handler)
        signal.signal(signal.SIGTERM, self._signal_handler)

    @property
    def engine_running(self) -> bool:
        return self._runtime.running

    @property
    def engine_state(self) -> str:
        return self._runtime.state

    @property
    def shutdown_event(self):
        return self._runtime.shutdown_event

    @property
    def engine_thread(self):
        return self._runtime.engine_thread

    @property
    def current_engine(self):
        return self._runtime.current_engine

    @property
    def last_error(self):
        """返回上次引擎启动或运行失败的原因，供 Dashboard 展示"""
        return self._runtime.status().last_error

    def _signal_handler(self, signum, frame):
        print(f"\n[Engine] 收到关闭信号 ({signum})，正在关闭...")
        self._runtime.request_stop()

    def _handle_engine_state(self, state: str) -> None:
        if self._tray:
            self._tray.set_engine_state(state)
        if self._api:
            self._api.publish_event("engine_state_changed", {"state": state})

    def _handle_engine_failure(self, error: Exception) -> None:
        if self._tray:
            self._tray.show_balloon("引擎异常", f"引擎线程崩溃: {error}", 3)
        try:
            from notmyfault.host.alert import alert_user
            alert_user("引擎异常退出", f"引擎线程崩溃: {error}", open_dashboard=True)
        except Exception:
            pass

    def start_engine(self) -> bool:
        """启动引擎线程并返回是否创建新线程，停机线程未收尾时返回 False"""
        return self._runtime.start()

    def stop_engine(self) -> bool:
        return self._runtime.stop(timeout=5)

    def _toggle_engine(self):
        if self.engine_state == "running":
            self.stop_engine()
        elif self.engine_state == "stopped":
            self.start_engine()
        else:
            print(f"[Tray] 引擎正处于 {self.engine_state}，忽略重复切换")

    def _tray_exit(self):
        """退出时依次关闭引擎、HTTP 服务、Dashboard 和进程"""
        print("[Tray] 用户请求退出")
        self.request_process_shutdown()
        _send_dashboard_command(_DASHBOARD_QUIT)

    def _remaining_shutdown_time(self) -> float:
        with self._shutdown_lock:
            deadline = self._shutdown_deadline
        if deadline is None:
            return 15.0
        return max(0.0, deadline - time.monotonic())

    def _shutdown_workers(self) -> None:
        if not self._worker_shutdown_lock.acquire(blocking=False):
            return
        try:
            from notmyfault.core import plugin_worker

            plugin_worker.shutdown_all()
        except Exception as error:
            print(f"[Cleanup] 插件 worker 清理失败: {error}", file=sys.stderr)
        finally:
            self._worker_shutdown_lock.release()

    def _force_shutdown(self, deadline: float) -> None:
        remaining = max(0.0, deadline - time.monotonic())
        if remaining:
            time.sleep(remaining)
        if self._cleanup_done.is_set():
            return
        self._shutdown_workers()
        self._remove_api_token_file()
        if self._run_history is not None:
            try:
                self._run_history.flush(timeout=0.5)
            except Exception:
                pass
        os._exit(0)

    def _remove_api_token_file(self) -> None:
        try:
            self._paths.api_token_file.unlink()
        except FileNotFoundError:
            pass
        except OSError as error:
            print(f"[Cleanup] 删除 API 令牌失败: {error}", file=sys.stderr)

    def request_process_shutdown(self, force_after: float = 15) -> None:
        """统一取消运行任务并按一个绝对截止时间关闭进程。"""
        with self._shutdown_lock:
            if self._shutdown_deadline is None:
                self._shutdown_deadline = time.monotonic() + max(0.0, force_after)
            deadline = self._shutdown_deadline
            if not self._force_exit_armed.is_set():
                self._force_exit_armed.set()
                threading.Thread(
                    target=self._force_shutdown,
                    args=(deadline,),
                    daemon=True,
                    name="process-force-shutdown",
                ).start()

        try:
            self._runtime.request_stop()
        except Exception as error:
            print(f"[Cleanup] 引擎取消失败: {error}", file=sys.stderr)
        if self._api:
            try:
                self._api.stop()
            except Exception as error:
                print(f"[Cleanup] API 停止失败: {error}", file=sys.stderr)
        self._remove_api_token_file()
        if self._tray:
            try:
                self._tray.stop()
            except Exception as error:
                print(f"[Cleanup] 托盘停止失败: {error}", file=sys.stderr)
        self._shutdown_workers()

    @staticmethod
    def _check_already_running(port: int = 19198) -> bool:
        """连接本地端口判断是否已有实例运行"""
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.settimeout(0.5)
                s.connect(("127.0.0.1", port))
            return True

        except (socket.error, OSError):
            return False

    @staticmethod
    def _claim_api_socket(port: int = 19198):
        """在启动触发器前独占 API 端口"""
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                listener.setsockopt(
                    socket.SOL_SOCKET,
                    socket.SO_EXCLUSIVEADDRUSE,
                    1,
                )
            elif sys.platform.startswith("linux"):
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind(("127.0.0.1", port))
            listener.listen(128)
            return listener
        except OSError:
            listener.close()
            raise

    def run(self):
        log_dir = str(self._paths.logs_dir)
        log_path = setup_logging(log_dir)

        print("=" * 50)
        print(" 拉起 NotmyFault Engine ......")
        print("=" * 50)
        print(f"  日志目录: {log_dir}")
        print(f"  当前日志: {log_path}")

        # 先独占监听端口再启动引擎，先调用 connect() 再 bind() 会让两个实例同时通过检查
        try:
            self._api_socket = self._claim_api_socket()
        except OSError as error:
            print(f"[Engine] 无法监听 127.0.0.1:19198: {error}", file=sys.stderr)
            if self._check_already_running():
                try:
                    print("[Engine] 已有实例或其他服务占用 127.0.0.1:19198，拒绝重复启动")
                    print("[Engine] 拉起 Dashboard ......")
                    _open_dashboard()
                except Exception as e:
                    print(f"[Alert] 拉起 Dashboard 失败: {e}", file=sys.stderr)
                    print(
                        "[Engine] 无法独占 127.0.0.1:19198，拒绝启动",
                        file=sys.stderr,
                    )
            else:
                from notmyfault.host.alert import alert_user

                alert_user("NotmyFault 启动失败", f"无法监听 127.0.0.1:19198: {error}", open_dashboard=False)
                raise SystemExit(1) from error
            return

        try:
            api_token_store = ApiTokenStore(self._paths.api_token_file, rotate=True)
            ai_key_store = AIKeyStore(self._paths.ai_api_key_file)
            run_history = RunHistory(str(self._paths.run_history_file))
            self._run_history = run_history
            event_broker = EventBroker(run_history)
            self._api = create_api_server(
                engine_runner=self,
                store=self._store,
                paths=self._paths,
                token_store=api_token_store,
                ai_key_store=ai_key_store,
                plugin_file_system=PluginFileSystem(),
                pending_previews=PendingPreviewStore(),
                plugin_temporary_storage=PluginTemporaryStorage(),
                plugin_registry=PluginRegistryClient(),
                run_history=run_history,
                event_broker=event_broker,
            )
            self._runtime.set_event_sink(self._api.publish_event)

            if _HAS_TRAY:
                try:
                    self._tray = TrayIcon(
                        on_open_dashboard=_open_dashboard,
                        on_toggle_engine=self._toggle_engine,
                        on_exit=self._tray_exit,
                    )
                    self._tray.start()
                    self._tray.set_engine_state(self.engine_state)
                    print("[Tray] 系统托盘图标已启动")
                except Exception as error:
                    print(f"[Tray] 托盘启动失败: {error}", file=sys.stderr)
                    if self._tray is not None:
                        try:
                            self._tray.stop()
                        except Exception as stop_error:
                            print(f"[Tray] 托盘清理失败: {stop_error}", file=sys.stderr)
                    self._tray = None

            print("[启动] 启动主引擎...")
            self.start_engine()

            # serve 会一直运行到 uvicorn 退出
            self._api.serve(
                host="127.0.0.1",
                port=19198,
                sockets=[self._api_socket],
            )
        except KeyboardInterrupt:
            print("\n[Engine] 手动中断")
        except Exception as e:
            print(f"\n[Engine] 启动或 HTTP 服务异常: {e}")
            import traceback
            traceback.print_exc()
        finally:
            self._cleanup()

    def _cleanup(self):
        if self._cleanup_done.is_set() or not self._cleanup_lock.acquire(blocking=False):
            return
        print("\n[Cleanup] 正在关闭...")
        try:
            self.request_process_shutdown()
            try:
                stopped = self._runtime.stop(timeout=self._remaining_shutdown_time())
            except Exception as error:
                stopped = False
                print(f"[Cleanup] 引擎收尾失败: {error}", file=sys.stderr)
            if not stopped:
                print("[Cleanup] 引擎动作仍未退出，已安排强制终止", file=sys.stderr)
            if self._run_history is not None:
                try:
                    if not self._run_history.flush(
                        timeout=self._remaining_shutdown_time()
                    ):
                        print("[Cleanup] 运行历史写入超时", file=sys.stderr)
                except Exception as error:
                    print(f"[Cleanup] 运行历史落盘失败: {error}", file=sys.stderr)
            if self._api_socket is not None:
                try:
                    self._api_socket.close()
                except OSError:
                    pass
                self._api_socket = None
            print("[Cleanup] Done! ")
            print(f"--- 引擎关闭! {datetime.now().isoformat()} ---")
        finally:
            self._cleanup_done.set()
            self._cleanup_lock.release()


def main():
    # 主进程拒绝管理员令牌，插件提权统一走 notmyfault.security.sudo 授权
    from notmyfault.security.security import is_admin_process
    if is_admin_process():
        elevation_channel = "弹出 UAC 授权" if os.name == "nt" else "通过系统管理员认证窗口授权"
        print(
            "[Engine] [!!] NotmyFault 不允许以管理员身份启动：请用普通用户权限运行"
            f"插件需要提权时将通过{elevation_channel}",
            file=sys.stderr,
        )
        raise SystemExit(1)
    paths = ApplicationPaths.default()
    store = SignedConfigStore(paths)
    runner = EngineRunner(paths, store)
    runner.run()


if __name__ == "__main__":
    if "--enable-autostart" in sys.argv or "--disable-autostart" in sys.argv:
        if os.name == "nt":
            raise SystemExit("出于安全考虑，请通过 Windows 托盘菜单管理开机自启")
        from notmyfault.platform.platform_support import set_linux_autostart
        enabled = "--enable-autostart" in sys.argv
        set_linux_autostart(enabled, PROJECT_ROOT)
        print("已启用开机自启" if enabled else "已关闭开机自启")
    else:
        main()
