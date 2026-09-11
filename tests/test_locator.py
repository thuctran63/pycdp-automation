import re
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import pytest

from cdp_automation import Locator, StrictModeViolationError
from cdp_automation.locator import _css_step
from cdp_automation.page import Page


class FakePage:
    def __init__(self) -> None:
        self._default_timeout = 25
        self.count = 1
        self.element = SimpleNamespace(
            click=AsyncMock(),
            fill=AsyncMock(),
            is_visible=AsyncMock(return_value=True),
            dispose=AsyncMock(),
        )
        self.plans = []

    async def evaluate(self, expression: str):
        return self.count

    async def _locator_element(self, plan, *, strict: bool):
        self.plans.append((plan, strict))
        return self.element


def test_selector_subset_and_lazy_nested_plan():
    page = FakePage()
    locator = Locator(cast(Page, page), []).locator('section:has-text("Account")').locator("button:visible").last
    assert _css_step("text=Save")["kind"] == "text"
    assert locator._plan == (
        {"kind": "css", "selector": "section", "visible": False, "text": "Account"},
        {"kind": "css", "selector": "button", "visible": True, "text": None},
        {"kind": "nth", "index": -1},
    )
    assert page.plans == []


def test_text_and_role_pattern_plans():
    page = FakePage()
    locator = Locator(cast(Page, page), []).get_by_text(re.compile("hello", re.I)).get_by_role(
        "BUTTON", name="Save", exact=True
    )
    assert locator._plan[0]["pattern"]["flags"] == "i"
    assert locator._plan[1]["role"] == "button"
    assert locator._plan[1]["name"]["exact"] is True


@pytest.mark.asyncio
async def test_action_uses_fresh_strict_handle_and_disposes_it():
    page = FakePage()
    locator = Locator(cast(Page, page), []).locator("button")
    await locator.click()
    page.element.click.assert_awaited_once_with(js_fallback=False)
    page.element.dispose.assert_awaited_once()
    assert page.plans[-1][1] is True


@pytest.mark.asyncio
async def test_strict_action_rejects_multiple_matches():
    page = FakePage()
    page.count = 2
    with pytest.raises(StrictModeViolationError):
        await Locator(cast(Page, page), []).locator("button").fill("value")