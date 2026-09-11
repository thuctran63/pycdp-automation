"""High-level API for a Chromium page target."""

import asyncio
import base64
import json
import re
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

from .cdp.errors import CDPError, CDPTimeoutError, ElementNotFoundError, NavigationError, TargetClosedError
from .cdp.session import CDPSession
from .dialog import Dialog, DialogType
from .input import Keyboard, Mouse
from .utils.timeout import DEFAULT_NAVIGATION_TIMEOUT, DEFAULT_TIMEOUT, deadline_after, remaining_ms

WaitState = Literal["attached", "detached", "visible", "hidden"]
WaitUntil = Literal["load", "domcontentloaded", "commit", "none"]

if TYPE_CHECKING:
    from .element import Element


class Page:
    def __init__(self, browser: Any, session: CDPSession, target_info: dict[str, Any]) -> None:
        self._browser = browser
        self.session = session
        self.target_id = session.target_id
        self.session_id = session.session_id
        self._target_info = target_info
        self._default_timeout = float(DEFAULT_TIMEOUT)
        self._default_navigation_timeout = float(DEFAULT_NAVIGATION_TIMEOUT)
        self._initialized = False
        self._closed = False
        self._init_lock = asyncio.Lock()
        self._navigation_lock = asyncio.Lock()
        self._main_frame_id: str | None = None
        self.keyboard = Keyboard(session)
        self.mouse = Mouse(session)

    async def _initialize(self) -> None:
        async with self._init_lock:
            if self._initialized:
                return
            await asyncio.gather(
                self.session.send("Page.enable"),
                self.session.send("Runtime.enable"),
                self.session.send("DOM.enable"),
                self.session.send("Page.setLifecycleEventsEnabled", {"enabled": True}),
            )
            frame_tree = await self.session.send("Page.getFrameTree")
            frame = frame_tree.get("frameTree", {}).get("frame", {})
            self._main_frame_id = str(frame["id"]) if frame.get("id") else None
            self._initialized = True

    @property
    def closed(self) -> bool:
        return self._closed or self.session.closed

    @property
    def context(self) -> Any:
        return self._browser

    async def close(self) -> None:
        await self._browser.close_page(self)

    def locator(self, selector: str) -> Any:
        from .locator import Locator

        return Locator(self, []).locator(selector)

    def get_by_text(self, text: str | re.Pattern[str], *, exact: bool = False) -> Any:
        from .locator import Locator

        return Locator(self, []).get_by_text(text, exact=exact)

    def get_by_role(self, role: str, *, name: str | re.Pattern[str] | None = None, exact: bool = False) -> Any:
        from .locator import Locator

        return Locator(self, []).get_by_role(role, name=name, exact=exact)

    def _mark_closed(self) -> None:
        self._closed = True
        self.session.close()

    def set_default_timeout(self, timeout: float) -> None:
        self._default_timeout = timeout

    def set_default_navigation_timeout(self, timeout: float) -> None:
        self._default_navigation_timeout = timeout

    def on(self, event: str, callback: Callable[[dict[str, Any]], Any]) -> Callable[[], None]:
        return self.session.on(event, callback)

    async def _wait_for_navigation_event(
        self,
        queue: asyncio.Queue[tuple[str, dict[str, Any]]],
        *,
        frame_id: str | None,
        loader_id: str | None,
        wait_until: WaitUntil,
        deadline: float,
    ) -> None:
        expected_name = "load" if wait_until == "load" else "DOMContentLoaded"
        while True:
            timeout_seconds = remaining_ms(deadline) / 1000
            if timeout_seconds <= 0:
                raise TimeoutError
            event, params = await asyncio.wait_for(queue.get(), timeout_seconds)
            if event == "closed":
                raise TargetClosedError("Page closed during navigation")
            if event == "within-document" and loader_id is None and params.get("frameId") == frame_id:
                return
            if event != "lifecycle" or params.get("name") != expected_name:
                continue
            if frame_id is not None and params.get("frameId") != frame_id:
                continue
            if loader_id is not None and params.get("loaderId") != loader_id:
                continue
            return

    def _navigation_queue(self) -> tuple[asyncio.Queue[tuple[str, dict[str, Any]]], list[Callable[[], None]]]:
        queue: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue()
        removers = [
            self.session.on("Page.lifecycleEvent", lambda params: queue.put_nowait(("lifecycle", params))),
            self.session.on(
                "Page.navigatedWithinDocument", lambda params: queue.put_nowait(("within-document", params))
            ),
            self.session.on("Session.closed", lambda params: queue.put_nowait(("closed", params))),
        ]
        return queue, removers

    async def goto(self, url: str, *, timeout: float | None = None, wait_until: WaitUntil = "load") -> None:
        await self._initialize()
        if wait_until not in {"load", "domcontentloaded", "commit", "none"}:
            raise ValueError("wait_until must be 'load', 'domcontentloaded', 'commit', or 'none'")
        timeout_ms = self._default_navigation_timeout if timeout is None else timeout
        deadline = deadline_after(timeout_ms)
        async with self._navigation_lock:
            queue, removers = self._navigation_queue()
            try:
                result = await self.session.send("Page.navigate", {"url": url}, timeout=remaining_ms(deadline))
                if result.get("errorText"):
                    raise NavigationError(str(result["errorText"]), method="Page.navigate")
                frame_id = str(result.get("frameId") or self._main_frame_id or "") or None
                self._main_frame_id = frame_id
                if wait_until not in {"none", "commit"}:
                    loader_id = str(result["loaderId"]) if result.get("loaderId") else None
                    await self._wait_for_navigation_event(
                        queue, frame_id=frame_id, loader_id=loader_id, wait_until=wait_until, deadline=deadline
                    )
            except TimeoutError as exc:
                raise CDPTimeoutError(
                    f"Navigation to {url!r} timed out after {timeout_ms:g} ms", method="Page.navigate"
                ) from exc
            finally:
                for remove in removers:
                    remove()

    async def reload(self, *, timeout: float | None = None, wait_until: WaitUntil = "load") -> None:
        await self._initialize()
        if wait_until not in {"load", "domcontentloaded", "commit", "none"}:
            raise ValueError("wait_until must be 'load', 'domcontentloaded', 'commit', or 'none'")
        timeout_ms = self._default_navigation_timeout if timeout is None else timeout
        deadline = deadline_after(timeout_ms)
        async with self._navigation_lock:
            queue, removers = self._navigation_queue()
            try:
                await self.session.send("Page.reload", {}, timeout=remaining_ms(deadline))
                if wait_until not in {"none", "commit"}:
                    await self._wait_for_navigation_event(
                        queue, frame_id=self._main_frame_id, loader_id=None, wait_until=wait_until, deadline=deadline
                    )
            except TimeoutError as exc:
                raise CDPTimeoutError(f"Reload timed out after {timeout_ms:g} ms", method="Page.reload") from exc
            finally:
                for remove in removers:
                    remove()

    async def evaluate(self, expression: str) -> Any:
        await self._initialize()
        result = await self.session.send(
            "Runtime.evaluate", {"expression": expression, "returnByValue": True, "awaitPromise": True}
        )
        if result.get("exceptionDetails"):
            details = result["exceptionDetails"]
            message = (
                details.get("exception", {}).get("description") or details.get("text") or "JavaScript evaluation failed"
            )
            raise CDPError(str(message), method="Runtime.evaluate")
        remote = result.get("result", {})
        if remote.get("subtype") == "error":
            raise CDPError(str(remote.get("description", "JavaScript evaluation failed")), method="Runtime.evaluate")
        if "value" in remote:
            return remote["value"]
        if "unserializableValue" in remote:
            return remote["unserializableValue"]
        return None

    async def query(self, selector: str) -> "Element | None":
        from .element import Element

        await self._initialize()
        expression = f"document.querySelector({json.dumps(selector)})"
        result = await self.session.send("Runtime.evaluate", {"expression": expression, "returnByValue": False})
        remote = result.get("result", {})
        object_id = remote.get("objectId")
        return Element(self, str(object_id), selector) if object_id else None

    async def query_all(self, selector: str) -> list["Element"]:
        from .element import Element

        await self._initialize()
        expression = f"Array.from(document.querySelectorAll({json.dumps(selector)}))"
        result = await self.session.send("Runtime.evaluate", {"expression": expression, "returnByValue": False})
        array_id = result.get("result", {}).get("objectId")
        if not array_id:
            return []
        try:
            props = await self.session.send("Runtime.getProperties", {"objectId": array_id, "ownProperties": True})
            elements = []
            for prop in props.get("result", []):
                if str(prop.get("name", "")).isdigit() and prop.get("value", {}).get("objectId"):
                    elements.append(Element(self, prop["value"]["objectId"], selector))
            return elements
        finally:
            await self.session.send("Runtime.releaseObject", {"objectId": array_id})

    async def _locator_element(self, plan: Sequence[dict[str, Any]], *, strict: bool) -> "Element | None":
        from .element import Element
        from .locator import _QUERY_FUNCTION

        await self._initialize()
        expression = f"({_QUERY_FUNCTION})({json.dumps(plan)})"
        result = await self.session.send("Runtime.evaluate", {"expression": expression, "returnByValue": False})
        array_id = result.get("result", {}).get("objectId")
        if not array_id:
            return None
        try:
            props = await self.session.send("Runtime.getProperties", {"objectId": array_id, "ownProperties": True})
            values = [p["value"]["objectId"] for p in props.get("result", []) if str(p.get("name", "")).isdigit() and p.get("value", {}).get("objectId")]
            if strict and len(values) != 1:
                return None
            return Element(self, str(values[0]), "locator") if values else None
        finally:
            await self.session.send("Runtime.releaseObject", {"objectId": array_id})

    async def wait_for_selector(
        self, selector: str, *, timeout: float | None = None, state: WaitState = "attached"
    ) -> "Element | None":
        if state not in {"attached", "detached", "visible", "hidden"}:
            raise ValueError("state must be attached, detached, visible, or hidden")
        timeout_ms = self._default_timeout if timeout is None else timeout
        deadline = deadline_after(timeout_ms)
        while True:
            if self.closed:
                raise TargetClosedError("Page closed while waiting for selector")
            element = await self.query(selector)
            visible = await element.is_visible() if element else False
            matched = (
                (state == "attached" and element is not None)
                or (state == "detached" and element is None)
                or (state == "visible" and visible)
                or (state == "hidden" and not visible)
            )
            if matched:
                if state in {"detached", "hidden"}:
                    if element:
                        await element.dispose()
                    return None
                return element
            if element:
                await element.dispose()
            if remaining_ms(deadline) <= 0:
                raise CDPTimeoutError(
                    f"Timeout waiting for selector {selector!r} in state {state!r} after {timeout_ms:g} ms"
                )
            await asyncio.sleep(min(0.075, remaining_ms(deadline) / 1000))

    async def _required_element(self, selector: str, timeout: float | None) -> "Element":
        try:
            element = await self.wait_for_selector(selector, timeout=timeout, state="visible")
        except CDPTimeoutError as exc:
            timeout_ms = self._default_timeout if timeout is None else timeout
            raise ElementNotFoundError(f"Element {selector!r} not found and visible after {timeout_ms:g} ms") from exc
        assert element is not None
        return element

    async def click(self, selector: str, *, timeout: float | None = None, js_fallback: bool = False) -> None:
        element = await self._required_element(selector, timeout)
        try:
            await element.click(js_fallback=js_fallback)
        finally:
            await element.dispose()

    async def fill(self, selector: str, value: str, *, timeout: float | None = None) -> None:
        element = await self._required_element(selector, timeout)
        try:
            await element.fill(value)
        finally:
            await element.dispose()

    async def type(self, selector: str, text: str, *, delay: float = 0, timeout: float | None = None) -> None:
        element = await self._required_element(selector, timeout)
        try:
            await element.type(text, delay=delay)
        finally:
            await element.dispose()

    async def press(self, selector: str, key: str, *, timeout: float | None = None) -> None:
        element = await self._required_element(selector, timeout)
        try:
            await element.press(key)
        finally:
            await element.dispose()

    async def hover(self, selector: str, *, timeout: float | None = None) -> None:
        element = await self._required_element(selector, timeout)
        try:
            await element.hover()
        finally:
            await element.dispose()

    async def focus(self, selector: str, *, timeout: float | None = None) -> None:
        element = await self._required_element(selector, timeout)
        try:
            await element.focus()
        finally:
            await element.dispose()

    async def check(self, selector: str, *, timeout: float | None = None) -> None:
        element = await self._required_element(selector, timeout)
        try:
            await element.check()
        finally:
            await element.dispose()

    async def uncheck(self, selector: str, *, timeout: float | None = None) -> None:
        element = await self._required_element(selector, timeout)
        try:
            await element.uncheck()
        finally:
            await element.dispose()

    async def select_option(
        self, selector: str, values: str | Sequence[str], *, timeout: float | None = None
    ) -> list[str]:
        element = await self._required_element(selector, timeout)
        try:
            return await element.select_option(values)
        finally:
            await element.dispose()

    async def set_input_files(
        self, selector: str, files: str | Path | Sequence[str | Path], *, timeout: float | None = None
    ) -> None:
        element = await self._required_element(selector, timeout)
        try:
            await element.set_input_files(files)
        finally:
            await element.dispose()

    async def input_value(self, selector: str, *, timeout: float | None = None) -> str:
        element = await self._required_element(selector, timeout)
        try:
            return await element.input_value()
        finally:
            await element.dispose()

    async def is_enabled(self, selector: str) -> bool:
        element = await self.query(selector)
        if not element:
            return False
        try:
            return await element.is_enabled()
        finally:
            await element.dispose()

    async def is_checked(self, selector: str) -> bool:
        element = await self.query(selector)
        if not element:
            return False
        try:
            return await element.is_checked()
        finally:
            await element.dispose()

    async def wait_for_timeout(self, timeout: float) -> None:
        if timeout < 0:
            raise ValueError("timeout must be non-negative")
        await asyncio.sleep(timeout / 1000)

    async def wait_for_function(
        self, expression: str, *, timeout: float | None = None, polling: float = 75
    ) -> Any:
        if polling <= 0:
            raise ValueError("polling must be positive")
        timeout_ms = self._default_timeout if timeout is None else timeout
        deadline = deadline_after(timeout_ms)
        while True:
            value = await self.evaluate(expression)
            if value:
                return value
            if remaining_ms(deadline) <= 0:
                raise CDPTimeoutError(f"Timeout waiting for function {expression!r} after {timeout_ms:g} ms")
            await asyncio.sleep(min(polling, remaining_ms(deadline)) / 1000)

    async def wait_for_dialog(self, *, timeout: float | None = None) -> Dialog:
        timeout_ms = self._default_timeout if timeout is None else timeout
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        remove = self.session.on("Page.javascriptDialogOpening", queue.put_nowait)
        try:
            params = await asyncio.wait_for(queue.get(), timeout_ms / 1000)
        except TimeoutError as exc:
            raise CDPTimeoutError(f"Timeout waiting for dialog after {timeout_ms:g} ms") from exc
        finally:
            remove()
        dialog_type = str(params.get("type", "alert"))
        if dialog_type not in {"alert", "confirm", "prompt", "beforeunload"}:
            dialog_type = "alert"
        return Dialog(
            self,
            cast(DialogType, dialog_type),
            str(params.get("message", "")),
            str(params.get("defaultPrompt", "")),
        )

    async def text_content(self, selector: str, *, timeout: float | None = None) -> str | None:
        element = await self._required_element(selector, timeout)
        try:
            return await element.text_content()
        finally:
            await element.dispose()

    async def inner_text(self, selector: str, *, timeout: float | None = None) -> str:
        element = await self._required_element(selector, timeout)
        try:
            return await element.inner_text()
        finally:
            await element.dispose()

    async def get_attribute(self, selector: str, name: str, *, timeout: float | None = None) -> str | None:
        element = await self._required_element(selector, timeout)
        try:
            return await element.get_attribute(name)
        finally:
            await element.dispose()

    async def is_visible(self, selector: str) -> bool:
        element = await self.query(selector)
        if not element:
            return False
        try:
            return await element.is_visible()
        finally:
            await element.dispose()

    async def wait_for_url(
        self, url: str | re.Pattern[str] | Callable[[str], bool], *, timeout: float | None = None
    ) -> str:
        timeout_ms = self._default_navigation_timeout if timeout is None else timeout
        deadline = deadline_after(timeout_ms)
        while True:
            current = await self.url()
            matches = (
                url(current)
                if callable(url)
                else bool(url.search(current))
                if isinstance(url, re.Pattern)
                else current == url
            )
            if matches:
                return current
            if remaining_ms(deadline) <= 0:
                raise CDPTimeoutError(f"Timeout waiting for URL {url!r} after {timeout_ms:g} ms")
            await asyncio.sleep(min(0.075, remaining_ms(deadline) / 1000))

    async def title(self) -> str:
        return str(await self.evaluate("document.title"))

    async def url(self) -> str:
        return str(await self.evaluate("location.href"))

    async def screenshot(
        self,
        path: str | Path | None = None,
        *,
        format: Literal["png", "jpeg", "webp"] = "png",
        quality: int | None = None,
        full_page: bool = False,
        timeout: float | None = None,
    ) -> bytes:
        await self._initialize()
        params: dict[str, Any] = {"format": format}
        if quality is not None:
            params["quality"] = quality
        if full_page:
            metrics = await self.session.send("Page.getLayoutMetrics", timeout=timeout or self._default_timeout)
            size = metrics.get("cssContentSize") or metrics.get("contentSize", {})
            params["clip"] = {"x": 0, "y": 0, "width": size["width"], "height": size["height"], "scale": 1}
            params["captureBeyondViewport"] = True
        result = await self.session.send("Page.captureScreenshot", params, timeout=timeout or self._default_navigation_timeout)
        data = base64.b64decode(result["data"])
        if path is not None:
            output = Path(path)
            output.parent.mkdir(parents=True, exist_ok=True)
            temporary = output.with_name(f".{output.name}.tmp")
            temporary.write_bytes(data)
            temporary.replace(output)
        return data
