from __future__ import annotations

import asyncio
from collections import deque
from concurrent.futures import Future
from contextlib import suppress
from threading import Thread
from uuid import uuid4

from dbus_next import Message, MessageType, Variant
from dbus_next.aio import MessageBus

from notmyfault.platform.errors import BackendFailedError

_NAME = "org.freedesktop.portal.Desktop"
_PATH = "/org/freedesktop/portal/desktop"
_INTERFACE = "org.freedesktop.portal.GlobalShortcuts"


class Listener:
    def __init__(self, trigger):
        self._events = deque()
        self._ready = Future()
        self._thread = Thread(target=self._run, args=(trigger,), daemon=True)
        self._thread.start()
        self._ready.result()

    def _run(self, trigger):
        try:
            asyncio.run(self._listen(trigger))
        except Exception as error:
            if not self._ready.done():
                self._ready.set_exception(BackendFailedError(f"全局热键注册失败：{error}"))
            else:
                self._events.append(error)

    async def _listen(self, trigger):
        bus = await asyncio.wait_for(MessageBus().connect(), 3)
        loop = asyncio.get_running_loop()
        self._stop = loop.create_future()
        self._loop = loop
        session = None
        owner = None
        pending = {}
        closed = loop.create_future()
        shortcut = trigger.lower().replace("+", "_")

        async def call(destination, path, interface, member, signature="", body=None):
            reply = await bus.call(Message(destination=destination, path=path, interface=interface,
                                           member=member, signature=signature, body=body or []))
            if reply.message_type == MessageType.ERROR:
                raise RuntimeError(" ".join(map(str, reply.body)))
            return reply.body

        def receive(msg):
            if msg.message_type != MessageType.SIGNAL or msg.sender != owner:
                return
            if msg.interface == "org.freedesktop.portal.Request" and msg.member == "Response":
                response = pending.get(msg.path)
                if response is not None and not response.done():
                    response.set_result(msg.body)
            elif (session is not None and msg.interface == _INTERFACE and msg.member == "Activated"
                  and msg.body[:2] == [session, shortcut]):
                self._events.append(None)
            elif (session is not None and msg.interface == "org.freedesktop.portal.Session"
                  and msg.member == "Closed" and msg.path == session and not closed.done()):
                closed.set_result(None)

        async def request(member, signature, args, options):
            token = "nmf_" + uuid4().hex
            sender = bus.unique_name[1:].replace(".", "_")
            handle = f"{_PATH}/request/{sender}/{token}"
            response = pending[handle] = loop.create_future()
            try:
                result = await call(_NAME, _PATH, _INTERFACE, member, signature,
                                    [*args, {**options, "handle_token": Variant("s", token)}])
                if result != [handle]:
                    raise RuntimeError("门户返回了不同的请求路径")
                status, values = await response
                if status != 0:
                    raise RuntimeError(f"门户拒绝或取消了请求（{status}）")
                return values
            finally:
                pending.pop(handle, None)

        bus.add_message_handler(receive)
        disconnected = asyncio.create_task(bus.wait_for_disconnect())
        try:
            async with asyncio.timeout(25):
                await call(_NAME, _PATH, "org.freedesktop.host.portal.Registry",
                           "Register", "sa{sv}", ["notmyfault", {}])
                owner, = await call("org.freedesktop.DBus", "/org/freedesktop/DBus",
                                    "org.freedesktop.DBus", "GetNameOwner", "s", [_NAME])
                for interface in ("org.freedesktop.portal.Request", "org.freedesktop.portal.Session", _INTERFACE):
                    await call("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
                               "AddMatch", "s", [f"type='signal',sender='{_NAME}',interface='{interface}'"])
                values = await request("CreateSession", "a{sv}", [],
                                       {"session_handle_token": Variant("s", "nmf_" + uuid4().hex)})
                session = values["session_handle"].value
                values = await request("BindShortcuts", "oa(sa{sv})sa{sv}", [
                    session, [[shortcut, {"description": Variant("s", f"NotmyFault {trigger}"),
                                          "preferred_trigger": Variant("s", trigger)}]], "",
                ], {})
                if shortcut not in {item[0] for item in values["shortcuts"].value}:
                    raise RuntimeError("门户未绑定请求的快捷键")
            self._ready.set_result(None)
            done, _ = await asyncio.wait((self._stop, closed, disconnected), return_when=asyncio.FIRST_COMPLETED)
            if self._stop not in done:
                raise RuntimeError("全局热键会话已关闭")
        finally:
            if session:
                with suppress(Exception):
                    await asyncio.wait_for(call(_NAME, session, "org.freedesktop.portal.Session", "Close"), 2)
            disconnected.cancel()
            bus.disconnect()

    def poll(self):
        count = 0
        while self._events:
            event = self._events.popleft()
            if event is not None:
                raise BackendFailedError(str(event))
            count += 1
        return count

    def close(self):
        if self._thread.is_alive():
            def stop():
                if not self._stop.done():
                    self._stop.set_result(None)
            with suppress(RuntimeError):
                self._loop.call_soon_threadsafe(stop)
            self._thread.join(timeout=3)
