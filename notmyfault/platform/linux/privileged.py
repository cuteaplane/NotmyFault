from __future__ import annotations

import json
import socket
import struct

from notmyfault.platform.errors import BackendFailedError, BackendInvalidError

BACKEND = "NotmyFault Platform"
_SOCKET = "/run/notmyfault-platform.sock"
_VERSION = 1
_MESSAGE_LIMIT = 4096


def call(operation: str, value=None):
    request = json.dumps({"version": _VERSION, "operation": operation, "value": value})
    try:
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    except OSError:
        return None
    with connection:
        connection.settimeout(1)
        try:
            connection.connect(_SOCKET)
        except OSError:
            return None

        connection.settimeout(2 if operation == "status" else 14)
        try:
            credentials = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            _, uid, _ = struct.unpack("iII", credentials)
            if uid != 0:
                raise BackendFailedError(f"{BACKEND} 套接字不属于系统服务")
            connection.sendall(request.encode("utf-8"))
            packet = connection.recv(_MESSAGE_LIMIT + 1)
            if len(packet) > _MESSAGE_LIMIT:
                raise ValueError
            reply = json.loads(packet.decode("utf-8"))
        except (OSError, ValueError, RecursionError) as error:
            raise BackendFailedError(f"{BACKEND} 响应失败：{error}") from error

    if not isinstance(reply, dict) or reply.get("version") != _VERSION:
        raise BackendFailedError(f"{BACKEND} 响应版本无效")
    if reply.get("error") in ("permission_denied", "unavailable"):
        return None
    if reply.get("error") == "invalid":
        raise BackendInvalidError(str(reply.get("reason")))
    if "error" in reply or reply.get("result") is None:
        raise BackendFailedError(str(reply.get("reason") or f"{BACKEND} 响应无效"))
    result = reply["result"]
    if operation.startswith("power.") and result is not True:
        raise BackendFailedError(f"{BACKEND} 未确认电源操作")
    return result


def operations() -> frozenset[str]:
    try:
        result = call("status")
    except (BackendFailedError, BackendInvalidError):
        return frozenset()
    if not isinstance(result, list) or any(not isinstance(item, str) for item in result):
        return frozenset()
    return frozenset(result)
