"""Small asyncio-aware event emitter."""

import asyncio
import inspect
import logging
from collections import defaultdict
from collections.abc import Awaitable, Callable
from typing import Any

logger = logging.getLogger(__name__)
EventCallback = Callable[[dict[str, Any]], Any]


class EventEmitter:
    def __init__(self) -> None:
        self._handlers: dict[str, list[EventCallback]] = defaultdict(list)

    def on(self, event: str, callback: EventCallback) -> Callable[[], None]:
        self._handlers[event].append(callback)

        def remove() -> None:
            self.off(event, callback)

        return remove

    def off(self, event: str, callback: EventCallback) -> None:
        handlers = self._handlers.get(event)
        if handlers and callback in handlers:
            handlers.remove(callback)

    def clear_handlers(self) -> None:
        self._handlers.clear()

    def emit(self, event: str, params: dict[str, Any]) -> None:
        for callback in tuple(self._handlers.get(event, ())):
            try:
                result = callback(params)
                if inspect.isawaitable(result):
                    task = asyncio.create_task(self._await_callback(result))
                    task.add_done_callback(self._log_task_error)
            except Exception:
                logger.exception("Exception in event callback for %s", event)

    @staticmethod
    async def _await_callback(awaitable: Awaitable[Any]) -> Any:
        return await awaitable

    @staticmethod
    def _log_task_error(task: asyncio.Task[Any]) -> None:
        if not task.cancelled() and task.exception() is not None:
            logger.error("Exception in async event callback", exc_info=task.exception())
