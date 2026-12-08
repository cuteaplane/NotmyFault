from __future__ import annotations

import hashlib
import json
import re
import subprocess
import threading
from pathlib import Path
from typing import Any, Callable, Dict

from notmyfault.application_paths import ApplicationPaths
from notmyfault.config import ConfigValidationError, SignedConfigStore
from notmyfault.host.api.plugin_installation import (
    PendingPreviewStore,
    PluginFileSystem,
    PluginInstallCleanupError,
    PluginInstallRollbackError,
    PluginInstallTransaction,
    PluginTemporaryStorage,
    record_plugin_hashes,
    snapshot_plugin_directory,
)
from notmyfault.host.api.ports import PluginRegistryPort
from notmyfault.host.api.services.plugin_catalog import PluginCatalogService
from notmyfault.host.api.services.plugin_install_common import (
    PluginDownload,
    PluginInstallationError,
    detect_plugin_kind,
    fail_installation,
    log_install_exception,
    platform_compatible,
    read_plugin_manifest,
    reject_unsupported_platform,
    resolve_plugin_root,
    safe_plugin_id,
)
from notmyfault.host.api.services.plugin_install_security import (
    backups_for_package,
    compute_update_diff,
    counter_sign_author_key,
    describe_permissions,
    forget_installed_hashes,
    load_trusted_local_signing_key,
    parse_confirmed_risk_ids,
    run_build_hook,
    scan_install_risks,
)
from notmyfault.host.plugin_registry import PluginRegistryError
from notmyfault.security.plugin_checks import (
    evaluate_plugin,
    inspect_plugin,
    inspection_report,
)
from notmyfault.security.plugin_package import PluginPackageLimits, extract_nmfp
from notmyfault.security.plugin_schema import (
    check_permissions_conform,
    validate_plugin_meta,
)
from notmyfault.security.plugins import plugin_signature_kind
from notmyfault.security.security import detect_security_mode

__all__ = [
    "PluginDownload",
    "PluginInstallationError",
    "PluginInstallationService",
]


