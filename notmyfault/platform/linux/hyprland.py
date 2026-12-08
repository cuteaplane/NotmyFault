from __future__ import annotations

import json
import os
import re

import psutil

from notmyfault.platform._run import default_runner, failed_detail
from notmyfault.platform.errors import BackendFailedError, BackendInvalidError, BackendMissingError
from notmyfault.platform.linux import desktop


def active() -> bool:
    return (desktop.session_type() == "wayland"
            and bool(os.environ.get("HYPRLAND_INSTANCE_SIGNATURE")))


class WindowBackend:
    def __init__(self, runner=None):
        self._runner = runner or default_runner

    def _run(self, *args):
        executable = self._runner.which("hyprctl")
        if not executable:
            raise BackendMissingError("未安装 hyprctl")
        result = self._runner.run([executable, *args], timeout=3)
        if result.returncode:
            raise BackendFailedError(result.stderr.strip() or result.stdout.strip() or failed_detail(result))
        return result.stdout.strip()

    def _query(self, name):
        try:
            return json.loads(self._run("-j", name))
        except ValueError as error:
            raise BackendFailedError(f"Hyprland 返回了无效的 {name} 数据") from error

    def _dispatch(self, method, window_id, options=""):
        if not isinstance(window_id, str) or not re.fullmatch(r"0x[0-9a-fA-F]+", window_id):
            raise BackendInvalidError("Hyprland 窗口 ID 无效")
        result = self._run("dispatch", f'hl.dsp.{method}({{window="address:{window_id}"{options}}})')
        if result != "ok":
            raise BackendFailedError(result or "Hyprland 未确认窗口操作")

    def _clients(self):
        return [item for item in self._query("clients") if item["mapped"]]

    @staticmethod
    def _info(item, monitors):
        try:
            process = psutil.Process(item["pid"]).name()
        except (psutil.Error, ValueError):
            process = ""
        x, y = item["at"]
        width, height = item["size"]
        work = next((monitor["work"] for monitor in monitors if monitor["handle"] == item["monitor"]), None)
        fills_work_area = work == {"x": x, "y": y, "width": width, "height": height}
        return {
            "window_id": item["address"], "title": item["title"], "class_name": item["class"],
            "pid": item["pid"], "process_name": process, "x": x, "y": y,
            "width": width, "height": height, "visible": not item["hidden"],
            "minimized": False, "maximized": bool(item["fullscreen"]) or fills_work_area,
            "topmost": item["pinned"], "opacity": None,
        }

    def list(self):
        monitors = self.monitors()
        return [self._info(item, monitors) for item in self._clients()]

    def titles(self):
        return {item["address"]: item["title"] for item in self._clients() if item["title"].strip()}

    def foreground(self):
        return self._query("activewindow").get("address") or None

    def info(self, window_id):
        item = next((item for item in self._clients() if item["address"] == window_id), None)
        return self._info(item, self.monitors()) if item is not None else None

    def monitors(self):
        monitors = []
        outputs = sorted(self._query("monitors"), key=lambda item: (not item["focused"], item["x"], item["y"]))
        for index, item in enumerate(outputs, 1):
            width, height = item["width"], item["height"]
            if item["transform"] % 2:
                width, height = height, width
            scale = item["scale"]
            x, y = item["x"], item["y"]
            width, height = round(width / scale), round(height / scale)
            left, top, right, bottom = item["reserved"]
            monitors.append({
                "handle": item["id"], "index": index, "device": item["name"],
                "primary": index == 1,
                "bounds": {"x": x, "y": y, "width": width, "height": height},
                "work": {"x": x + left, "y": y + top,
                         "width": width - left - right, "height": height - top - bottom},
            })
        return monitors

    def activate(self, window_id):
        self._dispatch("focus", window_id)

    def close(self, window_id):
        self._dispatch("window.close", window_id)

    def show(self, window_id, state):
        if state == "show":
            self.activate(window_id)
        elif state == "maximize":
            self._dispatch("window.fullscreen", window_id, ', action="set", mode="maximized"')
        elif state == "restore":
            item = next((item for item in self._clients() if item["address"] == window_id), None)
            if item is None:
                raise BackendFailedError("窗口已关闭")
            if item["fullscreen"]:
                self._dispatch("window.fullscreen_state", window_id, ', action="set", internal=0, client=0')
            elif self._info(item, self.monitors())["maximized"]:
                self._dispatch("window.fullscreen", window_id, ', action="toggle", mode="maximized"')
        else:
            raise BackendInvalidError("Hyprland 不支持最小化或隐藏窗口")

    def move(self, window_id, rect):
        x, y, width, height = (int(rect[key]) for key in ("x", "y", "width", "height"))
        self._dispatch("window.float", window_id, ', action="set"')
        self._dispatch("window.move", window_id, f", x={x}, y={y}, relative=false")
        self._dispatch("window.resize", window_id, f", x={width}, y={height}, relative=false")

    def set_opacity(self, window_id, percent):
        raise BackendInvalidError("当前 Hyprland 后端无法回读窗口透明度")

    def set_pinned(self, action, target, title=""):
        if action not in ("pin", "unpin", "toggle"):
            raise BackendInvalidError(f"不支持的置顶操作: {action}")
        if target == "title" and not title:
            raise BackendInvalidError("按标题匹配时必须填写窗口标题")
        clients = self._clients()
        if target == "active":
            target = self.foreground()
        matches = [item for item in clients if (
            title.casefold() in item["title"].casefold() if target == "title"
            else item["address"] == target
        )]
        if len(matches) != 1:
            raise BackendFailedError(f"置顶操作需要匹配一个窗口，当前匹配 {len(matches)} 个")
        item = matches[0]
        window_id = item["address"]
        enabled = not item["pinned"] if action == "toggle" else action == "pin"
        if enabled != item["pinned"]:
            if enabled and not item["floating"]:
                self._dispatch("window.float", window_id, ', action="set"')
            operation = "set" if enabled else "unset"
            self._dispatch("window.pin", window_id, f', action="{operation}"')
        current = self.info(window_id)
        if current is None or current["topmost"] != enabled:
            raise BackendFailedError("Hyprland 尚未应用置顶状态")
        return {"state": "pinned" if enabled else "unpinned", "window_id": window_id}
