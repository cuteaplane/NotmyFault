"""插件元数据 Schema。"""

import importlib.util
import inspect
import json
from pathlib import Path

import pytest

from notmyfault.plugin_api import HOST_API_VERSION
from notmyfault.security.plugin_checks import inspect_plugin
from notmyfault.security.plugin_schema import validate_plugin_meta
from notmyfault.security.plugin_schema import check_payload_contract
from notmyfault.security.plugin_schema import scan_plugins

# 这两个能力在载入阶段就被否掉，不需要在 permissions 里声明
FORBIDDEN_CAPABILITIES = frozenset({"self_elevation", "dynamic_exec"})
# 这三项对应底层实现，转调平台门面后不再保留在清单中
IMPLEMENTATION_PERMISSIONS = frozenset({"native_api", "external_binary", "registry"})
EXPECTED_POLL_V1_TRIGGERS = frozenset({
    "audio_device", "battery_level", "clipboard", "cron_schedule",
    "directory_quiescent", "file_content", "folder_monitor", "idle_detect",
    "path_exists", "process_state", "session_lock", "system_resource",
    "system_startup", "time_schedule", "usb_insert", "wifi_network",
    "window_title",
})


def make_meta(**overrides):
    meta = {
        "id": "demo",
        "name": "演示插件",
        "description": "演示用插件",
        "version_code": 1,
        "version": "1.0",
        "package_name": "com.test.demo",
    }
    meta["trigger_api" if "trigger_api" in overrides else "execution_api"] = "event-v2" if "trigger_api" in overrides else "context-v1"
    meta.update(overrides)
    return meta


@pytest.mark.parametrize("kind", ["action", "trigger"])
def test_required_and_optional_capabilities_validate(kind):
    overrides = {"trigger_api": "event-v2"} if kind == "trigger" else {}
    meta = make_meta(
        requires_capabilities=["media.control"],
        optional_capabilities=["audio.control"],
        **overrides,
    )
    assert validate_plugin_meta(meta, kind) == (True, [])


@pytest.mark.parametrize("field", ["requires_capabilities", "optional_capabilities"])
@pytest.mark.parametrize("value", [
    None, "display.power", [], [None], [""], [" "], [["display.power"]],
    ["unknown.capability"], ["display.power", "display.power"],
])
def test_capability_declarations_reject_invalid_values(field, value):
    valid, errors = validate_plugin_meta(make_meta(**{field: value}), "action")
    assert not valid
    assert errors


def test_required_and_optional_capabilities_must_not_overlap():
    valid, errors = validate_plugin_meta(make_meta(
        requires_capabilities=["display.power"],
        optional_capabilities=["display.power"],
    ), "action")
    assert not valid
    assert any("不能重复" in error for error in errors)


@pytest.mark.parametrize("kind", ["action", "trigger"])
def test_builtin_manifests_validate(kind):
    root = Path(__file__).resolve().parents[1] / f"{kind}s"
    paths = sorted(root.glob(f"*/{kind}.json"))
    assert paths
    for path in paths:
        raw = path.read_text(encoding="utf-8")
        meta = json.loads(raw)
        valid, errors = validate_plugin_meta(meta, kind)
        assert valid, f"{path}: {errors}"
        assert meta.get("origin") == "builtin", path.parent.name
        assert meta.get("engines") == {"notmyfault_api": HOST_API_VERSION}, path.parent.name
        assert isinstance(meta.get("permissions"), list), path.parent.name
        if "platforms" in meta:
            assert len(meta["platforms"]) == 1, f"{path.parent.name}: 多平台插件不应限制 platforms"
        assert raw == json.dumps(meta, ensure_ascii=False, indent=4) + "\n", f"{path.parent.name}: 清单格式未统一"


def test_builtin_action_manifests_declare_retry_safety_and_valid_contracts():
    manifests = sorted((Path(__file__).resolve().parents[1] / "actions").glob("*/action.json"))
    assert manifests
    for path in manifests:
        meta = json.loads(path.read_text(encoding="utf-8"))
        valid, errors = validate_plugin_meta(meta, "action")
        assert valid, f"{path.parent.name}: {errors}"
        assert isinstance(meta.get("idempotent"), bool), path.parent.name


