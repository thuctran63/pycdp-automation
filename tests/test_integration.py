import asyncio
import os
import re

import pytest

from cdp_automation import Browser

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
async def test_example_domain():
    ws_url = os.getenv("CDP_WS_URL")
    if not ws_url:
        pytest.skip("CDP_WS_URL is not set")
    async with await Browser.connect(ws_url) as browser:
        page = await browser.get_active_page()
        await page.goto("https://example.com")
        assert "Example" in await page.title()
        assert await page.text_content("h1") == "Example Domain"


@pytest.mark.asyncio
async def test_input_navigation_and_screenshot(tmp_path):
    ws_url = os.getenv("CDP_WS_URL")
    if not ws_url:
        pytest.skip("CDP_WS_URL is not set")
    async with await Browser.connect(ws_url) as browser:
        page = await browser.new_page()
        await page.goto(
            "data:text/html,<title>Phase 2</title><input id='text'><button id='button' onclick=\"document.body.dataset.clicked='yes'\">Go</button>",
            wait_until="load",
        )
        await page.fill("#text", "old")
        await page.fill("#text", "")
        await page.type("#text", "héllo")
        await page.press("#text", "Backspace")
        assert await page.evaluate("document.querySelector('#text').value") == "héll"
        assert await page.get_attribute("#text", "value") is None
        await page.click("#button")
        assert await page.evaluate("document.body.dataset.clicked") == "yes"
        output = tmp_path / "nested" / "shot.png"
        image = await page.screenshot(output)
        assert output.read_bytes() == image
        assert image.startswith(b"\x89PNG")
        await browser.close_page(page)


@pytest.mark.asyncio
async def test_page_api_and_target_lifecycle():
    ws_url = os.getenv("CDP_WS_URL")
    if not ws_url:
        pytest.skip("CDP_WS_URL is not set")
    async with await Browser.connect(ws_url) as browser:
        initial_target_ids = {page.target_id for page in await browser.pages()}
        page = await browser.new_page()
        assert page.target_id not in initial_target_ids
        assert page in await browser.pages()

        await page.goto(
            "data:text/html,<title>API coverage</title><main><p class='item' data-kind='first'> Alpha </p>"
            "<p class='item' style='display:none'>Beta</p><div id='later'></div></main>",
            wait_until="domcontentloaded",
        )
        assert await page.title() == "API coverage"
        assert await page.wait_for_url(re.compile(r"^data:text/html,")) == await page.url()
        assert await page.wait_for_url(lambda current: "API%20coverage" in current or "API coverage" in current)

        first = await page.query(".item")
        assert first is not None
        try:
            text = await first.text_content()
            assert text is not None
            assert text.strip() == "Alpha"
            assert (await first.inner_text()).strip() == "Alpha"
            assert await first.get_attribute("data-kind") == "first"
            assert await first.is_visible()
        finally:
            await first.dispose()

        items = await page.query_all(".item")
        assert len(items) == 2
        for item in items:
            await item.dispose()
        assert await page.is_visible(".item")
        assert not await page.is_visible(".missing")
        assert await page.wait_for_selector(".missing", state="hidden") is None

        await page.evaluate("setTimeout(() => { document.querySelector('#later').className = 'ready' }, 25)")
        later = await page.wait_for_selector("#later.ready", state="attached")
        assert later is not None
        await later.dispose()
        await page.evaluate("document.querySelector('#later').remove()")
        assert await page.wait_for_selector("#later", state="detached") is None

        await page.reload(wait_until="load")
        assert await page.title() == "API coverage"
        await browser.close_page(page)
        assert page.closed
        assert page.target_id not in {candidate.target_id for candidate in await browser.pages()}


@pytest.mark.asyncio
async def test_interactions_forms_dialogs_and_upload(tmp_path):
    ws_url = os.getenv("CDP_WS_URL")
    if not ws_url:
        pytest.skip("CDP_WS_URL is not set")
    upload = tmp_path / "upload.txt"
    upload.write_text("CDP upload", encoding="utf-8")
    async with await Browser.connect(ws_url) as browser:
        page = await browser.new_page()
        try:
            await page.goto(
                "data:text/html,<input id='text'><input id='check' type='checkbox'>"
                "<select id='select' multiple><option value='a'>A</option><option value='b'>B</option></select>"
                "<input id='file' type='file'><button id='dialog' onclick=\"prompt('Name?','guest')\">Dialog</button>"
                "<div id='hover' onmouseenter=\"this.dataset.hovered='yes'\">Hover</div>",
            )
            await page.fill("#text", "replace me")
            await page.focus("#text")
            await page.keyboard.press("Control+A")
            await page.keyboard.type("héllo")
            assert await page.input_value("#text") == "héllo"
            assert await page.is_enabled("#text")

            await page.check("#check")
            assert await page.is_checked("#check")
            await page.uncheck("#check")
            assert not await page.is_checked("#check")
            assert await page.select_option("#select", ["a", "b"]) == ["a", "b"]

            await page.hover("#hover")
            assert await page.get_attribute("#hover", "data-hovered") == "yes"
            await page.mouse.wheel(delta_y=20)
            await page.set_input_files("#file", upload)
            assert await page.evaluate("document.querySelector('#file').files[0].name") == "upload.txt"

            dialog_task = asyncio.create_task(page.wait_for_dialog())
            await asyncio.sleep(0)
            click_task = asyncio.create_task(page.click("#dialog"))
            dialog = await dialog_task
            assert dialog.type == "prompt"
            assert dialog.message == "Name?"
            assert dialog.default_value == "guest"
            await dialog.accept("automation")
            await click_task

            await page.evaluate("setTimeout(() => document.body.dataset.ready = 'yes', 20)")
            assert await page.wait_for_function("document.body.dataset.ready === 'yes'")
        finally:
            await browser.close_page(page)
