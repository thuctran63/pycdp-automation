"""Lazy, composable element location for the documented practical selector subset."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .cdp.errors import CDPTimeoutError, ElementNotFoundError, StrictModeViolationError
from .utils.timeout import deadline_after, remaining_ms

if TYPE_CHECKING:
    from .element import Element
    from .page import Page, WaitState

Pattern = str | re.Pattern[str]

_QUERY_FUNCTION = r"""
(plan) => {
  let current = [document];
  const visible = e => {
    const s = getComputedStyle(e), r = e.getBoundingClientRect();
    return !!(r.width && r.height && s.visibility !== 'hidden' && s.display !== 'none' && s.opacity !== '0');
  };
  const match = (value, spec) => spec.regex
    ? new RegExp(spec.value, spec.flags).test(value)
    : spec.exact ? value === spec.value : value.includes(spec.value);
  const roleOf = e => (e.getAttribute('role') || ({BUTTON:'button',A:'link',INPUT:
    ({button:'button',submit:'button',reset:'button',checkbox:'checkbox',radio:'radio'}[e.type] || 'textbox'),
    TEXTAREA:'textbox',SELECT:'combobox',IMG:'img'}[e.tagName] || '')).toLowerCase();
  const nameOf = e => (e.getAttribute('aria-label') || e.getAttribute('alt') || e.innerText || e.textContent || '').trim();
  for (const step of plan) {
    if (step.kind === 'nth') {
      const index = step.index < 0 ? current.length + step.index : step.index;
      current = index >= 0 && index < current.length ? [current[index]] : [];
      continue;
    }
    const next = [];
    for (const root of current) {
      const all = Array.from(root.querySelectorAll('*'));
      if (step.kind === 'css') {
        let found;
        try { found = Array.from(root.querySelectorAll(step.selector)); }
        catch (error) { throw new Error(`Invalid selector ${step.selector}: ${error.message}`); }
        for (const e of found) if ((!step.visible || visible(e)) && (!step.text || e.textContent.includes(step.text))) next.push(e);
      } else if (step.kind === 'text') {
        for (const e of all) if (match((e.innerText || e.textContent || '').trim(), step.pattern)) next.push(e);
      } else if (step.kind === 'role') {
        for (const e of all) if (roleOf(e) === step.role && (!step.name || match(nameOf(e), step.name))) next.push(e);
      }
    }
    current = [...new Set(next)];
  }
  return current;
}
"""


def _pattern(value: Pattern, exact: bool) -> dict[str, Any]:
    if isinstance(value, re.Pattern):
        flags = ""
        if value.flags & re.IGNORECASE:
            flags += "i"
        if value.flags & re.MULTILINE:
            flags += "m"
        if value.flags & re.DOTALL:
            flags += "s"
        return {"value": value.pattern, "regex": True, "flags": flags, "exact": False}
    return {"value": value, "regex": False, "flags": "", "exact": exact}


def _css_step(selector: str) -> dict[str, Any]:
    selector = selector.strip()
    if selector.startswith("text="):
        return {"kind": "text", "pattern": _pattern(selector[5:].strip(), True)}
    visible = False
    if selector.endswith(":visible"):
        selector, visible = selector[:-8].rstrip(), True
    text: str | None = None
    match = re.search(r':has-text\(\s*(["\'])(.*?)\1\s*\)\s*$', selector)
    if match:
        text = match.group(2)
        selector = selector[: match.start()].rstrip() or "*"
    return {"kind": "css", "selector": selector or "*", "visible": visible, "text": text}


class Locator:
    """A lazy query plan. DOM lookup occurs only when an operation is awaited."""

    def __init__(self, page: Page, plan: Sequence[dict[str, Any]]) -> None:
        self.page = page
        self._plan = tuple(dict(step) for step in plan)

    def locator(self, selector: str) -> Locator:
        return Locator(self.page, (*self._plan, _css_step(selector)))

    def get_by_text(self, text: Pattern, *, exact: bool = False) -> Locator:
        return Locator(self.page, (*self._plan, {"kind": "text", "pattern": _pattern(text, exact)}))

    def get_by_role(self, role: str, *, name: Pattern | None = None, exact: bool = False) -> Locator:
        return Locator(self.page, (*self._plan, {"kind": "role", "role": role.lower(), "name": None if name is None else _pattern(name, exact)}))

    @property
    def first(self) -> Locator:
        return self.nth(0)

    @property
    def last(self) -> Locator:
        return self.nth(-1)

    def nth(self, index: int) -> Locator:
        return Locator(self.page, (*self._plan, {"kind": "nth", "index": index}))

    async def count(self) -> int:
        return int(await self.page.evaluate(f"({_QUERY_FUNCTION})({json.dumps(self._plan)}).length"))

    async def _resolve(self, *, strict: bool, timeout: float | None, visible: bool = False) -> Element:
        timeout_ms = self.page._default_timeout if timeout is None else timeout
        deadline = deadline_after(timeout_ms)
        while True:
            count = await self.count()
            if count and (not strict or count == 1):
                element = await self.page._locator_element(self._plan, strict=strict)
                if element is not None:
                    if not visible or await element.is_visible():
                        return element
                    await element.dispose()
            if strict and count > 1:
                raise StrictModeViolationError(f"Locator resolved to {count} elements")
            if remaining_ms(deadline) <= 0:
                raise ElementNotFoundError(f"Locator did not resolve after {timeout_ms:g} ms")
            await asyncio.sleep(min(0.075, remaining_ms(deadline) / 1000))

    async def wait_for(self, *, state: WaitState = "visible", timeout: float | None = None) -> None:
        if state not in {"attached", "detached", "visible", "hidden"}:
            raise ValueError("state must be attached, detached, visible, or hidden")
        timeout_ms = self.page._default_timeout if timeout is None else timeout
        deadline = deadline_after(timeout_ms)
        while True:
            count = await self.count()
            shown = False
            if count:
                element = await self.page._locator_element(self._plan, strict=False)
                if element:
                    try:
                        shown = await element.is_visible()
                    finally:
                        await element.dispose()
            if ((state == "attached" and count > 0) or (state == "detached" and count == 0)
                    or (state == "visible" and shown) or (state == "hidden" and not shown)):
                return
            if remaining_ms(deadline) <= 0:
                raise CDPTimeoutError(f"Timeout waiting for locator in state {state!r} after {timeout_ms:g} ms")
            await asyncio.sleep(min(0.075, remaining_ms(deadline) / 1000))

    async def _with_element(self, method: str, *args: Any, timeout: float | None = None, visible: bool = False, **kwargs: Any) -> Any:
        element = await self._resolve(strict=True, timeout=timeout, visible=visible)
        try:
            return await getattr(element, method)(*args, **kwargs)
        finally:
            await element.dispose()

    async def is_visible(self) -> bool:
        element = await self.page._locator_element(self._plan, strict=False)
        if not element:
            return False
        try:
            return await element.is_visible()
        finally:
            await element.dispose()

    async def is_enabled(self) -> bool: return bool(await self._with_element("is_enabled"))
    async def is_checked(self) -> bool: return bool(await self._with_element("is_checked"))
    async def is_editable(self) -> bool: return bool(await self._with_element("is_editable"))
    async def input_value(self, *, timeout: float | None = None) -> str: return await self._with_element("input_value", timeout=timeout)
    async def text_content(self, *, timeout: float | None = None) -> str | None: return await self._with_element("text_content", timeout=timeout)
    async def inner_text(self, *, timeout: float | None = None) -> str: return await self._with_element("inner_text", timeout=timeout)
    async def get_attribute(self, name: str, *, timeout: float | None = None) -> str | None: return await self._with_element("get_attribute", name, timeout=timeout)
    async def click(self, *, timeout: float | None = None, js_fallback: bool = False) -> None: await self._with_element("click", timeout=timeout, visible=True, js_fallback=js_fallback)
    async def fill(self, value: str, *, timeout: float | None = None) -> None: await self._with_element("fill", value, timeout=timeout, visible=True)
    async def type(self, text: str, *, delay: float = 0, timeout: float | None = None) -> None: await self._with_element("type", text, timeout=timeout, visible=True, delay=delay)
    async def press_sequentially(self, text: str, *, delay: float = 0, timeout: float | None = None) -> None: await self.type(text, delay=delay, timeout=timeout)
    async def press(self, key: str, *, timeout: float | None = None) -> None: await self._with_element("press", key, timeout=timeout, visible=True)
    async def hover(self, *, timeout: float | None = None) -> None: await self._with_element("hover", timeout=timeout, visible=True)
    async def check(self, *, timeout: float | None = None) -> None: await self._with_element("check", timeout=timeout, visible=True)
    async def uncheck(self, *, timeout: float | None = None) -> None: await self._with_element("uncheck", timeout=timeout, visible=True)
    async def set_input_files(self, files: str | Path | Sequence[str | Path], *, timeout: float | None = None) -> None: await self._with_element("set_input_files", files, timeout=timeout)
    async def evaluate(self, expression: str, arg: Any = None, *, timeout: float | None = None) -> Any: return await self._with_element("evaluate", expression, arg, timeout=timeout)
    async def bounding_box(self, *, timeout: float | None = None) -> dict[str, float] | None: return await self._with_element("bounding_box", timeout=timeout)
    async def scroll_into_view_if_needed(self, *, timeout: float | None = None) -> None: await self._with_element("scroll_into_view_if_needed", timeout=timeout)
