"""Target-scoped CDP session abstraction."""

from typing import Any

from .connection import CDPConnection
from .errors import TargetClosedError
from .events import EventEmitter


class CDPSession(EventEmitter):
    def __init__(self, connection: CDPConnection, session_id: str, target_id: str) -> None:
        super().__init__()
        self.connection = connection
        self.session_id = session_id
        self.target_id = target_id
        self._closed = False
        connection.register_session(session_id, self)

    @property
    def closed(self) -> bool:
        return self._closed or self.connection.closed

    async def send(
        self, method: str, params: dict[str, Any] | None = None, *, timeout: float | None = None
    ) -> dict[str, Any]:
        if self.closed:
            raise TargetClosedError("Target session is closed", method=method)
        return await self.connection.send(method, params, session_id=self.session_id, timeout=timeout)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.connection.reject_session_requests(self.session_id)
        self.connection.unregister_session(self.session_id)
        self.emit("Session.closed", {})
        self.clear_handlers()
