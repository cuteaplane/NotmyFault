from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict

import notmyfault.platform
from notmyfault.core.logging import engine_error
from notmyfault.security.plugin_checks import is_plugin_platform_compatible
from notmyfault.security.plugin_schema import is_valid_plugin_id


@dataclass(slots=True)
class PluginInstallationError(Exception):
    status_code: int
    body: Dict[str, Any]


@dataclass(frozen=True, slots=True)
class PluginDownload:
    content: bytes
    filename: str
    sha256: str


def fail_installation(status_code: int, message: str) -> None:
    raise PluginInstallationError(
        status_code,
        {"ok": False, "error": message},
    )


def safe_plugin_id(plugin_id: Any) -> bool:
    return isinstance(plugin_id, str) and is_valid_plugin_id(plugin_id)


def log_install_exception(operation: str, error: Exception) -> None:
    engine_error(
        "api_request_failed",
        operation=operation,
        error=str(error),
    )


def read_plugin_manifest(manifest_path: Path, preview: bool = False) -> Dict[str, Any]:
    try:
        value = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as error:
        message = (
            "插件元数据无法读取，请重新预览"
            if preview
            else "插件元数据 JSON 损坏或缺失"
        )
        raise PluginInstallationError(
            400, {"ok": False, "error": message}
        ) from error
    if not isinstance(value, dict):
        fail_installation(400, "插件元数据 JSON 损坏或缺失")
    return value


def resolve_plugin_root(extract_dir: Path) -> Path:
    directories = [item for item in extract_dir.iterdir() if item.is_dir()]
    if len(directories) == 1:
        return directories[0]
    if not directories:
        return extract_dir
    raise PluginInstallationError(
        400,
        {"ok": False, "error": "nmfp 根目录应恰好有一个插件文件夹"},
    )


def detect_plugin_kind(root_path: Path) -> tuple[str, str]:
    if (root_path / "trigger.json").exists():
        return "triggers", "trigger.json"
    if (root_path / "action.json").exists():
        return "actions", "action.json"
    raise PluginInstallationError(
        400,
        {"ok": False, "error": "未找到 trigger.json 或 action.json"},
    )


def platform_compatible(meta: Dict[str, Any]) -> bool:
    return is_plugin_platform_compatible(meta)


def reject_unsupported_platform(meta: Dict[str, Any]) -> None:
    """用户插件声明的平台不含当前平台时直接拒绝，不让它装进来当摆设"""
    if platform_compatible(meta):
        return
    platforms = meta.get("platforms") or []
    declared = "、".join(str(item) for item in platforms) or "未声明"
    fail_installation(
        400,
        f"插件只支持 {declared}，当前平台是 {notmyfault.platform.current()}，不能安装",
    )
