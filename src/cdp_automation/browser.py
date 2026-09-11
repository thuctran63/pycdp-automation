"""Browser-level target and page lifecycle management."""

import asyncio
import logging
from typing import Any

from .cdp.connection import CDPConnection
from .cdp.errors import CDPConnectionError, TargetClosedError
from .cdp.session import CDPSession
from .page import Page

logger = logging.getLogger(__name__)


class Browser:
    def __init__(self, connection: CDPConnection) -> None:
        self.connection = connection
        self._pages: dict[str, Page] = {}
        self._target_info: dict[str, dict[str, Any]] = {}
        self._refresh_lock = asyncio.Lock()
        self._attach_locks: dict[str, asyncio.Lock] = {}
        self._disconnect_lock = asyncio.Lock()
        self._disconnected = False
        connection.on("Target.targetCreated", self._on_target_created)
        connection.on("Target.targetInfoChanged", self._on_target_changed)
        connection.on("Target.targetDestroyed", self._on_target_destroyed)
        connection.on("Target.detachedFromTarget", self._on_detached)
        connection.on("Connection.closed", self._on_connection_closed)

    @classmethod
    async def connect(cls, ws_url: str, *, debug_protocol: bool = False) -> "Browser":
        connection = await CDPConnection.connect(ws_url, debug_protocol=debug_protocol)
        browser = cls(connection)
        try:
            await connection.send("Target.setDiscoverTargets", {"discover": True})
            await browser.refresh_targets()
            return browser
        except Exception:
            await connection.close()
            raise

    async def __aenter__(self) -> "Browser":
        return self

    async def __aexit__(self, exc_type: Any, exc: BaseException | None, traceback: Any) -> None:
        await self.disconnect()

    @property
    def disconnected(self) -> bool:
        return self._disconnected or self.connection.closed

    async def refresh_targets(self) -> None:
        async with self._refresh_lock:
            result = await self.connection.send("Target.getTargets")
            seen: set[str] = set()
            for info in result.get("targetInfos", []):
                if info.get("type") == "page":
                    target_id = str(info["targetId"])
                    seen.add(target_id)
                    self._target_info[target_id] = info
            for target_id in tuple(self._target_info):
                if target_id not in seen:
                    self._remove_target(target_id)

    async def _attach_page(self, target_id: str) -> Page:
        if self.disconnected:
            raise CDPConnectionError("Browser is disconnected")
        lock = self._attach_locks.setdefault(target_id, asyncio.Lock())
        async with lock:
            existing = self._pages.get(target_id)
            if existing and not existing.closed:
                return existing
            session: CDPSession | None = None
            try:
                result = await self.connection.send("Target.attachToTarget", {"targetId": target_id, "flatten": True})
                session = CDPSession(self.connection, str(result["sessionId"]), target_id)
                page = Page(self, session, self._target_info[target_id])
                await page._initialize()
                self._pages[target_id] = page
                logger.debug("Session attached target=%s", target_id)
                return page
            except Exception as exc:
                if session:
                    session.close()
                if target_id not in self._target_info:
                    raise TargetClosedError("Target closed while attaching") from exc
                raise

    async def pages(self) -> list[Page]:
        await self.refresh_targets()
        pages: list[Page] = []
        for target_id in tuple(self._target_info):
            try:
                pages.append(await self._attach_page(target_id))
            except TargetClosedError:
                continue
        return pages

    async def get_active_page(self) -> Page:
        pages = await self.pages()
        if not pages:
            return await self.new_page()
        for page in pages:
            try:
                if await page.evaluate("document.visibilityState === 'visible' && document.hasFocus()"):
                    return page
            except Exception:
                continue
        return pages[-1]

    async def new_page(self, url: str = "about:blank") -> Page:
        result = await self.connection.send("Target.createTarget", {"url": url})
        target_id = str(result["targetId"])
        self._target_info.setdefault(target_id, {"targetId": target_id, "type": "page", "url": url, "title": ""})
        return await self._attach_page(target_id)

    async def close_page(self, page: Page) -> None:
        if page.target_id not in self._target_info:
            page._mark_closed()
            return
        await self.connection.send("Target.closeTarget", {"targetId": page.target_id})
        self._remove_target(page.target_id)

    async def cookies(self, urls: list[str] | None = None) -> list[dict[str, Any]]:
        params = {"urls": urls} if urls else {}
        result = await self.connection.send("Storage.getCookies", params)
        return list(result.get("cookies", []))

    async def set_cookies(self, cookies: list[dict[str, Any]]) -> None:
        await self.connection.send("Storage.setCookies", {"cookies": cookies})

    async def add_cookies(self, cookies: list[dict[str, Any]]) -> None:
        await self.set_cookies(cookies)

    async def clear_cookies(self, *, name: str | None = None, domain: str | None = None, path: str | None = None) -> None:
        if name is None and domain is None and path is None:
            await self.connection.send("Storage.clearCookies")
            return
        for cookie in await self.cookies():
            if name is not None and cookie.get("name") != name:
                continue
            if domain is not None and cookie.get("domain") != domain:
                continue
            if path is not None and cookie.get("path") != path:
                continue
            params = {key: cookie[key] for key in ("name", "domain", "path", "partitionKey") if key in cookie}
            await self.connection.send("Network.deleteCookies", params)

    def _on_target_created(self, params: dict[str, Any]) -> None:
        info = params.get("targetInfo", {})
        if info.get("type") == "page":
            self._target_info[str(info["targetId"])] = info
            logger.debug("Target discovered target=%s", info["targetId"])

    def _on_target_changed(self, params: dict[str, Any]) -> None:
        info = params.get("targetInfo", {})
        target_id = str(info.get("targetId", ""))
        if info.get("type") == "page" and target_id:
            self._target_info[target_id] = info
            if target_id in self._pages:
                self._pages[target_id]._target_info = info

    def _on_target_destroyed(self, params: dict[str, Any]) -> None:
        target_id = str(params.get("targetId", ""))
        self._remove_target(target_id)
        logger.debug("Target destroyed target=%s", target_id)

    def _on_detached(self, params: dict[str, Any]) -> None:
        session_id = params.get("sessionId")
        for target_id, page in tuple(self._pages.items()):
            if page.session_id == session_id:
                self._pages.pop(target_id, None)
                page._mark_closed()

    def _remove_target(self, target_id: str) -> None:
        self._target_info.pop(target_id, None)
        self._attach_locks.pop(target_id, None)
        page = self._pages.pop(target_id, None)
        if page:
            page._mark_closed()

    def _on_connection_closed(self, params: dict[str, Any]) -> None:
        self._disconnected = True
        for target_id in tuple(self._pages):
            self._remove_target(target_id)

    async def disconnect(self) -> None:
        async with self._disconnect_lock:
            if self._disconnected:
                return
            self._disconnected = True
            for target_id in tuple(self._pages):
                self._remove_target(target_id)
            self._target_info.clear()
            await self.connection.close()