BAD_FIELD_VALUES = (None, 5, True, "x", [], {})


def test_validate_plugin_meta_reports_instead_of_raising():
    """元数据是插件作者写的，字段类型不对只能报错，不能让校验器自己抛异常。"""
    fields = (
        "id", "name", "description", "version_code", "version",
        "package_name", "platforms", "permissions", "params", "outputs",
        "security", "contributes", "requires_capabilities", "optional_capabilities", "engines",
        "origin", "execution_mode",
    )
    for field in fields:
        for value in BAD_FIELD_VALUES:
            meta = make_meta(**{field: value})
            valid, errors = validate_plugin_meta(meta, "action")
            assert isinstance(valid, bool), (field, value)
            assert isinstance(errors, list), (field, value)

    valid, errors = validate_plugin_meta(
        make_meta(params=None, security={"literal_only_params": ["p"]}), "action"
    )
    assert valid is False
    assert errors


@pytest.mark.parametrize("overrides", [
    {"outputs": [{"name": "value", "type": "string", "summary": []}]},
    {"params": [{"name": "value", "type": [], "description": "x"}]},
    {"params": [{"name": "value", "type": "string", "summary": []}]},
    {"security": {"rule_approval": [], "literal_only_params": [], "admin_executables": []}},
    {"platforms": [[]]},
    {"requires_capabilities": [[]]},
    {"contributes": {"commands": [{"id": "c1", "title": "t", "handler": "a.py:f"}],
                     "views": [{"id": "v1", "title": "t", "page": "a.html", "commands": [[]]}],
                     "data_types": [{"id": "d1", "version": 1, "binding": []}],
                     "parameter_editors": [{"id": "e1", "parameter": [], "command": "c1",
                                            "ui": {"control": []}}]}},
])
def test_nested_malformed_metadata_reports_instead_of_raising(overrides):
    valid, errors = validate_plugin_meta(make_meta(**overrides), "action")
    assert valid is False
    assert errors


@pytest.mark.parametrize(
    "kind, json_name",
    [("action", "action.json"), ("trigger", "trigger.json")],
)
def test_builtin_manifests_declare_every_capability_their_code_uses(kind, json_name):
    plugin_root = Path(__file__).resolve().parents[1]
    meta_paths = sorted((plugin_root / f"{kind}s").glob(f"*/{json_name}"))
    assert meta_paths
    for meta_path in meta_paths:
        plugin_id = meta_path.parent.name
        inspection = inspect_plugin(str(meta_path.parent), kind, "builtin")
        detected = set(inspection.capabilities) - FORBIDDEN_CAPABILITIES
        declared = set(inspection.meta.get("permissions") or [])
        missing = sorted(detected - declared)
        assert not missing, f"{plugin_id}: 代码用到但未声明的能力 {missing}"
        extra = (declared & IMPLEMENTATION_PERMISSIONS) - detected
        # open_url 用标准库 webbrowser 启动系统浏览器，静态扫描不会检出 external_binary
        if kind == "action" and plugin_id == "open_url":
            extra -= {"external_binary"}
        assert not extra, f"{plugin_id}: 清单残留未使用的实现权限 {sorted(extra)}"


def test_shared_types_and_structured_ports_validate_through_plugin_metadata():
    meta = make_meta(
        contributes={"data_types": [{
            "id": "row", "version": 1, "binding": "shared", "label": "记录",
            "schema": {"type": "object", "properties": {"name": "text"}, "required": ["name"]},
        }]},
        params=[{"name": "rows", "label": "记录", "type": "textarea", "value_type": {"type": "array", "items": "com.test.demo/row@1"}}],
        outputs=[{"name": "count", "label": "数量", "type": "number", "value_type": "int"}],
    )
    assert validate_plugin_meta(meta, "action") == (True, [])
    assert check_payload_contract(meta["outputs"], {"count": 2}) == []
    assert check_payload_contract(meta["outputs"], {"count": True})
    assert check_payload_contract(meta["outputs"], {"count": 2.5})
    meta["contributes"]["data_types"][0].pop("schema")
    assert validate_plugin_meta(meta, "action")[0] is False
    meta["contributes"]["data_types"][0]["binding"] = "private"
    meta["params"][0]["value_type"] = {"type": "array", "items": "misspelled"}
    assert validate_plugin_meta(meta, "action")[0] is False


