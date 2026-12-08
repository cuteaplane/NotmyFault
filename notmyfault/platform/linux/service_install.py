from pathlib import Path
import subprocess
import sys
from threading import Lock

_HELPER = Path("/usr/lib/notmyfault/install-platform-service")
_PKEXEC = Path("/usr/bin/pkexec")
_SYSTEMCTL = "/usr/bin/systemctl"
_SOCKET = "notmyfault-platform.socket"
_SYSTEMD = Path("/run/systemd/system")
_INSTALL_LOCK = Lock()


def status() -> dict:
    if not sys.platform.startswith("linux"):
        return {"supported": False}
    result = {"supported": True, "active": False, "can_install": False}
    if not _SYSTEMD.is_dir():
        return {**result, "detail": "当前系统未运行 systemd。"}
    try:
        active = subprocess.run(
            [_SYSTEMCTL, "is-active", "--quiet", _SOCKET], timeout=3, check=False,
        ).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return {**result, "detail": "无法读取系统服务状态。"}
    if active:
        return {**result, "active": True, "detail": "服务已启用。使用权限仍由管理员单独配置。"}
    if not _HELPER.is_file() or not _PKEXEC.is_file():
        return {**result, "detail": "请先安装 NotmyFault 的 Linux .deb 包和 Polkit。"}
    return {**result, "can_install": True, "detail": "需要管理员授权。安装不会授予亮度或电源操作权限。"}


def install() -> dict:
    if not _INSTALL_LOCK.acquire(blocking=False):
        return {"ok": False, "error": "系统服务正在安装。"}
    try:
        current = status()
        if current.get("active"):
            return {"ok": True}
        if not current.get("can_install"):
            return {"ok": False, "error": current.get("detail", "当前平台不支持安装系统服务。")}
        notify = subprocess.run(
            [str(_PKEXEC), "--disable-internal-agent", str(_HELPER)],
            capture_output=True, text=True, errors="replace", check=False,
        )
        if notify.returncode == 126:
            return {"ok": False, "cancelled": True}
        if notify.returncode == 127:
            return {"ok": False, "error": notify.stderr.strip() or "未取得管理员授权。"}
        if notify.returncode:
            return {"ok": False, "error": notify.stderr.strip() or "系统服务安装失败。"}
        if not status().get("active"):
            return {"ok": False, "error": "安装助手已退出，但系统服务未启动。"}
        return {"ok": True}
    except OSError as error:
        return {"ok": False, "error": str(error)}
    finally:
        _INSTALL_LOCK.release()
