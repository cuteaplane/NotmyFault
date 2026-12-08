"""工作流图执行期间的状态"""

from __future__ import annotations

from dataclasses import dataclass, field
from collections.abc import Callable, Generator, Mapping, MutableMapping
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from notmyfault.core.run_manager import RunWait


_STATE_KEY = "_graph_state"


@dataclass(frozen=True, slots=True)
class OpenGroup:
    """尚未收尾的分组节点及其进入时的时间戳和组路径"""

    node: dict
    started: float
    path: list[str]


@dataclass(slots=True)
class GraphRunState:
    """图执行的可变状态，跨挂起恢复保留，运行结束后释放"""

    execution: Generator[RunWait, None, bool] | None = None
    cancel_callback: Callable[[], None] | None = None
    open_groups: list[OpenGroup] = field(default_factory=list)
    group_path: list[str] = field(default_factory=list)
    recovered_stop: bool = False
    in_recovery: bool = False
    entry_root: str | None = None
    entry_choices: dict[str, str | None] = field(default_factory=dict)
    entry_evaluated: dict[str, list[dict]] | None = None

def graph_state(context: MutableMapping[str, Any]) -> GraphRunState:
    """取出当前运行的图状态，没有则新建"""
    state = context.get(_STATE_KEY)
    if isinstance(state, GraphRunState):
        return state
    state = GraphRunState()
    context[_STATE_KEY] = state
    return state


def graph_state_of(context: Mapping[str, Any]) -> GraphRunState | None:
    state = context.get(_STATE_KEY)
    return state if isinstance(state, GraphRunState) else None


def current_group_path(context: Mapping[str, Any]) -> list[str]:
    state = graph_state_of(context)
    return list(state.group_path) if state is not None else []


def release_graph_state(context: MutableMapping[str, Any], *, cancelled: bool) -> None:
    """收尾图执行：取消时先记录未完成分组，再关闭执行并移除状态"""
    state = graph_state_of(context)
    if state is None:
        return
    try:
        if cancelled and state.cancel_callback is not None:
            state.cancel_callback()
    finally:
        context.pop(_STATE_KEY, None)
        state.cancel_callback = None
        if state.execution is not None:
            state.execution.close()
            state.execution = None