@pytest.mark.parametrize("sampling_api,trigger_api,valid", [
    ("poll-v1", "event-v2", True),
    ("poll-v1", "event-v1", False),
    ("poll-v2", "event-v2", False),
])
def test_sampling_api_requires_supported_event_contract(sampling_api, trigger_api, valid):
    result, errors = validate_plugin_meta(make_meta(sampling_api=sampling_api, trigger_api=trigger_api), "trigger")
    assert result is valid
    assert bool(errors) is not valid


class TestValidatePluginMetaPermissions:
    @pytest.mark.parametrize("editor_type", ["unknown_editor", "uia_selector"])
    def test_param_rejects_invalid_editor_type(self, editor_type):
        ok, errors = validate_plugin_meta(
            make_meta(params=[{
                "name": "target",
                "type": editor_type,
                "label": "屏幕控件",
                "value_type": "object",
            }]),
            "action",
        )
        assert ok is False
        assert any(f"type 无效: '{editor_type}'" in error for error in errors)

    def test_param_required_flag_is_boolean(self):
        ok, errors = validate_plugin_meta(
            make_meta(params=[{
                "name": "target",
                "type": "string",
                "label": "屏幕控件",
                "required": "yes",
            }]),
            "action",
        )
        assert ok is False
        assert "params[0].required 必须为布尔值" in errors

    def test_unsafe_parameter_names_are_rejected(self):
        for name in ("__proto__", "constructor", "prototype", "space key"):
            ok, errors = validate_plugin_meta(
                make_meta(params=[{"name": name, "type": "string", "label": "值"}]),
                "action",
            )
            assert ok is False
            assert "params[0].name 不是安全字段名" in errors

    def test_action_cancellation_contract_requires_context_execution(self):
        ok, errors = validate_plugin_meta(
            make_meta(
                execution_api="context-v1",
                cancellation_api="runtime-v1",
            ),
            "action",
        )
        assert ok is True
        assert errors == []

        ok, errors = validate_plugin_meta(
            make_meta(execution_api=None, cancellation_api="runtime-v1"), "action"
        )
        assert ok is False
        assert (
            "cancellation_api=runtime-v1 需要 execution_api=context-v1"
            in errors
        )

    def test_action_cancellation_contract_rejects_unknown_version(self):
        ok, errors = validate_plugin_meta(
            make_meta(
                execution_api="context-v1",
                cancellation_api="runtime-v2",
            ),
            "action",
        )
        assert ok is False
        assert "cancellation_api 目前仅支持 runtime-v1" in errors

    def test_isolated_action_rejects_runtime_cancellation(self):
        ok, errors = validate_plugin_meta(
            make_meta(
                execution_mode="isolated",
                execution_api="context-v1",
                cancellation_api="runtime-v1",
            ),
            "action",
        )
        assert ok is False
        assert "isolated 动作暂不支持 cancellation_api" in errors

    def test_action_idempotent_flag_is_boolean(self):
        ok, errors = validate_plugin_meta(make_meta(idempotent=True), "action")
        assert ok is True
        assert errors == []

        ok, errors = validate_plugin_meta(make_meta(idempotent="yes"), "action")
        assert ok is False
        assert "字段 'idempotent' 必须是布尔值" in errors

    def test_valid_permissions(self):
        ok, errors = validate_plugin_meta(
            make_meta(permissions=["network", "filesystem"]), "action"
        )
        assert ok is True
        assert errors == []

    def test_unknown_permissions(self):
        ok, errors = validate_plugin_meta(make_meta(permissions=["warp"]), "action")
        assert ok is False
        assert any("未知权限类型: 'warp'" in e for e in errors)

    def test_permissions_not_list(self):
        ok, errors = validate_plugin_meta(make_meta(permissions="network"), "action")
        assert ok is False
        assert any("'permissions' 必须是数组" in e for e in errors)

    def test_permission_item_not_string(self):
        ok, errors = validate_plugin_meta(make_meta(permissions=[42]), "action")
        assert ok is False
        assert any("permissions 中的值必须是字符串" in e for e in errors)

    def test_origin_field(self):
        for origin in ("builtin", "user", "third_party"):
            ok, errors = validate_plugin_meta(make_meta(origin=origin), "action")
            assert ok is True, errors

    def test_origin_invalid(self):
        ok, errors = validate_plugin_meta(make_meta(origin="alien"), "action")
        assert ok is False
        assert any("origin invalid: alien" in e for e in errors)

    def test_isolated_mode_is_valid_for_every_origin(self):
        for origin in ("builtin", "user", "third_party"):
            ok, errors = validate_plugin_meta(
                make_meta(origin=origin, execution_mode="isolated"), "action"
            )
            assert ok is True, errors

            ok, errors = validate_plugin_meta(
                make_meta(
                    origin=origin,
                    execution_mode="isolated",
                    permissions=["admin"],
                    security={"admin_executables": ["cmd.exe"]},
                ),
                "action",
            )
            assert ok is False
            assert "isolated 动作暂不支持 admin 权限" in errors

    def test_trigger_accepts_typed_outputs(self):
        meta = make_meta(trigger_api="event-v2",
            outputs=[{"name": "path", "type": "text", "label": "文件路径"}]
        )
        ok, errors = validate_plugin_meta(meta, "trigger")
        assert ok is True
        assert errors == []

    def test_outputs_reject_invalid_type(self):
        meta = make_meta(trigger_api="event-v2",
            outputs=[{"name": "x", "type": "weird", "label": "l"}]
        )
        ok, errors = validate_plugin_meta(meta, "trigger")
        assert ok is False
        assert any("outputs[0].type 无效" in e for e in errors)

    def test_outputs_reject_duplicate_names(self):
        meta = make_meta(trigger_api="event-v2",
            outputs=[
                {"name": "x", "type": "text", "label": "l"},
                {"name": "x", "type": "float", "label": "l2"},
            ]
        )
        ok, errors = validate_plugin_meta(meta, "trigger")
        assert ok is False
        assert any("重复名称: x" in e for e in errors)

    @pytest.mark.parametrize("outputs", [["count"], [5], [{"name": "count", "type": "number", "label": "数量"}, "count"]])
    def test_outputs_must_be_object_array(self, outputs):
        ok, errors = validate_plugin_meta(
            make_meta(trigger_api="event-v2", outputs=outputs), "trigger"
        )
        assert ok is False
        assert errors

    def test_outputs_single_object_wrapper_is_rejected(self):
        ok, errors = validate_plugin_meta(
            make_meta(trigger_api="event-v2", outputs={"name": "count", "type": "number", "label": "数量"}),
            "trigger",
        )
        assert ok is False
        assert errors

    def test_summary_policy_is_validated_for_params_and_outputs(self):
        meta = make_meta(
            params=[{
                "name": "token",
                "type": "string",
                "label": "令牌",
                "sensitive": True,
                "summary": "hidden",
            }],
            outputs=[{
                "name": "count",
                "type": "number",
                "label": "数量",
                "summary": "value",
            }],
        )

        ok, errors = validate_plugin_meta(meta, "action")

        assert ok is True
        assert errors == []

    def test_invalid_summary_policy_and_sensitive_type_are_rejected(self):
        meta = make_meta(
            params=[{
                "name": "token",
                "type": "string",
                "label": "令牌",
                "sensitive": "yes",
                "summary": "raw",
            }],
            outputs=[{
                "name": "result",
                "type": "string",
                "label": "结果",
                "summary": "raw",
            }],
        )

        ok, errors = validate_plugin_meta(meta, "action")

        assert ok is False
        assert any("params[0].sensitive 必须为布尔值" in error for error in errors)
        assert any("params[0].summary 无效" in error for error in errors)
        assert any("outputs[0].summary 无效" in error for error in errors)


