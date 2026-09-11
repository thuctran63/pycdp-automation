"""JavaScript dialog model."""

from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from .page import Page

DialogType = Literal["alert", "confirm", "prompt", "beforeunload"]


class Dialog:
    def __init__(self, page: "Page", dialog_type: DialogType, message: str, default_value: str = "") -> None:
        self.page = page
        self.type = dialog_type
        self.message = message
        self.default_value = default_value
        self._handled = False

    async def accept(self, prompt_text: str | None = None) -> None:
        if self._handled:
            raise RuntimeError("Dialog has already been handled")
        params: dict[str, object] = {"accept": True}
        if prompt_text is not None:
            params["promptText"] = prompt_text
        await self.page.session.send("Page.handleJavaScriptDialog", params)
        self._handled = True

    async def dismiss(self) -> None:
        if self._handled:
            raise RuntimeError("Dialog has already been handled")
        await self.page.session.send("Page.handleJavaScriptDialog", {"accept": False})
        self._handled = True
