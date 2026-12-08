"""可在任意宿主上执行的 Linux 平台适配回归。"""

import os
from subprocess import CompletedProcess
from types import SimpleNamespace

import pytest

from notmyfault import application_paths
from notmyfault.platform import platform_support
from notmyfault.platform.linux import service_install
from notmyfault.security import plugin_loader


def test_linux_paths_and_python_launch_use_xdg_and_current_interpreter(
    tmp_path, monkeypatch
):
    launched = []
    monkeypatch.setattr(platform_support.sys, "platform", "linux")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("GSETTINGS_SCHEMA_DIR", "/snap/code/schema")
    monkeypatch.setenv("GSETTINGS_SCHEMA_DIR_VSCODE_SNAP_ORIG", "/usr/share/glib-2.0/schemas")
    monkeypatch.setenv("GTK_PATH", "/snap/code/gtk")
    monkeypatch.setenv("GTK_PATH_VSCODE_SNAP_ORIG", "")
    monkeypatch.setattr(
        platform_support.subprocess,
        "Popen",
        lambda command, **kwargs: launched.append((command, kwargs, os.environ.copy())),
    )

    assert platform_support.get_config_dir() == f"{tmp_path}/notmyfault"
    platform_support.launch_python_entry("/opt/notmyfault/dashboard.py")
    command, options, environ = launched[0]
    assert command[1] == "/opt/notmyfault/dashboard.py"
    assert options["start_new_session"] is True
    assert environ["GSETTINGS_SCHEMA_DIR"] == "/usr/share/glib-2.0/schemas"
    assert "GTK_PATH" not in environ

    monkeypatch.setattr(
        platform_support.sys,
        "flags",
        SimpleNamespace(ignore_environment=1, no_user_site=1),
    )
    platform_support.launch_python_entry("/opt/notmyfault/dashboard.py")
    assert launched[-1][0][1:] == ["-E", "-s", "/opt/notmyfault/dashboard.py"]


def test_linux_autostart_uses_xdg_directory(tmp_path, monkeypatch):
    monkeypatch.setattr(platform_support.sys, "platform", "linux")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))

    platform_support.set_linux_autostart(True, "/opt/notmyfault")
    desktop_file = platform_support.linux_autostart_path()
    content = desktop_file.read_text(encoding="utf-8")
    assert desktop_file == tmp_path / "autostart" / "notmyfault.desktop"
    assert '"/opt/notmyfault/engine.py"' in content

    deb_root = tmp_path / "deb-app"
    deb_root.mkdir()
    monkeypatch.setattr(application_paths, "DEB_APP_ROOT", deb_root.resolve())
    platform_support.set_linux_autostart(True, str(deb_root))
    assert "Exec=/usr/bin/notmyfault engine\n" in desktop_file.read_text(encoding="utf-8")

    platform_support.set_linux_autostart(False, "/opt/notmyfault")
    assert not desktop_file.exists()


@pytest.mark.parametrize("exit_code, expected", [
    (0, {"ok": True}),
    (126, {"ok": False, "cancelled": True}),
    (127, {"ok": False, "error": "未取得管理员授权。"}),
    (1, {"ok": False, "error": "系统服务安装失败。"}),
])
def test_platform_service_install_uses_only_the_packaged_helper(tmp_path, monkeypatch, exit_code, expected):
    monkeypatch.setattr(service_install.sys, "platform", "linux")
    monkeypatch.setattr(service_install, "_SYSTEMD", tmp_path)
    helper = tmp_path / "install-platform-service"
    pkexec = tmp_path / "pkexec"
    helper.touch()
    pkexec.touch()
    monkeypatch.setattr(service_install, "_HELPER", helper)
    monkeypatch.setattr(service_install, "_PKEXEC", pkexec)
    launched = []

    def run(args, **kwargs):
        if args[0] == service_install._SYSTEMCTL:
            return CompletedProcess(args, 0 if launched and exit_code == 0 else 3)
        launched.append(args)
        assert service_install.install() == {"ok": False, "error": "系统服务正在安装。"}
        return CompletedProcess(args, exit_code, stderr="")

    monkeypatch.setattr(service_install.subprocess, "run", run)
    assert service_install.install() == expected
    assert launched == [[str(pkexec), "--disable-internal-agent", str(helper)]]
    if exit_code == 0:
        assert service_install.install() == {"ok": True}
        assert len(launched) == 1


def test_platform_service_is_not_offered_on_windows(monkeypatch):
    monkeypatch.setattr(service_install.sys, "platform", "win32")
    assert service_install.status() == {"supported": False}
    assert service_install.install()["ok"] is False


def test_linux_plugin_compatibility_and_entrypoint(monkeypatch):
    monkeypatch.setattr(plugin_loader.sys, "platform", "linux")
    assert not plugin_loader.is_plugin_platform_compatible(
        {"platforms": ["windows"]}
    )
    assert plugin_loader.is_plugin_platform_compatible(
        {"platforms": ["windows", "linux"]}
    )
    assert plugin_loader.resolve_plugin_entrypoint(
        "/tmp/example",
        {"entrypoints": {"windows": "windows/action.py", "linux": "linux/action.py"}},
        "action.py",
    ) == "/tmp/example/linux/action.py"
