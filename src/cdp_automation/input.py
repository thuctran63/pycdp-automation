"""Page-level keyboard and mouse input devices."""

import asyncio
from typing import Literal

from .cdp.session import CDPSession

MouseButton = Literal["left", "right", "middle", "back", "forward", "none"]

_MODIFIERS = {"Alt": 1, "Control": 2, "Meta": 4, "Shift": 8}
_KEYS: dict[str, tuple[str, str, int]] = {
    "Enter": ("Enter", "Enter", 13), "Tab": ("Tab", "Tab", 9),
    "Backspace": ("Backspace", "Backspace", 8), "Escape": ("Escape", "Escape", 27),
    "Delete": ("Delete", "Delete", 46), "Insert": ("Insert", "Insert", 45),
    "Home": ("Home", "Home", 36), "End": ("End", "End", 35),
    "PageUp": ("PageUp", "PageUp", 33), "PageDown": ("PageDown", "PageDown", 34),
    "ArrowLeft": ("ArrowLeft", "ArrowLeft", 37), "ArrowUp": ("ArrowUp", "ArrowUp", 38),
    "ArrowRight": ("ArrowRight", "ArrowRight", 39), "ArrowDown": ("ArrowDown", "ArrowDown", 40),
    "Space": (" ", "Space", 32),
    **{f"F{i}": (f"F{i}", f"F{i}", 111 + i) for i in range(1, 13)},
}


class Keyboard:
    def __init__(self, session: CDPSession) -> None:
        self._session = session
        self._modifiers = 0
        self._pressed: set[str] = set()

    async def down(self, key: str) -> None:
        if key in _MODIFIERS:
            self._modifiers |= _MODIFIERS[key]
        name, code, virtual = _key_definition(key)
        await self._session.send("Input.dispatchKeyEvent", {
            "type": "rawKeyDown", "key": name, "code": code,
            "windowsVirtualKeyCode": virtual, "nativeVirtualKeyCode": virtual,
            "modifiers": self._modifiers, "autoRepeat": key in self._pressed,
        })
        self._pressed.add(key)

    async def up(self, key: str) -> None:
        name, code, virtual = _key_definition(key)
        await self._session.send("Input.dispatchKeyEvent", {
            "type": "keyUp", "key": name, "code": code,
            "windowsVirtualKeyCode": virtual, "nativeVirtualKeyCode": virtual,
            "modifiers": self._modifiers,
        })
        self._pressed.discard(key)
        if key in _MODIFIERS:
            self._modifiers &= ~_MODIFIERS[key]

    async def press(self, shortcut: str, *, delay: float = 0) -> None:
        parts = shortcut.split("+")
        if any(not part for part in parts):
            raise ValueError(f"Invalid keyboard shortcut: {shortcut!r}")
        modifiers, key = parts[:-1], parts[-1]
        for modifier in modifiers:
            if modifier not in _MODIFIERS:
                raise ValueError(f"Unsupported modifier: {modifier!r}")
        try:
            for modifier in modifiers:
                await self.down(modifier)
            await self.down(key)
            if delay > 0:
                await asyncio.sleep(delay / 1000)
            await self.up(key)
        finally:
            for modifier in reversed(modifiers):
                if modifier in self._pressed:
                    await self.up(modifier)

    async def type(self, text: str, *, delay: float = 0) -> None:
        for character in text:
            await self.insert_text(character)
            if delay > 0:
                await asyncio.sleep(delay / 1000)

    async def insert_text(self, text: str) -> None:
        await self._session.send("Input.insertText", {"text": text})


def _key_definition(key: str) -> tuple[str, str, int]:
    if key in _MODIFIERS:
        return key, f"{key}Left", {"Alt": 18, "Control": 17, "Meta": 91, "Shift": 16}[key]
    if key in _KEYS:
        return _KEYS[key]
    if len(key) == 1:
        upper = key.upper()
        return key, f"Key{upper}" if upper.isalpha() else key, ord(upper)
    raise ValueError(f"Unsupported key: {key!r}")


class Mouse:
    def __init__(self, session: CDPSession) -> None:
        self._session = session
        self._x = 0.0
        self._y = 0.0
        self._button: MouseButton = "none"

    async def move(self, x: float, y: float, *, steps: int = 1) -> None:
        if steps < 1:
            raise ValueError("steps must be at least 1")
        start_x, start_y = self._x, self._y
        for step in range(1, steps + 1):
            self._x = start_x + (x - start_x) * step / steps
            self._y = start_y + (y - start_y) * step / steps
            await self._session.send("Input.dispatchMouseEvent", {
                "type": "mouseMoved", "x": self._x, "y": self._y, "button": self._button,
            })

    async def down(self, *, button: MouseButton = "left", click_count: int = 1) -> None:
        self._button = button
        await self._session.send("Input.dispatchMouseEvent", {
            "type": "mousePressed", "x": self._x, "y": self._y,
            "button": button, "clickCount": click_count,
        })

    async def up(self, *, button: MouseButton = "left", click_count: int = 1) -> None:
        await self._session.send("Input.dispatchMouseEvent", {
            "type": "mouseReleased", "x": self._x, "y": self._y,
            "button": button, "clickCount": click_count,
        })
        self._button = "none"

    async def click(self, x: float, y: float, *, button: MouseButton = "left", click_count: int = 1, delay: float = 0) -> None:
        await self.move(x, y)
        await self.down(button=button, click_count=click_count)
        if delay > 0:
            await asyncio.sleep(delay / 1000)
        await self.up(button=button, click_count=click_count)

    async def wheel(self, delta_x: float = 0, delta_y: float = 0) -> None:
        await self._session.send("Input.dispatchMouseEvent", {
            "type": "mouseWheel", "x": self._x, "y": self._y,
            "deltaX": delta_x, "deltaY": delta_y,
        })
