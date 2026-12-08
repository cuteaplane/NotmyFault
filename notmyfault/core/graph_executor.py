from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from notmyfault.core.bindings import BindingResolutionError, BindingSkip, resolve_value
from notmyfault.core.canvas_workflow import CanvasProgram
from notmyfault.core.graph_runtime import OpenGroup, graph_state
from notmyfault.core.predicates import event_occurrences
from notmyfault.core.workflow_graph import evaluate_group_branches
from notmyfault.values import hold_value


class NodeOutcome(Enum):
    SUCCESS = "success"
    FAILURE = "failure"
    CONTINUE = "continue"


@dataclass(frozen=True, slots=True)
class ExecutedNode:
    outcome: NodeOutcome
    following: str | None = None


class GraphExecutor:
    def __init__(self, clock, on_event, status_lookup, execute_node):
        self._clock = clock
        self._on_event = on_event
        self._status_lookup = status_lookup
        self._execute_node = execute_node

    def cancel_groups(self, rule_name, context):
        state = graph_state(context)
        for group in reversed(list(state.open_groups)):
            node, started, path = group.node, group.started, group.path
            context["steps"][node["binding_id"]] = {"type": node["type"], "status": "cancelled", "result": None, "error": "运行已取消"}
            self.group_event("run.group.failed", node, rule_name, context, status="cancelled", group_path=path,
                error={"code": "action_cancelled", "message": "运行已取消"}, duration_ms=round((self._clock.monotonic() - started) * 1000))
        state.group_path = []

    def group_event(self, kind, node, rule_name, context, **data):
        state = graph_state(context)
        if kind == "run.group.entered":
            state.open_groups.append(OpenGroup(node, self._clock.monotonic(), list(state.group_path)))
        elif kind in ("run.group.completed", "run.group.failed", "run.group.skipped"):
            state.open_groups = [group for group in state.open_groups if group.node["binding_id"] != node["binding_id"]]
        payload = {"step_id": node["binding_id"], "action_type": node["type"],
            "rule_name": rule_name, "rule_id": context.get("rule", {}).get("id", ""),
            "run_id": str(context.get("run", {}).get("id", "")), "group_path": list(state.group_path), **data}
        self._on_event(kind, payload)
        step_kind = {"run.group.entered": "run.step.started", "run.group.waiting": "run.step.waiting",
            "run.group.awakened": "run.step.resumed", "run.group.completed": "run.step.succeeded",
            "run.group.skipped": "run.step.skipped",
            "run.group.failed": "run.step.timed_out" if data.get("status") == "timed_out" else "run.step.cancelled" if data.get("status") == "cancelled" else "run.step.failed"}.get(kind)
        if step_kind is not None:
            self._on_event(step_kind, payload)

    def _select_group_branch(self, node, context, program, evaluated):
        state = graph_state(context)
        choices = state.entry_choices
        identity = node['binding_id']
        if identity in choices:
            return choices[identity]
        observation = context.get('_event_observation')
        occurred = observation.apply_snapshot(context) if observation is not None else event_occurrences(context)
        statuses = {}
        def lookup(identity):
            if self._status_lookup is None:
                raise ValueError('当前执行环境不提供自动化运行状态')
            if identity not in statuses:
                statuses[identity] = self._status_lookup(identity)
            return statuses[identity]
        if node['type'] == 'trigger':
            return 'event' if program.evaluate(identity, context, status_lookup=lookup, occurred=occurred, records=evaluated) else None
        return evaluate_group_branches(node, context, evaluated, program=program, status_lookup=lookup, occurred=occurred)

    def execute(self, graph, rule_name, context, cancel, *, start_id=None, end_id=None):
        compiled = context.get('_compiled_rule')
        program = compiled.matcher_spec.graph if compiled is not None else CanvasProgram({'workflow': graph})
        return (yield from self._walk(program, rule_name, context, cancel, start_id=start_id, end_id=end_id))

    def _walk(self, program, rule_name, context, cancel, *, start_id=None, end_id=None,
              executed: dict[str, ExecutedNode] | None = None):
        state = graph_state(context)
        roots = program.roots()
        current = start_id or state.entry_root
        if current is None and isinstance(context.get('manual_test'), dict):
            # 手动测试未指定起点时执行所有独立触发入口。各入口共享已执行节点状态，
            # 多个入口在 merge 或其它共享控制流节点汇合后，后缀只执行一次。
            shared = executed if executed is not None else {}
            recovered = state.recovered_stop
            state.recovered_stop = False
            failed = False
            for root in roots:
                state.recovered_stop = False
                timed_out_before = {step_id for step_id, step in context.get('steps', {}).items()
                    if step.get('status') == 'timed_out'}
                ok = yield from self._walk(program, rule_name, context, cancel, start_id=root, end_id=end_id, executed=shared)
                recovered = recovered or state.recovered_stop
                state.recovered_stop = False
                failed = failed or not ok
                timed_out = any(step_id not in timed_out_before and step.get('status') == 'timed_out'
                    for step_id, step in context.get('steps', {}).items())
                if timed_out or cancel.is_set():
                    # 取消和超时立即中止；普通动作失败仍继续执行其余独立入口
                    return False
            if recovered and not failed:
                state.recovered_stop = True
            return not failed
        current = current or (roots[0] if roots else None)
        while current is not None:
            if cancel.is_set():
                return False
            if executed is not None and current in executed:
                # 共享节点已在本次手动测试的另一条入口执行过，直接复用结果
                record = executed[current]
                if record.outcome is NodeOutcome.SUCCESS:
                    return True
                if record.outcome is NodeOutcome.FAILURE:
                    return False
                if current == end_id:
                    break
                current = record.following
                continue
            observation = context.get('_event_observation')
            if observation is not None:
                observation.apply_snapshot(context)
            node = program.nodes[current]
            state.group_path = list(program.paths[current])
            kind, port = node['type'], 'next'
            started = self._clock.monotonic()
            if kind in ('event_group', 'logic', 'trigger'):
                self.group_event('run.group.entered', node, rule_name, context)
                fixed = current in state.entry_choices
                waiting = node.get('mode') == 'wait' or kind == 'trigger' and not fixed and (
                    program.scopes[current] is not None or program.predecessors.get(current))
                if waiting:
                    if observation is None:
                        raise ValueError('等待事件组需要当前运行的事件观察')
                    waiter = observation.wait_for(current, node.get('timeout_seconds'))
                    if not waiter.ready:
                        self.group_event('run.group.waiting', node, rule_name, context, reason='等待事件组合成立')
                        yield waiter
                    observation.capture_wait_matches(waiter.matches)
                    waiter.close()
                    if cancel.is_set() or waiter.timed_out:
                        status = 'cancelled' if cancel.is_set() else 'timed_out'
                        message = '运行已取消' if cancel.is_set() else '等待事件超时'
                        context['steps'][current] = {'type': kind, 'status': status, 'result': None, 'error': message}
                        self.group_event('run.group.failed', node, rule_name, context, status=status,
                            error={'code': 'action_cancelled' if cancel.is_set() else 'event_wait_timeout', 'message': message})
                        if executed is not None:
                            executed[current] = ExecutedNode(NodeOutcome.FAILURE)
                        return False
                    self.group_event('run.group.awakened', node, rule_name, context)
                evaluated = (state.entry_evaluated or {}).get(current, []) if fixed else []
                try:
                    port = self._select_group_branch(node, context, program, evaluated)
                except (ValueError, TypeError, BindingResolutionError) as error:
                    context['steps'][current] = {'type': kind, 'status': 'failed', 'result': None, 'error': str(error)}
                    self.group_event('run.group.failed', node, rule_name, context,
                        evaluated_branches=evaluated,
                        error={'code': getattr(error, 'code', 'condition_evaluation_failed'), 'message': str(error)})
                    if executed is not None:
                        executed[current] = ExecutedNode(NodeOutcome.FAILURE)
                    return False
                result = {'branch': port} if node.get('group_type') == 'if' else {'matched': port is not None}
                context['steps'][current] = {'type': kind, 'status': 'ok', 'result': result, 'error': None}
                self.group_event('run.group.selected', node, rule_name, context, branch=port, result=result, evaluated_branches=evaluated)
                self.group_event('run.group.completed', node, rule_name, context, branch=port, status='ok', result=result,
                    evaluated_branches=evaluated, duration_ms=round((self._clock.monotonic() - started) * 1000))
            elif kind == 'action_group':
                self.group_event('run.group.entered', node, rule_name, context)
                prior_timeouts = {step_id for step_id, step in context.get('steps', {}).items()
                    if step.get('status') == 'timed_out'}
                entry = program.successors.get((current, 'entry'))
                ok = True if entry is None else (yield from self._walk(
                    program, rule_name, context, cancel, start_id=entry, executed=executed))
                state.group_path = list(program.paths[current])
                group_timed_out = any(step_id not in prior_timeouts and step.get('status') == 'timed_out'
                    for step_id, step in context.get('steps', {}).items())
                message = None if ok else '组内动作失败'
                recovered = state.recovered_stop
                try:
                    result = {name: resolve_value(expression, context, location=f'{current}.exports.{name}')
                        for name, expression in node.get('exports', {}).items()} if ok and not recovered else None
                except BindingSkip as error:
                    context['steps'][current] = {'type': kind, 'status': 'skipped', 'result': None, 'error': None}
                    self.group_event('run.group.skipped', node, rule_name, context, status='skipped', reason=str(error))
                    following = program.successors.get((current, 'next'))
                    if executed is not None:
                        executed[current] = ExecutedNode(NodeOutcome.CONTINUE, following)
                    current = following
                    continue
                except (BindingResolutionError, ValueError, TypeError) as error:
                    result, ok, message = None, False, str(error)
                status = 'recovered' if recovered and ok else 'ok' if ok else 'timed_out' if group_timed_out else 'cancelled' if cancel.is_set() else 'failed'
                context['steps'][current] = {'type': kind, 'status': status, 'result': hold_value(result), 'error': message}
                self.group_event('run.group.completed' if ok else 'run.group.failed', node, rule_name, context,
                    result=result, status=status, error=None if ok else {'code': 'action_execution_failed', 'message': message},
                    duration_ms=round((self._clock.monotonic() - started) * 1000))
                if recovered:
                    if executed is not None:
                        executed[current] = ExecutedNode(NodeOutcome.SUCCESS if ok else NodeOutcome.FAILURE)
                    return ok
                if not ok and (state.in_recovery or node.get('on_error', 'stop') != 'continue'):
                    if executed is not None:
                        executed[current] = ExecutedNode(NodeOutcome.FAILURE)
                    return False
            elif kind == 'end':
                if executed is not None:
                    executed[current] = ExecutedNode(NodeOutcome.SUCCESS)
                return True
            elif kind != 'merge':
                ok = self._execute_node(node, rule_name, context)
                if not ok:
                    step_status = context['steps'][current]['status']
                    if cancel.is_set() or step_status in ('cancelled', 'timed_out') or state.in_recovery:
                        if executed is not None:
                            executed[current] = ExecutedNode(NodeOutcome.FAILURE)
                        return False
                    handler = program.successors.get((current, 'failure'))
                    if handler is not None:
                        self.group_event('run.recovery.entered', node, rule_name, context, recovery_group_id=handler)
                        previous_recovery = state.in_recovery
                        state.in_recovery = True
                        try:
                            recovered = yield from self._walk(
                                program, rule_name, context, cancel, start_id=handler, executed=executed)
                        finally:
                            state.in_recovery = previous_recovery
                        state.group_path = list(program.paths[current])
                        self.group_event('run.recovery.completed' if recovered else 'run.recovery.failed', node,
                            rule_name, context, recovery_group_id=handler)
                        if not recovered:
                            if executed is not None:
                                executed[current] = ExecutedNode(NodeOutcome.FAILURE)
                            return False
                        if node.get('on_error', 'stop') != 'continue':
                            state.recovered_stop = True
                            if executed is not None:
                                executed[current] = ExecutedNode(NodeOutcome.SUCCESS)
                            return True
                    elif node.get('on_error', 'stop') != 'continue':
                        if executed is not None:
                            executed[current] = ExecutedNode(NodeOutcome.FAILURE)
                        return False
            if current == end_id:
                if executed is not None:
                    executed[current] = ExecutedNode(NodeOutcome.SUCCESS)
                break
            following = program.successors.get((current, port)) if port is not None else None
            if executed is not None:
                executed[current] = ExecutedNode(NodeOutcome.CONTINUE, following)
            current = following
        return True
