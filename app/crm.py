"""Drives one EspoCRM workflow, creating a contact, in a real browser.

Every method reports what is on the page after the action, never what was asked for.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable

from playwright.async_api import Browser, Page, Route
from playwright.async_api import Error as PlaywrightError

BASE = "https://demo.us.espocrm.com/"
WIDTH, HEIGHT = 1280, 720

# The demo account is shared: visitors change its language, theme and even its text direction.
# Attributes stay the same, visible labels and positions do not.
FIELDS = {
    "first_name": "input[data-name=firstName]",
    "last_name": "input[data-name=lastName]",
    "email": ".cell[data-name=emailAddress] input.email-address",
    "phone": ".cell[data-name=phoneNumber] input.phone-number",
}
SAVE = "button[data-action=save]"
DUPLICATE = ".modal button[data-name=save]"


class CrmError(Exception):
    """A step that did not work, in words the agent can say aloud."""


def same(field: str, a: str, b: str) -> bool:
    """EspoCRM reformats phone numbers and lowercases emails, so compare the meaning."""
    if field == "phone":
        return re.sub(r"\D", "", a) == re.sub(r"\D", "", b)
    if field == "email":
        return a.strip().lower() == b.strip().lower()
    return " ".join(a.split()) == " ".join(b.split())


async def _plain_look(route: Route) -> None:
    """Show the default theme, left to right, in this browser only. The shared account is not changed."""
    response = await route.fetch()
    try:
        data = await response.json()
        data["preferences"].update(theme=None, themeParams=None)
    except (KeyError, TypeError, AttributeError, ValueError):
        await route.fulfill(response=response)
        return
    await route.fulfill(response=response, json=data)


async def _only_the_demo(route: Route) -> None:
    if route.request.url.startswith((BASE, "data:", "blob:")):
        await route.fallback()
    else:
        await route.abort()


class Crm:
    def __init__(self, page: Page) -> None:
        self.page = page
        self.record_url: str | None = None

    @classmethod
    async def open(cls, browser: Browser) -> Crm:
        context = await browser.new_context(viewport={"width": WIDTH, "height": HEIGHT}, locale="en-US")
        await context.route(re.compile(r"/api/v1/App/user\??$"), _plain_look)
        await context.route("**/*", _only_the_demo)
        return cls(await context.new_page())

    async def login(self) -> None:
        try:
            await self.page.goto(BASE)
            await self.page.select_option("#field-language", "en_US")
            await self.page.click("#btn-login")
            await self.page.wait_for_selector('#navbar a[href="#Contact"]', state="attached")
        except PlaywrightError as error:
            raise CrmError("The EspoCRM demo site did not open.") from error

    async def open_form(self) -> dict[str, str]:
        """Contacts, then Create Contact, the way a person gets there."""
        self.record_url = None
        await self._leave_dialog()
        await self._point_and_click('#navbar a[href="#Contact"]')
        await self._point_and_click('#main a[href="#Contact/create"]')
        await self.page.wait_for_selector(FIELDS["last_name"])
        return await self.read_form()

    async def edit_saved(self) -> dict[str, str]:
        """Open the contact saved in this session for a correction."""
        if not self.record_url:
            raise CrmError("No contact has been saved in this session yet.")
        if self.page.url != self.record_url:
            await self.page.goto(self.record_url)
        await self._point_at('#main [data-action="edit"]')
        # The button edits in place and keeps the address; the edit page has its own, which save() relies on.
        await self.page.goto(self.record_url.replace("/view/", "/edit/"))
        await self.page.wait_for_selector(FIELDS["last_name"])
        return await self.read_form()

    async def on_form(self) -> bool:
        at_form = "#Contact/create" in self.page.url or "#Contact/edit/" in self.page.url
        return at_form and await self.page.locator(FIELDS["last_name"]).count() > 0

    async def read_form(self) -> dict[str, str]:
        if not await self.on_form():
            raise CrmError("The contact form is not open.")
        return {name: (await self.page.input_value(css)).strip() for name, css in FIELDS.items()}

    async def set_fields(self, values: dict[str, str], stopped: Callable[[], bool]) -> dict[str, str]:
        """Type each value; stop before the next field when the person starts talking."""
        if not await self.on_form():
            raise CrmError("The contact form is not open.")
        await self._leave_dialog()
        for name, value in values.items():
            if stopped():
                break
            await self._point_at(FIELDS[name])
            await self.page.fill(FIELDS[name], value)
            await self.page.press(FIELDS[name], "Tab")
        return await self.read_form()

    async def save(self, allow_duplicate: bool = False) -> dict:
        """Save, open the record again from the server and compare every field with the form."""
        wanted = await self.read_form()
        # Old warnings fade out by themselves; wait so that they are not taken for new ones.
        await self._gone(".popover")
        button = SAVE
        if await self.page.locator(DUPLICATE).count():
            if not allow_duplicate:
                raise CrmError("EspoCRM still shows the possible duplicate warning.")
            button = DUPLICATE
        await self._point_and_click(button)
        for _ in range(100):
            if "#Contact/view/" in self.page.url:
                break
            if button == SAVE and await self.page.locator(DUPLICATE).count():
                if allow_duplicate:
                    return await self.save(allow_duplicate=True)
                rows = await self.page.locator(".modal table tr").all_inner_texts()
                return {"saved": False, "possible_duplicates": [" ".join(r.split()) for r in rows[1:6]]}
            problems = await self.page.locator(".popover").all_inner_texts()
            if problems:
                return {"saved": False, "problems": sorted(set(problems))}
            await asyncio.sleep(0.1)
        else:
            raise CrmError("EspoCRM did not confirm the save. The contact may or may not exist.")
        self.record_url = self.page.url
        await self.page.reload()
        stored = await self.read_record()
        expected = {
            "full_name": f"{wanted['first_name']} {wanted['last_name']}",
            "email": wanted["email"],
            "phone": wanted["phone"],
        }
        wrong = {k: {"wanted": v, "stored": stored[k]} for k, v in expected.items() if not same(k, v, stored[k])}
        return {"saved": True, "verified": not wrong, "stored": stored, "mismatches": wrong, "url": self.record_url}

    async def read_record(self) -> dict[str, str]:
        """The saved contact as the record page shows it."""
        await self.page.wait_for_selector('.record .field[data-name="name"]')

        async def text(css: str) -> str:
            found = self.page.locator(css)
            return (await found.first.inner_text()).strip() if await found.count() else ""

        name = await text('.record .field[data-name="name"]')
        return {
            "full_name": name,
            "email": await text('.record .field[data-name="emailAddress"] a[data-action="mailTo"]'),
            "phone": await text('.record .field[data-name="phoneNumber"] a[data-action="dial"]'),
        }

    async def _leave_dialog(self) -> None:
        cancel = self.page.locator(".modal button[data-name=cancel]")
        if await cancel.count():
            await cancel.first.click()
            await self._gone(".modal")

    async def _gone(self, css: str) -> None:
        await self.page.wait_for_function("css => !document.querySelector(css)", arg=css, timeout=8000)

    async def _point_and_click(self, css: str) -> None:
        await self._point_at(css)
        await self.page.locator(css).first.click()

    async def _point_at(self, css: str) -> None:
        """Outline the element so that the viewer sees where the agent is before it acts."""
        target = self.page.locator(css).first
        await target.wait_for()
        await target.scroll_into_view_if_needed()
        await target.evaluate(
            """el => { el.style.outline = '3px solid #f59e0b'; el.style.outlineOffset = '2px';
                       setTimeout(() => { el.style.outline = ''; el.style.outlineOffset = ''; }, 1500); }"""
        )
        await asyncio.sleep(0.35)
