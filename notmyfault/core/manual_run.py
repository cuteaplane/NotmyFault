"""从 Dashboard 手动运行规则时校验快照并构造运行上下文"""

from __future__ import annotations

import copy
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Dict, List, Optional, TypedDict

from notmyfault.core.binding_schema import prepare_binding_context, rule_step_output_fields
from notmyfault.core.bindings import BindingResolutionError
from notmyfault.core.data_types import DataTypeError, normalize_fields
from notmyfault.core.graph_runtime import current_group_path
from notmyfault.core.predicates import values_equal
from notmyfault.core.workflow import build_context
from notmyfault.core.workflow_graph import (
    NATIVE_NODES,
    NON_ACTION_NODES,
    execution_nodes,
    find_graph_node,
    find_graph_scope,
    get_all_rule_events,
    iter_rule_actions,
)
from notmyfault.values import hold_value, plain_value, secret_value

if TYPE_CHECKING:
    from notmyfault.core.event_bus import EventBus
    from notmyfault.core.generation_manager import Generation, GenerationManager
    from notmyfault.core.run_context import RunState


class ManualTestData(TypedDict):

    start_step_id: str
    end_step_id: str
    assertions: List[Dict[str, Any]]
    provided_trigger_ids: tuple[str, ...]
    candidate_trigger_types: tuple[str, ...]
    variable_values: Optional[Dict[str, Any]]


class ManualTriggerData(TypedDict):
    """手动运行时调用方提供的一个触发器载荷"""

    type: str
    payload: Any
    config: Any


class ManualStepRecord(TypedDict):
    """测试时由调用方提供的上游步骤结果"""

    type: str
    status: str
    result: Any
    error: None
    provided: bool


class RunTriggeredPayload(TypedDict):
    """run.triggered 事件载荷"""

    rule_id: str
    run_id: str
    rule_name: str
    event_type: str
    action_count: int
    start_step_id: str
    end_step_id: str
    assertion_count: int
    event_payload: Any


@dataclass(frozen=True, slots=True)
class PreparedManualRun:
    rule: dict[str, Any]
    context: RunState
    event: RunTriggeredPayload


def build_manual_run(
    rule: Dict[str, Any],
    rule_index: int = -1,
    *,
    run_id: str,
    generations: "GenerationManager",
    event_bus: "EventBus",
    generation: Optional["Generation"] = None,
    trigger_payloads: Optional[Dict[str, Dict[str, Any]]] = None,
    event_payload: Optional[Dict[str, Any]] = None,
    step_outputs: Optional[Dict[str, Any]] = None,
    start_step_id: str = "",
    end_step_id: str = "",
    test_assertions: Optional[List[Dict[str, Any]]] = None,
    variable_values: Optional[Dict[str, Any]] = None,
) -> PreparedManualRun | str:
    rule_name = rule.get("name", f"规则 #{rule_index + 1}")
    rule_id = rule.get("rule_id", "")
    manual_payload = (
        dict(event_payload)
        if isinstance(event_payload, dict)
        else {"source": "dashboard", "rule_index": rule_index}
    )
    context = build_context(rule_name, "manual", manual_payload, [], rule_id, run_id)
    try:
        prepared = generations.prepare([rule], validate=False)
    except ValueError as error:
        return str(error)
    plugins = prepared.plugins
    compiled = prepared.compiled[rule_id]
    rule = compiled.source
    context["_plugins"] = plugins
    context["_compiled_rule"] = compiled
    context["_compiled_refs"] = compiled.references
    context["_trigger_configs"] = prepared.contexts[rule_id]["_trigger_configs"]
    selected_count = sum(
        node["type"] not in NON_ACTION_NODES
        for node, _path in execution_nodes(rule["workflow"], start_step_id, end_step_id)
    )
    if start_step_id and find_graph_node(rule["workflow"], start_step_id) is None:
        return "测试入口节点不存在"
    if end_step_id and find_graph_node(rule["workflow"], end_step_id) is None:
        return "测试结束节点不存在"
    manual_test: ManualTestData = {
        "start_step_id": start_step_id,
        "end_step_id": end_step_id,
        "assertions": copy.deepcopy(test_assertions or []),
        "provided_trigger_ids": tuple(trigger_payloads or {}),
        "variable_values": variable_values,
        "candidate_trigger_types": tuple(dict.fromkeys(
            event.get("type", "") for event in get_all_rule_events(rule)
            if isinstance(event.get("type"), str)
        )),
    }
    context["manual_test"] = manual_test
    if isinstance(step_outputs, dict) and step_outputs and start_step_id:
        available = find_graph_scope(rule["workflow"], start_step_id)["possible"]
        native_fields = rule_step_output_fields(rule, plugins.triggers_meta, plugins.actions_meta)
        for action, _path in iter_rule_actions(rule):
            step_id = action["binding_id"]
            if step_id not in available or step_id not in step_outputs:
                continue
            try:
                provided = normalize_fields(
                    step_outputs[step_id], native_fields.get(step_id) if action.get('type') in NATIVE_NODES else plugins.actions_meta.get(action.get("type"), {}).get("outputs"),
                    prepared.registry, wrap_sensitive=True, partial=True,
                )
            except DataTypeError as error:
                return str(error)
            record: ManualStepRecord = {
                "type": action.get("type", "action"),
                "status": "ok",
                "result": provided,
                "error": None,
                "provided": True,
            }
            context["steps"][step_id] = hold_value(record)
    supplied_trigger_payloads = trigger_payloads if isinstance(trigger_payloads, dict) else {}
    context["triggers"] = {
        event.get("binding_id"): ManualTriggerData(
            type=event.get("type", ""),
            payload=copy.deepcopy(supplied_trigger_payloads[event.get("binding_id")]),
            config=copy.deepcopy(event.get("params", {})),
        )
        for event in get_all_rule_events(rule)
        if isinstance(event.get("binding_id"), str)
        and event.get("binding_id") in supplied_trigger_payloads
    }
    try:
        prepare_binding_context(rule, context, plugins.triggers_meta, plugins.actions_meta)
    except (DataTypeError, BindingResolutionError) as error:
        return str(error)
    if generation is not None:
        if generation.snapshot.compiled[rule_id].digest != compiled.digest:
            return "规则运行版本已变化，请刷新后重试"
        context["_generation"] = generation
    else:
        context["_standalone_snapshot"] = True
    observation = event_bus.observe_events(compiled, trigger_payloads or {})
    context["_event_observation"] = observation
    if observation is not None:
        timestamp = observation.clock.monotonic()
        observation.seed([
            {"binding_id": identity, "event": {"type": trigger["type"], "params": trigger.get("config", {})}, "payload": trigger["payload"], "timestamp": timestamp}
            for identity, trigger in context["triggers"].items() if identity in supplied_trigger_payloads
        ])
    triggered_payload: RunTriggeredPayload = {
        "rule_id": rule_id,
        "run_id": run_id,
        "rule_name": rule_name,
        "event_type": "manual",
        "action_count": selected_count,
        "start_step_id": start_step_id,
        "end_step_id": end_step_id,
        "assertion_count": len(test_assertions or []),
        "event_payload": context["event"]["payload"],
    }
    return PreparedManualRun(rule, context, triggered_payload)