class TestMacroParams:
    def test_macro_param_and_capture_only_are_supported(self):
        meta = make_meta(params=[{
            "name": "macro",
            "label": "操作宏",
            "type": "macro",
            "capture_only": True,
        }])
        ok, errors = validate_plugin_meta(meta, "action")
        assert ok is True, errors

    def test_capture_only_must_be_boolean(self):
        meta = make_meta(params=[{
            "name": "macro",
            "label": "操作宏",
            "type": "macro",
            "capture_only": "yes",
        }])
        ok, errors = validate_plugin_meta(meta, "action")
        assert ok is False
        assert any("capture_only 必须为布尔值" in error for error in errors)


@pytest.mark.parametrize("kind,field,current", [("action", "execution_api", "context-v1"), ("trigger", "trigger_api", "event-v2")])
@pytest.mark.parametrize("value", [None, "legacy", "event-v1"])
def test_removed_entry_contracts_are_rejected(kind, field, current, value):
    meta = make_meta(**{field: current})
    meta.pop("execution_api" if kind == "trigger" else "trigger_api", None)
    if value is None:
        meta.pop(field)
    else:
        meta[field] = value
    valid, errors = validate_plugin_meta(meta, kind)
    assert not valid
    assert any(field in error for error in errors)


@pytest.mark.parametrize("field", ["precondition_api", "item_type"])
def test_removed_manifest_fields_are_rejected(field):
    meta = make_meta()
    if field == "precondition_api":
        meta[field] = "context-v1"
    else:
        meta["outputs"] = [{"name": "files", "label": "文件", "type": {"type": "array", "items": "text"}, "item_type": "text"}]
    valid, errors = validate_plugin_meta(meta, "action")
    assert not valid
    assert any(field in error for error in errors)


