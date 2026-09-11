"""Persistent, multiplexed Chrome DevTools Protocol connection."""

import asyncio
import json
import logging
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import urlparse

import websockets

from .errors import CDPConnectionError, CDPError, CDPTimeoutError, TargetClosedError
from .events import EventEmitter

logger = logging.getLogger(__name__)


class WebSocketLike(Protocol):
    async def send(self, message: str) -> None: ...
    async def recv(self) -> str | bytes: ...
    async def close(self) -> None: ...


@dataclass(slots=True)
class _PendingRequest:
    future: asyncio.Future[dict[str, Any]]
    method: str
    session_id: str | None


class CDPConnection(EventEmitter):
    """One persistent browser-level WebSocket with a single receive loop."""

    def __init__(
        self, websocket: WebSocketLike, *, default_timeout: float = 10_000, debug_protocol: bool = False
    ) -> None:
        super().__init__()
        self._ws = websocket
        self._default_timeout = default_timeout
        self._debug_protocol = debug_protocol
        self._pending: dict[int, _PendingRequest] = {}
        self._next_id = 1
        self._send_lock = asyncio.Lock()
        self._closed = False
        self._receive_task: asyncio.Task[None] | None = None
        self._session_emitters: dict[str, EventEmitter] = {}

    @classmethod
    async def connect(
        cls, ws_url: str, *, default_timeout: float = 10_000, debug_protocol: bool = False
    ) -> "CDPConnection":
        if urlparse(ws_url).scheme not in {"ws", "wss"}:
            raise ValueError("CDP WebSocket URL must use ws:// or wss://")
        logger.debug("Connecting CDP")
        try:
            websocket = await websockets.connect(ws_url, max_size=None)
        except Exception as exc:
            raise CDPConnectionError(f"Unable to connect to CDP WebSocket: {exc}") from exc
        connection = cls(websocket, default_timeout=default_timeout, debug_protocol=debug_protocol)
        connection.start()
        logger.debug("Connected to CDP")
        return connection

    def start(self) -> None:
        if self._receive_task is None:
            self._receive_task = asyncio.create_task(self._receive_loop(), name="cdp-receive-loop")

    @property
    def closed(self) -> bool:
        return self._closed

    def register_session(self, session_id: str, emitter: EventEmitter) -> None:
        self._session_emitters[session_id] = emitter

    def unregister_session(self, session_id: str) -> None:
        self._session_emitters.pop(session_id, None)

    def reject_session_requests(self, session_id: str) -> None:
        """Fail commands still awaiting a response for a detached target."""
        for request_id, pending in tuple(self._pending.items()):
            if pending.session_id == session_id:
                self._pending.pop(request_id, None)
                if not pending.future.done():
                    pending.future.set_exception(
                        TargetClosedError("Target closed while command was pending", method=pending.method)
                    )

    async def send(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        if self._closed:
            raise CDPConnectionError("CDP connection is closed", method=method)
        timeout_ms = self._default_timeout if timeout is None else timeout
        deadline = asyncio.get_running_loop().time() + timeout_ms / 1000
        loop = asyncio.get_running_loop()
        future: asyncio.Future[dict[str, Any]] = loop.create_future()
        request_id: int | None = None
        try:
            async with asyncio.timeout_at(deadline):
                async with self._send_lock:
                    if self._closed:
                        raise CDPConnectionError("CDP connection is closed", method=method)
                    request_id = self._next_id
                    self._next_id += 1
                    self._pending[request_id] = _PendingRequest(future, method, session_id)
                    message: dict[str, Any] = {"id": request_id, "method": method, "params": params or {}}
                    if session_id:
                        message["sessionId"] = session_id
                    if self._debug_protocol:
                        logger.debug("CDP send id=%d method=%s session=%s", request_id, method, session_id)
                    await self._ws.send(json.dumps(message))
                if self._debug_protocol:
                    logger.debug("CDP command awaiting response id=%d", request_id)
                return await future
        except TimeoutError as exc:
            logger.debug("CDP command timeout method=%s", method)
            raise CDPTimeoutError(f"CDP command timed out after {timeout_ms:g} ms", method=method) from exc
        except asyncio.CancelledError:
            raise
        except CDPError:
            raise
        except Exception as exc:
            raise CDPConnectionError(f"Failed to send CDP command: {exc}", method=method) from exc
        finally:
            if request_id is not None:
                pending = self._pending.get(request_id)
                if pending is not None and pending.future is future:
                    self._pending.pop(request_id, None)
            if not future.done():
                future.cancel()

    async def _receive_loop(self) -> None:
        error: CDPConnectionError | None = None
        try:
            while not self._closed:
                raw = await self._ws.recv()
                message = json.loads(raw)
                if self._debug_protocol:
                    logger.debug(
                        "CDP receive id=%s method=%s session=%s",
                        message.get("id"),
                        message.get("method"),
                        message.get("sessionId"),
                    )
                self._dispatch_message(message)
        except asyncio.CancelledError:
            return
        except Exception as exc:
            if not self._closed:
                error = CDPConnectionError(f"CDP connection closed: {exc}")
                logger.debug("CDP receive loop stopped", exc_info=True)
        finally:
            if not self._closed:
                self._closed = True
                self._reject_pending(error or CDPConnectionError("CDP connection closed"))
                self.emit("Connection.closed", {})

    def _dispatch_message(self, message: dict[str, Any]) -> None:
        request_id = message.get("id")
        if isinstance(request_id, int):
            pending = self._pending.pop(request_id, None)
            if pending is None or pending.future.done():
                return
            error = message.get("error")
            if isinstance(error, dict):
                pending.future.set_exception(
                    CDPError(
                        str(error.get("message", "Unknown CDP error")), code=error.get("code"), method=pending.method
                    )
                )
            else:
                pending.future.set_result(message.get("result", {}))
            return
        method = message.get("method")
        if not isinstance(method, str):
            return
        raw_params = message.get("params")
        params: dict[str, Any] = raw_params if isinstance(raw_params, dict) else {}
        session_id = message.get("sessionId")
        if isinstance(session_id, str):
            emitter = self._session_emitters.get(session_id)
            if emitter:
                emitter.emit(method, params)
        self.emit(method, params)

    def _reject_pending(self, error: CDPConnectionError) -> None:
        for pending in tuple(self._pending.values()):
            if not pending.future.done():
                pending.future.set_exception(error)
        self._pending.clear()

    async def close(self) -> None:
        if self._closed:
            return
        async with self._send_lock:
            if self._closed:
                return
            self._closed = True
            self._reject_pending(CDPConnectionError("CDP connection closed"))
            task = self._receive_task
            self._receive_task = None
            if task and task is not asyncio.current_task():
                task.cancel()
            try:
                await self._ws.close()
            finally:
                if task and task is not asyncio.current_task():
                    await asyncio.gather(task, return_exceptions=True)
                self._session_emitters.clear()
                self.clear_handlers()
                logger.debug("CDP connection closed")
