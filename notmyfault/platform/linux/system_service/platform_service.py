import json
import os
import shutil
import socket
import struct
import subprocess
from pathlib import Path

_VERSION = 1
_MESSAGE_LIMIT = 4096
_BACKLIGHT = Path("/sys/class/backlight")
_COMMAND_ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"}
_GRANTS = {
    "display.brightness": "BRIGHTNESS_UIDS",
    "power.profile": "POWER_PROFILE_UIDS",
    "power.shutdown": "SHUTDOWN_UIDS",
    "power.restart": "RESTART_UIDS",
    "power.sleep": "SLEEP_UIDS",
    "power.hibernate": "HIBERNATE_UIDS",
}
_POWER_COMMANDS = {
    "power.shutdown": "poweroff",
    "power.restart": "reboot",
    "power.sleep": "suspend",
    "power.hibernate": "hibernate",
}
_PROFILES = {"balanced", "performance", "power-saver"}


def _allowed(uid, operation):
    return str(uid) in os.environ.get(_GRANTS[operation], "").split()


def _backlight():
    selected = os.environ.get("BACKLIGHT_DEVICE")
    devices = [
        device for device in _BACKLIGHT.glob("*")
        if (not selected or device.name == selected)
        and (device / "max_brightness").is_file()
        and (device / "brightness").is_file()
    ]
    return devices[0] if len(devices) == 1 else None


def _resource(operation):
    if operation == "display.brightness":
        return _backlight()
    tool = "powerprofilesctl" if operation == "power.profile" else "systemctl"
    return shutil.which(tool, path=_COMMAND_ENV["PATH"])


def _set_brightness(device, percent):
    maximum = int((device / "max_brightness").read_text(encoding="ascii"))
    if maximum <= 0:
        raise ValueError("背光设备未返回有效的最大亮度")
    level = (maximum * percent + 50) // 100
    path = device / "brightness"
    path.write_text(f"{level}\n", encoding="ascii")
    return [int(path.read_text(encoding="ascii")), maximum]


def _run_command(args):
    result = subprocess.run(
        args, timeout=10, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE, encoding="utf-8", errors="replace", env=_COMMAND_ENV,
        check=False,
    )
    if result.returncode:
        raise RuntimeError(result.stderr.strip()[-384:] or f"退出码 {result.returncode}")
    return True


def _error(kind, reason):
    return {"error": kind, "reason": reason}


def _dispatch(uid, request):
    if (not isinstance(request, dict) or type(request.get("version")) is not int
            or request["version"] != _VERSION):
        return _error("invalid", "NotmyFault Platform 协议版本无效")
    operation = request.get("operation")
    value = request.get("value")
    if operation == "status":
        return {"result": [
            name for name in _GRANTS if _allowed(uid, name) and _resource(name)
        ]}
    if not isinstance(operation, str) or operation not in _GRANTS:
        return _error("invalid", "未知的 NotmyFault Platform 操作")
    if not _allowed(uid, operation):
        return _error("permission_denied", "系统管理员未给当前用户授予此操作")
    if operation == "display.brightness":
        if type(value) is not int or not 0 <= value <= 100:
            return _error("invalid", "亮度必须是 0–100 的整数")
    elif operation == "power.profile":
        if not isinstance(value, str) or value not in _PROFILES:
            return _error("invalid", "未知的电源档位")
    elif value is not None:
        return _error("invalid", "系统电源操作不接收附加参数")

    resource = _resource(operation)
    if resource is None:
        return _error("unavailable", "对应的系统依赖或背光设备不可用")
    print(f"uid={uid} operation={operation}", flush=True)
    if operation == "display.brightness":
        result = _set_brightness(resource, value)
    elif operation == "power.profile":
        result = _run_command([resource, "set", value])
    else:
        result = _run_command([
            resource, "--check-inhibitors=yes", "--no-ask-password", "--no-block",
            _POWER_COMMANDS[operation],
        ])
    return {"result": result}


def serve(connection):
    connection.settimeout(1)
    credentials = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
    _, uid, _ = struct.unpack("iII", credentials)
    packet = connection.recv(_MESSAGE_LIMIT + 1)
    if not packet:
        return
    try:
        if len(packet) > _MESSAGE_LIMIT:
            raise ValueError
        request = json.loads(packet.decode("utf-8"))
    except (ValueError, RecursionError):
        reply = _error("invalid", "NotmyFault Platform 请求格式无效")
    else:
        try:
            reply = _dispatch(uid, request)
        except subprocess.TimeoutExpired:
            reply = _error("failed", "NotmyFault Platform 操作超时")
        except (OSError, ValueError, RuntimeError) as error:
            reply = _error("failed", str(error))
    response = json.dumps({"version": _VERSION, **reply}, ensure_ascii=False)
    connection.sendall(response.encode("utf-8"))


if __name__ == "__main__":
    if os.geteuid() != 0:
        raise SystemExit("NotmyFault Platform 系统服务必须由 root 启动")
    with socket.socket(fileno=0) as connection:
        try:
            serve(connection)
        except (TimeoutError, ConnectionError):
            pass
