"""Minimal remote element handle."""

import asyncio
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .cdp.errors import CDPError, StaleElementError

if TYPE_CHECKING:
    from .page import Page


class Element:
    def __init__(self, page: "Page", object_id: str, selector: str) -> None:
        self.page = page
        self.object_id = object_id
        self.selector = selector
        self._disposed = False

    async def _call(
        self, function: str, arguments: list[dict[str, Any]] | None = None, *, return_by_value: bool = True
    ) -> Any:
        if self._disposed:
            raise StaleElementError("Element handle has been disposed")
        try:
            result = await self.page.session.send(
                "Runtime.callFunctionOn",
                {
                    "objectId": self.object_id,
                    "functionDeclaration": function,
                    "arguments": arguments or [],
                    "returnByValue": return_by_value,
                    "awaitPromise": True,
                },
            )
        except CDPError as exc:
            message = exc.message.lower()
            if "object id" in message or "execution context" in message or "cannot find context" in message:
                raise StaleElementError(
                    f"Element {self.selector!r} is stale", code=exc.code, method=exc.method
                ) from exc
            raise
        if result.get("exceptionDetails"):
            details = result["exceptionDetails"]
            raise CDPError(
                str(
                    details.get("exception", {}).get("description") or details.get("text") or "Element operation failed"
                )
            )
        remote = result.get("result", {})
        return remote.get("value") if return_by_value else remote

    async def is_visible(self) -> bool:
        return bool(
            await self._call(
                "function(){const s=getComputedStyle(this),r=this.getBoundingClientRect();return !!(r.width&&r.height&&s.visibility!=='hidden'&&s.display!=='none'&&s.opacity!=='0')}"
            )
        )

    async def bounding_box(self) -> dict[str, float] | None:
        await self.scroll_into_view()
        model = await self.page.session.send("DOM.getBoxModel", {"objectId": self.object_id})
        quad = model.get("model", {}).get("content") or model.get("model", {}).get("border")
        if not quad:
            return None
        xs, ys = quad[0::2], quad[1::2]
        return {"x": min(xs), "y": min(ys), "width": max(xs) - min(xs), "height": max(ys) - min(ys)}

    async def click(self, *, js_fallback: bool = False) -> None:
        await self.focus()
        box = await self.bounding_box()
        if not box:
            if js_fallback:
                await self._call("function(){this.click()}")
                return
            raise CDPError(f"Element {self.selector!r} has no clickable bounding box")
        await self.page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)

    async def hover(self) -> None:
        box = await self.bounding_box()
        if not box:
            raise CDPError(f"Element {self.selector!r} has no hoverable bounding box")
        await self.page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)

    async def focus(self) -> None:
        await self._call("function(){this.focus()}")

    async def blur(self) -> None:
        await self._call("function(){this.blur()}")

    async def scroll_into_view(self) -> None:
        await self._call("function(){this.scrollIntoView({block:'center',inline:'center'})}")

    async def scroll_into_view_if_needed(self) -> None:
        await self._call("function(){const r=this.getBoundingClientRect();if(r.top<0||r.left<0||r.bottom>innerHeight||r.right>innerWidth)this.scrollIntoView({block:'center',inline:'center'})}")

    async def fill(self, value: str) -> None:
        await self._call(
            "function(v){this.focus();if(this.isContentEditable){this.textContent=v}else{if(!('value' in this))throw new Error('Element is not fillable');const setter=Object.getOwnPropertyDescriptor(Object.getPrototypeOf(this),'value')?.set;setter?setter.call(this,v):this.value=v}this.dispatchEvent(new InputEvent('input',{bubbles:true,inputType:'insertText',data:v}));this.dispatchEvent(new Event('change',{bubbles:true}))}",
            [{"value": value}],
        )

    async def evaluate(self, expression: str, arg: Any = None) -> Any:
        function = f"function(arg){{return ({expression})(this,arg)}}"
        return await self._call(function, [{"value": arg}])

    async def type(self, text: str, *, delay: float = 0) -> None:
        await self.focus()
        await self.page.keyboard.type(text, delay=delay)

    async def press(self, key: str) -> None:
        await self.focus()
        await self.page.keyboard.press(key)

    async def input_value(self) -> str:
        return str(await self._call("function(){if(!('value' in this))throw new Error('Element has no value');return this.value}"))

    async def is_enabled(self) -> bool:
        return bool(await self._call("function(){return !this.disabled}"))

    async def is_editable(self) -> bool:
        return bool(await self._call("function(){return !this.disabled&&!this.readOnly&&(this.isContentEditable||/^(INPUT|TEXTAREA)$/.test(this.tagName))}"))

    async def is_checked(self) -> bool:
        return bool(await self._call("function(){return !!this.checked}"))

    async def check(self) -> None:
        if not await self.is_checked():
            await self.click()
        if not await self.is_checked():
            raise CDPError(f"Element {self.selector!r} could not be checked")

    async def uncheck(self) -> None:
        if await self.is_checked():
            await self.click()
        if await self.is_checked():
            raise CDPError(f"Element {self.selector!r} could not be unchecked")

    async def select_option(self, values: str | Sequence[str]) -> list[str]:
        selected = [values] if isinstance(values, str) else list(values)
        result = await self._call(
            "function(values){if(this.tagName!=='SELECT')throw new Error('Element is not a select');const wanted=new Set(values);for(const option of this.options)option.selected=wanted.has(option.value);this.dispatchEvent(new Event('input',{bubbles:true}));this.dispatchEvent(new Event('change',{bubbles:true}));return Array.from(this.selectedOptions,o=>o.value)}",
            [{"value": selected}],
        )
        return [str(value) for value in result]

    async def set_input_files(self, files: str | Path | Sequence[str | Path]) -> None:
        paths = [files] if isinstance(files, (str, Path)) else list(files)
        normalized = await asyncio.to_thread(self._normalize_files, paths)
        await self.page.session.send("DOM.setFileInputFiles", {"objectId": self.object_id, "files": normalized})

    @staticmethod
    def _normalize_files(files: Sequence[str | Path]) -> list[str]:
        normalized = [str(Path(path).expanduser().resolve()) for path in files]
        for path in normalized:
            if not Path(path).is_file():
                raise FileNotFoundError(path)
        return normalized

    async def text_content(self) -> str | None:
        value = await self._call("function(){return this.textContent}")
        return None if value is None else str(value)

    async def inner_text(self) -> str:
        return str(await self._call("function(){return this.innerText}"))

    async def get_attribute(self, name: str) -> str | None:
        value = await self._call("function(n){return this.getAttribute(n)}", [{"value": name}])
        return None if value is None else str(value)

    async def fill_value(self, value: str) -> None:
        await self.fill(value)

    async def dispose(self) -> None:
        if self._disposed:
            return
        self._disposed = True
        try:
            await self.page.session.send("Runtime.releaseObject", {"objectId": self.object_id})
        except CDPError:
            pass