@pytest.mark.parametrize("kind", ["action", "trigger"])
@pytest.mark.parametrize("value", [True, False])
def test_manifest_enabled_field_is_rejected(kind, value):
    meta = make_meta(trigger_api="event-v2") if kind == "trigger" else make_meta()
    assert validate_plugin_meta(meta, kind)[0] is True
    meta["enabled"] = value
    valid, errors = validate_plugin_meta(meta, kind)
    assert valid is False
    assert any("enabled" in error for error in errors)


def test_payload_contract_rejects_non_object_declarations():
    assert check_payload_contract(["count"], {"count": 1})
    assert check_payload_contract(
        [{"name": "count", "type": "number"}, "count"], {"count": 1}
    )
    assert check_payload_contract("count", {"count": 1})
    assert check_payload_contract({"name": "count", "type": "number"}, {"count": 1})
    assert check_payload_contract([], {"count": 1}) == []
    assert check_payload_contract(None, {"count": 1}) == []


def test_binding_layer_rejects_non_object_field_declarations():
    from notmyfault.core.binding_schema import output_type
    from notmyfault.core.data_types import DataTypeError

    schema = output_type({"outputs": [{"name": "count", "type": "number"}]})
    assert schema["properties"]["count"]["type"] == "number"
    with pytest.raises(DataTypeError):
        output_type({"outputs": ["count"]})
    with pytest.raises(DataTypeError):
        output_type({"params": [5]}, parameters=True)


def test_scan_plugins_returns_valid_manifests_without_enabled(tmp_path):
    root = tmp_path / "actions"
    plain = root / "plain"
    plain.mkdir(parents=True)
    (plain / "action.json").write_text(
        json.dumps(make_meta(id="plain")), encoding="utf-8"
    )
    flagged = root / "flagged"
    flagged.mkdir(parents=True)
    (flagged / "action.json").write_text(
        json.dumps(make_meta(id="flagged", enabled=True)), encoding="utf-8"
    )

    scanned = scan_plugins(str(tmp_path), "actions", "action.json")

    assert list(scanned) == ["plain"]


def test_builtin_trigger_manifests_use_event_v2():
    manifests = sorted((Path(__file__).resolve().parents[1] / "triggers").glob("*/trigger.json"))
    assert manifests
    poll_v1_triggers = set()
    for path in manifests:
        meta = json.loads(path.read_text(encoding="utf-8"))
        valid, errors = validate_plugin_meta(meta, "trigger")
        assert valid, f"{path.parent.name}: {errors}"
        assert meta["trigger_api"] == "event-v2"
        if meta.get("sampling_api") == "poll-v1":
            poll_v1_triggers.add(path.parent.name)
            spec = importlib.util.spec_from_file_location(
                f"schema_check_{path.parent.name}", path.with_name("trigger.py")
            )
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            sampler_factory = getattr(module, "create_sampler", None)
            assert callable(sampler_factory), f"{path.parent.name}: 缺少 create_sampler"
            inspect.signature(sampler_factory).bind(None)
    assert poll_v1_triggers == EXPECTED_POLL_V1_TRIGGERS
