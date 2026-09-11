import asyncio
import os

from cdp_automation import Browser


async def main() -> None:
    ws_url = os.environ["CDP_WS_URL"]
    browser = await Browser.connect(ws_url)
    try:
        page = await browser.get_active_page()
        await page.goto("https://example.com", wait_until="load")
        print(await page.title())
        print(await page.text_content("h1"))
    finally:
        await browser.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
