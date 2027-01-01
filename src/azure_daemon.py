"""The Azure broker on a Mac, where it runs under an account of its own.

macOS has no way for a program to hide its memory from the user who runs it,
but it lets nobody except root open a process of another user. So launchd
starts this as `_agentbot_azure`, from a copy of the code that root owns, when
something connects to the socket launchd opened for one user. That user's
`agentbot azure unlock` hands the tokens over the socket; from then on the
broker is the same as on Linux. It exits when it is locked, before the token
expires, or after a short wait without one.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import ctypes
import os
import resource
import socket
import sys
import time
from collections.abc import Callable
from typing import Any

from .azure_broker import (
    LOCKED_MESSAGE,
    MAX_MESSAGE_BYTES,
    AzureBroker,
    BrokerError,
    Unlock,
    answer,
    prepare,
)
from .azure_read_ops import AzureReadError

# launchd waits before it starts a program again that ran for under ten seconds.
IDLE_SECONDS = 30.0
SOCKET_NAME = "Listener"


class AzureDaemon:
    def __init__(
        self,
        owner: int,
        *,
        make_broker: Callable[[Unlock], AzureBroker] = AzureBroker,
        idle_seconds: float = IDLE_SECONDS,
    ) -> None:
        self._owner = owner
        self._make_broker = make_broker
        self._idle_until = time.monotonic() + idle_seconds
        self._broker: AzureBroker | None = None
        self._unlocking = asyncio.Lock()
        self._changed = asyncio.Event()
        self._stopping = False
        self._answers: set[asyncio.Task[None]] = set()

    async def handle(self, message: object) -> dict[str, Any]:
        if isinstance(message, dict) and message.get("op") == "unlock":
            async with self._unlocking:
                return await self._unlock(message)
        broker = self._broker
        if broker is None:
            return {"ok": False, "code": -32000, "message": LOCKED_MESSAGE}
        reply = await broker.handle(message)
        if broker.stopped.is_set() and broker is self._broker:
            self._broker = None
            self._stop()
        return reply

    async def _unlock(self, message: dict[str, Any]) -> dict[str, Any]:
        try:
            unlock = prepare(message["tokens"], message.get("devops_organizations") or ())
        except AzureReadError as error:
            return {"ok": False, "code": -32602, "message": str(error)}
        except (KeyError, TypeError, ValueError, AttributeError):
            return {"ok": False, "code": -32602, "message": "Invalid unlock request"}
        broker = self._make_broker(unlock)
        try:
            await broker.load_organizations()
        except BrokerError as error:
            await broker.close()
            return {"ok": False, "code": error.code, "message": str(error)}
        previous, self._broker = self._broker, broker
        self._changed.set()
        if previous is not None:
            await previous.close()
        return await broker.handle({"op": "status"})

    def _stop(self) -> None:
        self._stopping = True
        self._changed.set()

    def _seconds_left(self) -> float:
        if self._stopping:
            return 0
        if self._broker is not None:
            return self._broker.seconds_left()
        return self._idle_until - time.monotonic()

    async def _answer(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._answers.add(task)
            task.add_done_callback(self._answers.discard)
        await answer(reader, writer, self.handle, owner=self._owner)

    async def serve(self, listeners: list[socket.socket]) -> None:
        # launchd owns the socket's file, so nothing here may remove it.
        keep: dict[str, Any] = {"cleanup_socket": False} if sys.version_info >= (3, 13) else {}
        servers = [
            await asyncio.start_unix_server(self._answer, sock=listener, limit=MAX_MESSAGE_BYTES, **keep)
            for listener in listeners
        ]
        try:
            while (left := self._seconds_left()) > 0 or self._unlocking.locked():
                self._changed.clear()
                # Woken at least once a minute: a Mac's timers stop while it sleeps.
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self._changed.wait(), min(max(left, 0.1), 60))
        finally:
            for server in servers:
                server.close()
            broker, self._broker = self._broker, None
            if self._answers:
                await asyncio.wait(self._answers, timeout=2)
            if broker is not None:
                await broker.close()


def launchd_sockets(name: str) -> list[socket.socket]:
    """The sockets launchd opened for this job."""
    libc = ctypes.CDLL(None)
    descriptors = ctypes.POINTER(ctypes.c_int)()
    count = ctypes.c_size_t()
    error = libc.launch_activate_socket(name.encode(), ctypes.byref(descriptors), ctypes.byref(count))
    if error:
        raise OSError(error, "launchd gave no socket")
    try:
        return [socket.socket(fileno=descriptors[index]) for index in range(count.value)]
    finally:
        libc.free(descriptors)


def check_account(owner: int) -> None:
    """Refuse to hold a token where the owner's other programs could read it."""
    if {os.getuid(), os.geteuid()} & {0, owner}:
        raise BrokerError(-32603, "The Azure service must run under an account of its own")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agentbot-azure-service")
    parser.add_argument("--owner", type=int, required=True)
    owner = parser.parse_args(argv).owner
    check_account(owner)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))

    async def run() -> None:
        await AzureDaemon(owner).serve(launchd_sockets(SOCKET_NAME))

    asyncio.run(run())
    return 0
