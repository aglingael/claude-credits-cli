"""Visible, persistent browser tools exposed to Claude through an in-process MCP server."""

from __future__ import annotations

import asyncio
import base64
import sys

from claude_agent_sdk import create_sdk_mcp_server, tool
from platformdirs import user_data_path
from playwright.async_api import async_playwright


PROFILE = user_data_path("claude-credits-cli") / "browser-profile"
BROWSER_TOOLS = (
    ("open", "Open a URL in the visible browser"),
    ("new_tab", "Open a URL in a new tab"),
    ("back", "Go back in browsing history"),
    ("snapshot", "Read the current page"),
    ("click", "Click an element"),
    ("click_text", "Click visible text"),
    ("fill", "Fill a text field"),
    ("fill_label", "Fill a field by its label"),
    ("press", "Press a key or shortcut"),
    ("tabs", "List browser tabs"),
    ("switch_tab", "Switch browser tab"),
    ("screenshot", "Capture the current tab"),
)


class Browser:
    def __init__(self):
        self.playwright = None
        self.context = None
        self.lock = asyncio.Lock()
        self.active_index = -1

    async def start(self):
        if self.context:
            return self.context
        async with self.lock:
            if self.context:
                return self.context
            PROFILE.mkdir(parents=True, exist_ok=True)
            self.playwright = await async_playwright().start()
            errors = []
            for channel in ("chrome", "msedge", None):
                try:
                    options = {"channel": channel} if channel else {}
                    self.context = await self.playwright.chromium.launch_persistent_context(
                        str(PROFILE), headless=False, accept_downloads=True, **options)
                    break
                except Exception as error:
                    errors.append(str(error))
            if self.context is None:
                install = await asyncio.create_subprocess_exec(
                    sys.executable, "-m", "playwright", "install", "chromium",
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
                _, stderr = await install.communicate()
                if install.returncode == 0:
                    try:
                        self.context = await self.playwright.chromium.launch_persistent_context(
                            str(PROFILE), headless=False, accept_downloads=True)
                    except Exception as error:
                        errors.append(str(error))
                if self.context is None:
                    await self.playwright.stop()
                    self.playwright = None
                    raise RuntimeError("Could not start a visible browser. Install Chrome or Edge. "
                                       + (stderr.decode(errors="replace")[-500:] if stderr else errors[-1]))
            return self.context

    async def page(self):
        context = await self.start()
        pages = [page for page in context.pages if not page.is_closed()]
        if not pages:
            return await context.new_page()
        if self.active_index < 0 or self.active_index >= len(context.pages) or context.pages[self.active_index].is_closed():
            self.active_index = len(context.pages) - 1
        return context.pages[self.active_index]

    async def close(self):
        if self.context:
            await self.context.close()
            self.context = None
        if self.playwright:
            await self.playwright.stop()
            self.playwright = None


def server(browser: Browser):
    def reply(value):
        return {"content": [{"type": "text", "text": str(value)}]}

    @tool("open", "Open a URL in a visible browser with a persistent sign-in profile.", {"url": str})
    async def open_page(args):
        page = await browser.page()
        await page.goto(args["url"], wait_until="domcontentloaded", timeout=30000)
        await page.bring_to_front()
        return reply(f"Opened {page.url}\nTitle: {await page.title()}\n" + (await page.locator("body").aria_snapshot())[:20000])

    @tool("new_tab", "Open a URL in a new visible browser tab.", {"url": str})
    async def new_tab(args):
        context = await browser.start()
        page = await context.new_page()
        browser.active_index = len(context.pages) - 1
        await page.goto(args["url"], wait_until="domcontentloaded", timeout=30000)
        await page.bring_to_front()
        return reply(f"Opened tab {browser.active_index}: {page.url}\nTitle: {await page.title()}")

    @tool("back", "Go back in the current tab's history.", {})
    async def back(args):
        page = await browser.page()
        await page.go_back(wait_until="domcontentloaded", timeout=30000)
        return reply(f"URL: {page.url}\n" + (await page.locator("body").aria_snapshot())[:16000])

    @tool("snapshot", "Read the current page's accessible structure and text.", {})
    async def snapshot(args):
        page = await browser.page()
        return reply(f"URL: {page.url}\nTitle: {await page.title()}\n" + (await page.locator("body").aria_snapshot())[:30000])

    @tool("click", "Click an element using a CSS selector.", {"selector": str})
    async def click(args):
        page = await browser.page()
        await page.locator(args["selector"]).first.click(timeout=10000)
        return reply(f"Clicked {args['selector']}\nURL: {page.url}\n" + (await page.locator("body").aria_snapshot())[:16000])

    @tool("click_text", "Click an element by its visible text.", {"text": str})
    async def click_text(args):
        page = await browser.page()
        await page.get_by_text(args["text"], exact=True).first.click(timeout=10000)
        return reply(f"Clicked {args['text']}\nURL: {page.url}\n" + (await page.locator("body").aria_snapshot())[:16000])

    @tool("fill", "Fill a text field using a CSS selector.", {"selector": str, "value": str})
    async def fill(args):
        page = await browser.page()
        await page.locator(args["selector"]).first.fill(args["value"], timeout=10000)
        return reply(f"Filled {args['selector']}")

    @tool("fill_label", "Fill a form field by its accessible label.", {"label": str, "value": str})
    async def fill_label(args):
        page = await browser.page()
        await page.get_by_label(args["label"], exact=True).first.fill(args["value"], timeout=10000)
        return reply(f"Filled {args['label']}")

    @tool("press", "Press a keyboard key or shortcut in the current page.", {"key": str})
    async def press(args):
        page = await browser.page()
        await page.keyboard.press(args["key"])
        return reply(f"Pressed {args['key']}\nURL: {page.url}")

    @tool("tabs", "List open browser tabs and their titles.", {})
    async def tabs(args):
        context = await browser.start()
        return reply("\n".join(f"{index}: {await page.title()} — {page.url}"
                               for index, page in enumerate(context.pages) if not page.is_closed()))

    @tool("switch_tab", "Switch to an open browser tab by its number from browser_tabs.", {"index": int})
    async def switch_tab(args):
        context = await browser.start()
        index = args["index"]
        if index < 0 or index >= len(context.pages):
            return reply(f"No tab number {index}.")
        page = context.pages[index]
        await page.bring_to_front()
        browser.active_index = index
        return reply(f"Selected {index}: {await page.title()} — {page.url}")

    @tool("screenshot", "See an image of the current visible browser tab.", {})
    async def screenshot(args):
        page = await browser.page()
        data = await page.screenshot()
        return {"content": [{"type": "image", "data": base64.b64encode(data).decode("ascii"),
                             "mimeType": "image/png"}]}

    return create_sdk_mcp_server("browser", tools=[open_page, new_tab, back, snapshot,
                                                   click, click_text,
                                                   fill, fill_label, press,
                                                   tabs, switch_tab, screenshot])
