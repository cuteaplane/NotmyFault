from __future__ import annotations

import hashlib
import json
import os
import shlex
import subprocess
from pathlib import Path
from typing import Any, Dict

from notmyfault.application_paths import ApplicationPaths
from notmyfault.host.api.plugin_installation import _MANIFEST_LOCK
from notmyfault.host.api.services.plugin_catalog import PluginCatalogService
from notmyfault.host.api.services.plugin_install_common import (
    PluginInstallationError,
    log_install_exception,
)
from notmyfault.security.plugin_checks import inspect_plugin
from notmyfault.security.plugin_schema import get_permission_info
from notmyfault.security.plugins import plugin_signature_kind


def scan_install_risks(
    catalog: PluginCatalogService,
    root_path: str,
    json_name: str,
    meta: Dict[str, Any],
    inspection=None,
) -> list[Dict[str, Any]]:
    kind = "trigger" if json_name == "trigger.json" else "action"
    inspection = inspection or inspect_plugin(root_path, kind)
    risks = list(inspection.risks)
    build = meta.get("build")
    if isinstance(build, dict) and (build.get("command") or build.get("outputs")):
        risks.append(
            {
                "id": "build_hook",
                "label": "安装时执行构建命令",
                "level": "high",
                "detail": "点击安装后会以当前用户身份执行插件包声明的 build 命令。",
                "file": json_name,
            }
        )
    borrowed_findings = inspection.borrowed
    if borrowed_findings:
        risks.append(
            {
                "id": "borrowed_privilege",
                "label": "借壳提权嫌疑",
                "level": "high",
                "detail": "插件代码可能借其他已授权插件的身份请求管理员权限: "
                + "；".join(sorted(set(borrowed_findings))[:3]),
                "file": "*.py",
            }
        )
    plugin_kind = "triggers" if json_name == "trigger.json" else "actions"
    collision = catalog.plugin_id_collision(plugin_kind, meta)
    if collision is not None:
        risks.append(
            {
                "id": "plugin_id_collision",
                "label": "插件 id 已被其他包使用",
                "level": "high",
                "detail": (
                    f"{meta.get('id', '')} 已属于包 "
                    f"{collision[2].get('package_name', '')}"
                ),
                "file": json_name,
            }
        )
    return risks


def describe_permissions(raw_permissions: Any) -> list[Dict[str, Any]]:
    permissions = []
    for permission in raw_permissions or []:
        info = get_permission_info(permission)
        if info:
            permissions.append(
                {
                    "permission": permission,
                    "label": info["label"],
                    "risk": info["risk"],
                    "description": info["description"],
                    "known": True,
                }
            )
        else:
            permissions.append(
                {
                    "permission": permission,
                    "label": permission,
                    "risk": "unknown",
                    "description": "未知权限，不在安全规范中",
                    "known": False,
                }
            )
    return permissions


def parse_confirmed_risk_ids(value: Any) -> set[str]:
    if value in (None, ""):
        return set()
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError) as error:
            raise PluginInstallationError(
                400,
                {"ok": False, "error": "风险确认字段格式无效"},
            ) from error
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise PluginInstallationError(
            400,
            {"ok": False, "error": "风险确认字段格式无效"},
        )
    return set(value)


def counter_sign_author_key(plugin_dir: Path, private_key) -> str | None:
    from notmyfault.security.signing import counter_sign_author_key as _counter_sign

    try:
        _counter_sign(plugin_dir, private_key)
    except Exception as error:
        log_install_exception("counter_sign_author_key", error)
        return "签名私钥密码错误或副签失败"
    return None


def load_trusted_local_signing_key(private_key_path: Path, password: str):
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    from notmyfault.security.signing import load_private_key
    from notmyfault.security.signing_keys import get_local_authorization_keys

    if not private_key_path.exists():
        return None, "缺少签名私钥，无法验证插件安装权限"
    encrypted = private_key_path.read_bytes()[:20].startswith(
        b"-----BEGIN ENCRYPTED"
    )
    if encrypted and not password:
        return None, "安装插件需要输入签名私钥密码"
    try:
        private_key = load_private_key(private_key_path, password=password or None)
        public_key = private_key.public_key().public_bytes(
            Encoding.Raw, PublicFormat.Raw
        )
    except Exception as error:
        log_install_exception("load_local_signing_key", error)
        return None, "签名私钥密码错误或私钥无法读取"
    if public_key not in get_local_authorization_keys():
        return None, "签名私钥与本地受信任公钥不匹配"
    return private_key, None