class PluginInstallationService:
    def __init__(
        self,
        paths: ApplicationPaths,
        store: SignedConfigStore,
        catalog: PluginCatalogService,
        file_system: PluginFileSystem,
        previews: PendingPreviewStore,
        registry: PluginRegistryPort,
        temporary_storage: PluginTemporaryStorage | None = None,
        package_limits: PluginPackageLimits | None = None,
        build_hook: Callable[[Path, Dict[str, Any]], None] | None = None,
    ) -> None:
        self._paths = paths
        self._store = store
        self._catalog = catalog
        self._file_system = file_system
        self._transaction = PluginInstallTransaction(file_system)
        self._previews = previews
        self._registry = registry
        self._temporary_storage = temporary_storage or PluginTemporaryStorage()
        self._package_limits = package_limits or PluginPackageLimits()
        self._build_hook = build_hook or self._run_build_hook
        self._operation_lock = threading.RLock()

    @property
    def max_upload_bytes(self) -> int:
        return self._package_limits.max_upload_bytes

    def registry(self, url: Any) -> Dict[str, Any]:
        try:
            registry = self._registry.load(url if isinstance(url, str) else "")
        except PluginRegistryError as error:
            fail_installation(400, str(error))
        except Exception as error:
            raise PluginInstallationError(
                400,
                {"ok": False, "error": "读取插件索引失败"},
            ) from error
        return {"ok": True, **registry}

    def download_registry(self, body: Any) -> PluginDownload:
        try:
            if not isinstance(body, dict):
                raise PluginRegistryError("下载参数格式无效")
            package_name = body.get("package_name", "")
            version = body.get("version", "")
            if not isinstance(package_name, str) or not isinstance(version, str):
                raise PluginRegistryError("下载参数格式无效")
            archive, entry = self._registry.download(
                body.get("url", ""),
                package_name,
                version,
            )
        except PluginRegistryError as error:
            fail_installation(400, str(error))
        except Exception as error:
            raise PluginInstallationError(
                400,
                {"ok": False, "error": "下载插件包失败"},
            ) from error
        safe_name = re.sub(r"[^a-zA-Z0-9_.-]", "_", package_name)
        safe_version = re.sub(r"[^a-zA-Z0-9_.-]", "_", version)
        return PluginDownload(
            content=archive,
            filename=f"{safe_name}-{safe_version}.nmfp",
            sha256=entry["sha256"],
        )

    def toggle(self, plugin_kind: Any, plugin_id: Any) -> Dict[str, Any]:
        if plugin_kind not in ("triggers", "actions") or not plugin_id:
            fail_installation(400, "需要 type (triggers/actions) 和 id")
        if not safe_plugin_id(plugin_id):
            fail_installation(400, "插件 id 含非法字符（禁止路径分隔符）")
        json_name = "trigger.json" if plugin_kind == "triggers" else "action.json"
        user_json = self._paths.user_plugins_dir / plugin_kind / plugin_id / json_name
        builtin_json = self._paths.package_root / plugin_kind / plugin_id / json_name
        if user_json.exists():
            origin = "user"
        elif builtin_json.exists():
            origin = "builtin"
        else:
            fail_installation(404, "插件不存在")
        try:
            enabled = False

            def update(config: Dict[str, Any]) -> None:
                nonlocal enabled
                disabled = config.get("disabled_plugins", {})
                if not isinstance(disabled, dict):
                    disabled = {"triggers": [], "actions": []}
                disabled_list = disabled.get(plugin_kind, [])
                if not isinstance(disabled_list, list):
                    disabled_list = []
                if plugin_id in disabled_list:
                    disabled_list.remove(plugin_id)
                    enabled = True
                else:
                    disabled_list.append(plugin_id)
                    enabled = False
                disabled[plugin_kind] = disabled_list
                config["disabled_plugins"] = disabled

            if self._store.update_config(update) is None:
                fail_installation(500, "无法保存配置")
            return {
                "ok": True,
                "enabled": enabled,
                "origin": origin,
                "restart_required": True,
            }
        except ConfigValidationError:
            fail_installation(409, "配置未通过完整性校验")
        except PluginInstallationError:
            raise
        except Exception:
            fail_installation(500, "切换插件状态失败")

    def uninstall(self, plugin_kind: str, plugin_id: str) -> Dict[str, Any]:
        with self._operation_lock:
            return self._uninstall_locked(plugin_kind, plugin_id)

    def _uninstall_locked(self, plugin_kind: str, plugin_id: str) -> Dict[str, Any]:
        if plugin_kind not in ("triggers", "actions"):
            fail_installation(400, "type 必须为 triggers 或 actions")
        if not safe_plugin_id(plugin_id):
            fail_installation(400, "插件 id 含非法字符（禁止路径分隔符）")
        json_name = "trigger.json" if plugin_kind == "triggers" else "action.json"
        plugin_dir = self._paths.user_plugins_dir / plugin_kind / plugin_id
        if not (plugin_dir / json_name).exists():
            fail_installation(404, "只能卸载用户插件，或插件不存在")
        backups = {plugin_dir.with_name(plugin_dir.name + ".nmf-backup")}
        from notmyfault.security.plugins import load_plugin_manifest

        try:
            metadata = (plugin_dir / json_name).read_bytes()
            installed = load_plugin_manifest(self._paths.plugin_manifest_file)
            recorded = (
                installed.get(plugin_id, {}) if isinstance(installed, dict) else {}
            )
            if (
                isinstance(recorded, dict)
                and recorded.get(json_name) == hashlib.sha256(metadata).hexdigest()
            ):
                meta = json.loads(metadata)
                package_name = meta.get("package_name")
                if isinstance(package_name, str) and package_name:
                    backups.update(backups_for_package(self._paths, package_name))
        except (OSError, ValueError):
            pass
        try:
            self._file_system.remove_tree(plugin_dir)
            for backup in backups:
                self._file_system.remove_tree(backup)
        except OSError:
            fail_installation(500, "删除插件文件失败")
        forget_installed_hashes(self._paths.plugin_manifest_file, plugin_id)
        return {"ok": True, "restart_required": True}

    def key_status(self) -> Dict[str, Any]:
        private_key = self._paths.plugin_private_key_file
        if not private_key.exists():
            return {"exists": False, "encrypted": False}
        with open(private_key, "rb") as file:
            header = file.read(100)
        return {
            "exists": True,
            "encrypted": b"ENCRYPTED" in header,
        }

    def scan_install_risks(
        self,
        root_path: str,
        json_name: str,
        meta: Dict[str, Any],
        inspection=None,
    ) -> list[Dict[str, Any]]:
        return scan_install_risks(
            self._catalog, root_path, json_name, meta, inspection
        )

    def preview(self, data: bytes, password: str = "") -> Dict[str, Any]:
        with self._operation_lock:
            return self._preview_locked(data, password)

    def _preview_locked(self, data: bytes, password: str = "") -> Dict[str, Any]:
        self._previews.purge_expired()
        if len(data) > self._package_limits.max_upload_bytes:
            fail_installation(
                400,
                "插件包过大（>"
                f"{self._package_limits.max_upload_bytes // (1024 * 1024)}MB）",
            )
        archive_path = self._temporary_storage.write_archive(data)
        extract_dir: Path | None = None
        try:
            extract_dir = self._temporary_storage.create_directory()
            extract_nmfp(
                str(archive_path),
                str(extract_dir),
                password,
                self._package_limits,
            )
            root_path = resolve_plugin_root(extract_dir)
            plugin_kind, json_name = detect_plugin_kind(root_path)
            meta = read_plugin_manifest(root_path / json_name)
            plugin_type = "trigger" if plugin_kind == "triggers" else "action"
            inspection = inspect_plugin(root_path, plugin_type)
            schema_errors = inspection.errors + inspection.schema_errors
            schema_valid = not schema_errors
            if schema_valid:
                reject_unsupported_platform(meta)
            risks = self.scan_install_risks(
                str(root_path), json_name, meta, inspection
            )
            permissions = describe_permissions(meta.get("permissions", []))
            permission_conform, permission_errors = check_permissions_conform(
                meta.get("permissions", [])
            )
            update_diff = compute_update_diff(
                self._paths, self._catalog, str(root_path), meta
            )
            file_snapshot = snapshot_plugin_directory(str(root_path))
            if file_snapshot is None:
                fail_installation(400, "插件目录包含链接或无法完整读取")
            preview_token = self._previews.create(
                {
                    "extract_dir": str(extract_dir),
                    "root_path": str(root_path),
                    "meta": meta,
                    "ptype": plugin_kind,
                    "json_name": json_name,
                    "file_snapshot": file_snapshot,
                    "risk_ids": [risk.get("id") for risk in risks],
                }
            )
            extract_dir = None
            return {
                "ok": True,
                "preview_token": preview_token,
                "plugin": {
                    "id": meta.get("id", ""),
                    "name": meta.get("name", ""),
                    "description": meta.get("description", ""),
                    "version": meta.get("version", ""),
                    "version_code": meta.get("version_code", 0),
                    "author": meta.get("author", ""),
                    "package_name": meta.get("package_name", ""),
                    "type": plugin_kind,
                    "semantic": meta.get("semantic", ""),
                    "platforms": meta.get("platforms", []),
                    "entrypoints": meta.get("entrypoints", {}),
                    "platform_compatible": platform_compatible(meta),
                },
                "permissions": permissions,
                "permission_conform": permission_conform,
                "permission_errors": permission_errors,
                "risks": risks,
                "schema_valid": schema_valid,
                "schema_errors": schema_errors[:5] if schema_errors else [],
                "checks": inspection_report(inspection, detect_security_mode()),
                "installation": {
                    "requires_confirmation": bool(risks),
                    "required_risk_ids": [risk["id"] for risk in risks],
                },
                "update_diff": update_diff,
            }
        except PluginInstallationError:
            raise
        except ValueError as error:
            raise PluginInstallationError(
                400,
                {"ok": False, "error": "插件包未通过安全检查"},
            ) from error
        finally:
            self._temporary_storage.remove_file(archive_path)
            if extract_dir is not None:
                self._file_system.discard_tree(extract_dir)

    def install(
        self,
        data: bytes | None,
        preview_token: str = "",
        password: str = "",
        signing_password: str = "",
        force: bool = False,
        confirmed_risk_ids: Any = None,
    ) -> Dict[str, Any]:
        with self._operation_lock:
            return self._install_locked(
                data,
                preview_token=preview_token,
                password=password,
                signing_password=signing_password,
                force=force,
                confirmed_risk_ids=confirmed_risk_ids,
            )

    def _install_locked(
        self,
        data: bytes | None,
        preview_token: str = "",
        password: str = "",
        signing_password: str = "",
        force: bool = False,
        confirmed_risk_ids: Any = None,
    ) -> Dict[str, Any]:
        self._previews.purge_expired()
        if preview_token and self._previews.was_consumed(preview_token):
            fail_installation(400, "插件预览已使用，请重新预览后安装")
        extract_dir: Path | None = None
        archive_path: Path | None = None
        preview_data: dict[str, Any] | None = None
        installation_committed = False
        try:
            if preview_token and preview_token in self._previews:
                (
                    preview_data,
                    extract_dir,
                    root_path,
                    plugin_kind,
                    json_name,
                    plugin_type,
                    meta,
                    accepted_risk_ids,
                ) = self._prepare_preview_install(preview_token, confirmed_risk_ids)
            else:
                (
                    archive_path,
                    extract_dir,
                    root_path,
                    plugin_kind,
                    json_name,
                    plugin_type,
                    meta,
                    accepted_risk_ids,
                ) = self._prepare_direct_install(data, password)

            destination, obsolete, package_name, version_code, plugin_id = (
                self._resolve_install_destination(
                    root_path, plugin_kind, meta, force
                )
            )
            mode = detect_security_mode()
            self._authorize_and_build(
                root_path,
                json_name,
                plugin_type,
                meta,
                mode,
                signing_password,
                accepted_risk_ids,
            )
            backups = self._commit_install_tree(
                root_path,
                destination,
                obsolete,
                plugin_id,
                json_name,
                plugin_type,
                mode,
                accepted_risk_ids,
            )
            installation_committed = True
            self._cleanup_old_backups(package_name, backups)
            return {
                "ok": True,
                "id": plugin_id,
                "type": plugin_kind,
                "package_name": package_name,
                "version_code": version_code,
                "restart_required": True,
                "backup_kept": bool(backups),
            }
        except ValueError as error:
            raise PluginInstallationError(
                400, {"ok": False, "error": str(error)}
            ) from error
        finally:
            if archive_path is not None:
                self._temporary_storage.remove_file(archive_path)
            if preview_data is not None and preview_token:
                current_snapshot = snapshot_plugin_directory(preview_data["root_path"])
                if installation_committed:
                    self._previews.consume(preview_token)
                elif (
                    current_snapshot is None
                    or current_snapshot != preview_data.get("file_snapshot")
                ):
                    self._previews.discard(preview_token)
                extract_dir = None
            if extract_dir is not None:
                self._file_system.discard_tree(extract_dir)

    def _prepare_preview_install(
        self,
        preview_token: str,
        confirmed_risk_ids: Any,
    ):
        preview_data = self._previews[preview_token]
        root_path = Path(preview_data["root_path"])
        plugin_kind = preview_data["ptype"]
        json_name = preview_data["json_name"]
        extract_dir = Path(preview_data["extract_dir"])
        accepted_risk_ids = set(preview_data.get("risk_ids") or [])
        current_snapshot = snapshot_plugin_directory(str(root_path))
        if (
            current_snapshot is None
            or current_snapshot != preview_data.get("file_snapshot")
        ):
            self._previews.discard(preview_token)
            fail_installation(409, "插件预览内容已经变化，请重新预览")
        meta = read_plugin_manifest(root_path / json_name, preview=True)
        plugin_type = "trigger" if plugin_kind == "triggers" else "action"
        valid, _errors = validate_plugin_meta(meta, plugin_type)
        if not valid:
            self._previews.discard(preview_token)
            fail_installation(400, "插件元数据未通过校验，请重新预览")
        current_risks = self.scan_install_risks(str(root_path), json_name, meta)
        if any(risk.get("id") not in accepted_risk_ids for risk in current_risks):
            self._previews.discard(preview_token)
            fail_installation(409, "插件安全检查结果已经变化，请重新预览")
        confirmed = parse_confirmed_risk_ids(confirmed_risk_ids)
        current_risk_ids = {
            str(risk.get("id"))
            for risk in current_risks
            if isinstance(risk.get("id"), str)
        }
        if not confirmed.issubset(current_risk_ids):
            fail_installation(400, "确认的风险项与当前预览不一致")
        if "build_hook" in current_risk_ids and "build_hook" not in confirmed:
            raise PluginInstallationError(
                400,
                {
                    "ok": False,
                    "error": "执行插件构建命令前需要明确确认",
                    "code": "build_hook_confirmation_required",
                    "required_risk_ids": ["build_hook"],
                },
            )
        missing = current_risk_ids - confirmed
        if missing:
            raise PluginInstallationError(
                400,
                {
                    "ok": False,
                    "code": "risk_confirmation_required",
                    "error": "安装插件前需要确认列出的风险",
                    "required_risk_ids": sorted(missing),
                },
            )
        return (
            preview_data,
            extract_dir,
            root_path,
            plugin_kind,
            json_name,
            plugin_type,
            meta,
            accepted_risk_ids,
        )

    def _prepare_direct_install(self, data: bytes | None, password: str):
        if data is None:
            fail_installation(400, "缺少上传文件或 preview_token 无效")
        if len(data) > self._package_limits.max_upload_bytes:
            fail_installation(
                400,
                "插件包过大（>"
                f"{self._package_limits.max_upload_bytes // (1024 * 1024)}MB）",
            )
        archive_path = self._temporary_storage.write_archive(data)
        extract_dir = self._temporary_storage.create_directory()
        try:
            try:
                extract_nmfp(
                    str(archive_path),
                    str(extract_dir),
                    password,
                    self._package_limits,
                )
            except ValueError as error:
                raise PluginInstallationError(
                    400,
                    {"ok": False, "error": "插件包未通过安全检查"},
                ) from error
            root_path = resolve_plugin_root(extract_dir)
            plugin_kind, json_name = detect_plugin_kind(root_path)
            meta = read_plugin_manifest(root_path / json_name)
            plugin_type = "trigger" if plugin_kind == "triggers" else "action"
            valid, errors = validate_plugin_meta(meta, plugin_type)
            if not valid:
                fail_installation(400, "schema 校验失败: " + "; ".join(errors[:3]))
            reject_unsupported_platform(meta)
            risks = self.scan_install_risks(str(root_path), json_name, meta)
            if risks:
                raise PluginInstallationError(
                    400,
                    {
                        "ok": False,
                        "error": "插件存在安全风险，请先预览后安装",
                        "risks": risks,
                    },
                )
            return (
                archive_path,
                extract_dir,
                root_path,
                plugin_kind,
                json_name,
                plugin_type,
                meta,
                set(),
            )
        except Exception:
            self._temporary_storage.remove_file(archive_path)
            self._file_system.discard_tree(extract_dir)
            raise

    def _resolve_install_destination(
        self,
        root_path: Path,
        plugin_kind: str,
        meta: Dict[str, Any],
        force: bool,
    ) -> tuple[Path, tuple[Path, ...], str, Any, str]:
        package_name = meta.get("package_name", "")
        version_code = meta.get("version_code", 0)
        plugin_id = meta.get("id", root_path.name)
        if not safe_plugin_id(plugin_id):
            fail_installation(400, "插件 id 含非法字符（禁止路径分隔符）")
        expected_parent = self._paths.user_plugins_dir / plugin_kind
        destination = expected_parent / plugin_id
        if destination.parent != expected_parent:
            fail_installation(400, "插件路径越界")

        collision = self._catalog.plugin_id_collision(plugin_kind, meta)
        if collision is not None:
            fail_installation(409, "插件 id 已被其他包使用")

        existing = self._catalog.find_user_plugin_by_package(package_name)
        obsolete: tuple[Path, ...] = ()
        if existing:
            old_kind, old_id, old_meta = existing
            old_version = old_meta.get("version_code", 0)
            if not force and version_code < old_version:
                fail_installation(
                    400,
                    f"已安装更高版本 v{old_version}，如需降级请勾选「强制覆盖」后重试",
                )
            old_destination = self._paths.user_plugins_dir / old_kind / old_id
            if old_destination != destination:
                obsolete = (old_destination,)
        return destination, obsolete, package_name, version_code, plugin_id

    def _authorize_and_build(
        self,
        root_path: Path,
        json_name: str,
        plugin_type: str,
        meta: Dict[str, Any],
        mode: str,
        signing_password: str,
        accepted_risk_ids: set[Any],
    ) -> None:
        inspection = inspect_plugin(root_path, plugin_type)
        if inspection.errors or inspection.schema_errors:
            fail_installation(
                400,
                "插件安全检查失败: "
                + "; ".join((inspection.errors + inspection.schema_errors)[:3]),
            )
        has_author_key = (root_path / "public_key.pem").is_file()
        build_meta = meta.get("build") if isinstance(meta.get("build"), dict) else {}
        build_commands = build_meta.get("command") or []
        local_signing_key = None
        if (
            self._paths.plugin_private_key_file.exists()
            or signing_password
            or has_author_key
            or build_commands
        ):
            local_signing_key, key_error = load_trusted_local_signing_key(
                self._paths.plugin_private_key_file, signing_password
            )
            if key_error:
                fail_installation(400, key_error)
        if has_author_key:
            if inspection.signature.kind != "author":
                fail_installation(400, "作者插件签名无效，无法副签")
            counter_error = counter_sign_author_key(root_path, local_signing_key)
            if counter_error:
                fail_installation(400, counter_error)
            inspection = inspect_plugin(root_path, plugin_type)
        evaluation = evaluate_plugin(inspection, mode)
        if not evaluation["allowed"]:
            fail_installation(
                400, "插件安全检查失败: " + "; ".join(evaluation["errors"][:3])
            )

        self._build_hook(root_path, meta)
        built_meta = read_plugin_manifest(root_path / json_name)
        if built_meta != meta:
            fail_installation(400, "插件构建命令不得修改 manifest")
        built_inspection = inspect_plugin(root_path, plugin_type)
        built_evaluation = evaluate_plugin(
            built_inspection, mode, check_signature=not bool(build_commands)
        )
        if not built_evaluation["allowed"]:
            fail_installation(
                400,
                "构建产物未通过安全检查: "
                + "; ".join(built_evaluation["errors"][:3]),
            )
        post_build_risks = [
            risk
            for risk in self.scan_install_risks(
                str(root_path), json_name, built_meta, built_inspection
            )
            if risk.get("id") not in accepted_risk_ids
        ]
        if post_build_risks:
            raise PluginInstallationError(
                400,
                {
                    "ok": False,
                    "error": "构建产物引入了新的风险",
                    "risks": post_build_risks,
                },
            )
        if build_commands:
            from notmyfault.security.signing import (
                counter_sign_author_key as sign_author_key,
                self_sign_plugin,
            )

            self_sign_plugin(root_path, private_key=local_signing_key)
            sign_author_key(root_path, local_signing_key)
            final_inspection = inspect_plugin(root_path, plugin_type)
            final_evaluation = evaluate_plugin(final_inspection, mode)
            if not final_evaluation["allowed"]:
                fail_installation(
                    400,
                    "构建产物签名校验失败: "
                    + "; ".join(final_evaluation["errors"][:3]),
                )

    def _commit_install_tree(
        self,
        root_path: Path,
        destination: Path,
        obsolete: tuple[Path, ...],
        plugin_id: str,
        json_name: str,
        plugin_type: str,
        mode: str,
        accepted_risk_ids: set[Any],
    ) -> list[Path]:
        installed_hashes: dict[str, str] = {}

        def validate_staging(staging: Path) -> None:
            written_meta = read_plugin_manifest(staging / json_name)
            inspection = inspect_plugin(staging, plugin_type)
            staging_evaluation = evaluate_plugin(inspection, mode)
            new_risks = [
                risk
                for risk in self.scan_install_risks(
                    str(staging), json_name, written_meta, inspection
                )
                if risk.get("id") not in accepted_risk_ids
            ]
            if not staging_evaluation["allowed"]:
                raise ValueError(
                    "安装后校验失败，已恢复旧版本: "
                    + "; ".join(staging_evaluation["errors"][:3])
                )
            if new_risks:
                error = ValueError(
                    "安装后校验失败，已恢复旧版本: 构建产物引入了新的风险"
                )
                error.risks = new_risks
                raise error
            installed_hashes.update(inspection.tree.file_snapshot)

        try:
            return self._transaction.install_tree(
                root_path,
                destination,
                validate=validate_staging,
                keep_backup=True,
                obsolete_destinations=obsolete,
                commit=lambda _destination: record_plugin_hashes(
                    self._paths.plugin_manifest_file,
                    plugin_id,
                    installed_hashes,
                    obsolete_plugin_ids=tuple(path.name for path in obsolete),
                ),
            )
        except ValueError as error:
            body: Dict[str, Any] = {"ok": False, "error": str(error)}
            risks = getattr(error, "risks", None)
            if risks is not None:
                body["risks"] = risks
            raise PluginInstallationError(400, body) from error
        except PluginInstallCleanupError as error:
            log_install_exception("install_cleanup", error)
            raise PluginInstallationError(
                500,
                {"ok": False, "error": "插件已安装，但清理旧备份失败，请检查备份目录"},
            ) from error
        except PluginInstallRollbackError as error:
            log_install_exception("install_rollback", error)
            raise PluginInstallationError(
                500,
                {"ok": False, "error": "安装失败，旧版本未能完全恢复，请检查插件目录和备份"},
            ) from error
        except OSError as error:
            raise PluginInstallationError(
                500,
                {"ok": False, "error": "安装失败，插件目录已恢复到安装前状态"},
            ) from error

    def _cleanup_old_backups(
        self, package_name: str, kept_backups_list: list[Path]
    ) -> None:
        try:
            kept_backups = set(kept_backups_list)
            for old_backup in backups_for_package(self._paths, package_name):
                if old_backup not in kept_backups:
                    self._file_system.remove_tree(old_backup)
        except OSError as error:
            raise PluginInstallationError(
                500,
                {"ok": False, "error": "插件已安装，但清理旧备份失败，请检查备份目录"},
            ) from error

    @staticmethod
    def _run_build_hook(root_path: Path, meta: Dict[str, Any]) -> None:
        run_build_hook(
            root_path, meta, signature_kind_fn=plugin_signature_kind
        )
