"""引擎启动触发器：启动后等待 delay_seconds 发送一次事件
同一次系统启动只发送一次事件
"""

from datetime import datetime

from notmyfault.triggers.base import PollingTrigger


class SystemStartupTrigger(PollingTrigger):
    """引擎启动触发器，使用 event-v2 轮询"""

    interval: float = 1.0
    native: bool = False

    def validate(self) -> None:
        try:
            delay = float(self.config.get("delay_seconds", 5))
        except (TypeError, ValueError):
            raise ValueError("delay_seconds 必须是数字") from None
        if not 0 <= delay <= 300:
            raise ValueError(f"delay_seconds 必须在 0-300 之间，实际: {delay}")
        self.delay_seconds = delay
        self._started_at = datetime.fromtimestamp(self.clock.time())
        self._deadline = self.clock.monotonic() + delay
        self._fired = bool(self.state is not None and self.state.get("fired_boot") == self.boot_id)
        self.completed = self._fired

    def poll(self) -> None:
        if self._fired:
            return
        if self.clock.monotonic() < self._deadline:
            return
        started_at = self._started_at.strftime("%Y-%m-%d %H:%M:%S")
        self.log(f"引擎已启动，触发开机任务（延迟 {self.delay_seconds}s）")
        if self.state is not None:
            self.state.set("fired_boot", self.boot_id, durable=True)
        self.emit({
            "started_at": started_at,
            "delay_seconds": self.delay_seconds,
        })
        self._fired = True
        self.completed = True


create_sampler = SystemStartupTrigger.from_context


def run(meta, config, emit_event, shutdown_event):
    SystemStartupTrigger(meta, config, emit_event, shutdown_event).run()