_MISSING = object()


def _assertion_value(context: Dict[str, Any], assertion: Dict[str, Any]) -> Any:
    step = context.get("steps", {}).get(assertion.get("step_id"))
    if not isinstance(step, dict) or step.get("status") != "ok":
        return _MISSING
    current = step.get("result", _MISSING)
    for segment in assertion.get("path", []):
        current = secret_value(current)
        if isinstance(current, list) and isinstance(segment, int) and not isinstance(segment, bool) and 0 <= segment < len(current):
            current = current[segment]
            continue
        if not isinstance(current, dict) or segment not in current:
            return _MISSING
        current = current[segment]
    return current


def _assertion_matches(actual: Any, operator: str, expected: Any) -> bool:
    if operator == "exists":
        return actual is not _MISSING
    if actual is _MISSING:
        return False
    actual, expected = plain_value(actual), plain_value(expected)
    if operator == "equals":
        return values_equal(actual, expected)
    if operator == "contains":
        if isinstance(actual, str) and isinstance(expected, str):
            return expected in actual
        if isinstance(actual, list):
            return any(values_equal(item, expected) for item in actual)
        if isinstance(actual, dict):
            if isinstance(expected, dict):
                return all(key in actual and values_equal(actual[key], value) for key, value in expected.items())
            return isinstance(expected, str) and expected in actual
        return False
    if operator in {"gt", "gte", "lt", "lte"}:
        if isinstance(actual, bool) or isinstance(expected, bool):
            return False
        if not isinstance(actual, (int, float, Decimal)) or not isinstance(expected, (int, float, Decimal)):
            return False
        return {
            "gt": actual > expected,
            "gte": actual >= expected,
            "lt": actual < expected,
            "lte": actual <= expected,
        }[operator]
    return False


def check_step_results(
    context: Dict[str, Any],
    rule_name: str,
) -> Dict[str, Any] | None:
    manual_test = context.get("manual_test")
    assertions = manual_test.get("assertions") if isinstance(manual_test, dict) else None
    if not assertions:
        return None
    results = []
    for assertion in assertions:
        actual = _assertion_value(context, assertion)
        operator = assertion.get("operator", "")
        passed = _assertion_matches(actual, operator, assertion.get("expected"))
        path = assertion.get("path", [])
        results.append({
            "step_id": assertion.get("step_id", ""),
            "path": path,
            "operator": operator,
            "passed": passed,
            "message": "符合预期" if passed else (
                "动作结果或字段不存在" if actual is _MISSING else "动作结果不符合预期"
            ),
        })
    summary = {
        "run_id": str(context.get("run", {}).get("id", "")), "group_path": current_group_path(context),
        "rule_id": context.get("rule", {}).get("id", ""),
        "rule_name": rule_name,
        "passed": sum(1 for result in results if result["passed"]),
        "total": len(results),
        "results": results,
    }
    return summary