def build_command_argv(command: str) -> list[str]:
    argv = shlex.split(command, posix=(os.name != "nt"))
    if not argv:
        raise ValueError("插件构建命令为空")
    return argv


def run_build_hook(
    root_path: Path,
    meta: Dict[str, Any],
    *,
    signature_kind_fn=plugin_signature_kind,
) -> None:
    build = meta.get("build")
    if not isinstance(build, dict):
        return
    commands = build.get("command") or []
    outputs = build.get("outputs") or []
    if not commands and not outputs:
        return
    if commands and signature_kind_fn(str(root_path), "user") == "none":
        raise ValueError("插件签名无效，拒绝执行构建命令")
    for command in commands:
        argv = build_command_argv(command)
        try:
            result = subprocess.run(
                argv,
                shell=False,
                cwd=root_path,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=120,
            )
        except subprocess.TimeoutExpired as error:
            raise ValueError("插件构建命令执行超时（120 秒）") from error
        except OSError as error:
            raise ValueError("插件构建命令无法执行") from error
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()[-300:]
            raise ValueError("插件构建命令执行失败") from RuntimeError(
                f"rc={result.returncode}; command={command!r}; output={detail}"
            )
    for relative_output in outputs:
        if not (root_path / relative_output).exists():
            raise ValueError("插件构建没有生成声明的产物")


def list_diff(old_items: Any, new_items: Any) -> Dict[str, list[str]]:
    old = set(old_items or [])
    new = set(new_items or [])
    return {"added": sorted(new - old), "removed": sorted(old - new)}


def signature_identity(root_path: str) -> str:
    kind = plugin_signature_kind(root_path, "user")
    if kind == "none":
        return "none"
    key_file = os.path.join(root_path, "public_key.pem")
    try:
        with open(key_file, "rb") as file:
            return "author:" + hashlib.sha256(file.read()).hexdigest()[:16]
    except OSError:
        return "trusted-local"


def compute_update_diff(
    paths: ApplicationPaths,
    catalog: PluginCatalogService,
    root_path: str,
    meta: Dict[str, Any],
) -> Dict[str, Any]:
    package_name = meta.get("package_name", "")
    incoming_version = meta.get("version_code", 0)
    existing = catalog.find_user_plugin_by_package(package_name)
    if not existing:
        return {"update": {"kind": "new", "package_name": package_name}}
    installed_kind, installed_id, installed_meta = existing
    installed_version = installed_meta.get("version_code", 0)
    if incoming_version > installed_version:
        update_kind = "upgrade"
    elif incoming_version < installed_version:
        update_kind = "downgrade"
    else:
        update_kind = "reinstall"
    classification = {
        "kind": update_kind,
        "package_name": package_name,
        "installed_id": installed_id,
        "installed_type": installed_kind,
        "installed_version": installed_meta.get("version", ""),
        "installed_version_code": installed_version,
        "incoming_version_code": incoming_version,
    }
    installed_dir = paths.user_plugins_dir / installed_kind / installed_id
    old_identity = signature_identity(str(installed_dir))
    new_identity = signature_identity(root_path)
    return {
        "update": classification,
        "permission_diff": list_diff(
            installed_meta.get("permissions"),
            meta.get("permissions"),
        ),
        "capability_diff": list_diff(
            installed_meta.get("requires_capabilities"),
            meta.get("requires_capabilities"),
        ),
        "signature_identity_changed": old_identity != new_identity,
        "signature_old": old_identity,
        "signature_new": new_identity,
    }


def forget_installed_hashes(manifest_path: Path, plugin_id: str) -> None:
    from notmyfault.security.plugins import load_plugin_manifest, save_plugin_manifest

    with _MANIFEST_LOCK:
        manifest = load_plugin_manifest(manifest_path)
        if plugin_id not in manifest:
            return
        del manifest[plugin_id]
        save_plugin_manifest(manifest, manifest_path)


def backups_for_package(paths: ApplicationPaths, package_name: str) -> list[Path]:
    backups = []
    for plugin_kind, json_name in (
        ("triggers", "trigger.json"),
        ("actions", "action.json"),
    ):
        plugin_root = paths.user_plugins_dir / plugin_kind
        try:
            candidates = list(plugin_root.iterdir())
        except OSError:
            continue
        for candidate in candidates:
            if not candidate.name.endswith(".nmf-backup"):
                continue
            try:
                meta = json.loads(
                    (candidate / json_name).read_text(encoding="utf-8")
                )
            except (OSError, ValueError):
                continue
            if isinstance(meta, dict) and meta.get("package_name") == package_name:
                backups.append(candidate)
    return backups
