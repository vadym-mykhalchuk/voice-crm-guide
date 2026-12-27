"""Drives one EspoCRM workflow, creating a contact, in a real browser.

Every method reports what is on the page after the action, never what was asked for.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
from collections.abc import Callable

from playwright.async_api import Browser, Page, Response, Route
from playwright.async_api import Error as PlaywrightError

BASE = "https://demo.us.espocrm.com/"
WIDE, PHONE = (1280, 720), (390, 560)  # on a phone EspoCRM's own narrow layout stays readable
# The person hears silence while a step waits, so Playwright's usual 30 seconds are far too long.
STEP_MS = 10_000
OPEN_MS = 25_000  # the first page loads the whole EspoCRM, 8 to 13 seconds from Ukraine

# The demo account is shared: visitors change its language, theme and even its text direction.
# Attributes stay the same, visible labels and positions do not.
FIELDS = {
    "first_name": "input[data-name=firstName]",
    "last_name": "input[data-name=lastName]",
    "email": ".cell[data-name=emailAddress] input.email-address",
    "phone": ".cell[data-name=phoneNumber] input.phone-number",
}
NAVBAR = '#navbar a[href="#Contact"]'
MENU = "#navbar button[data-action=toggleCollapsable]"  # EspoCRM folds the menu on a narrow screen
EDIT = '#main [data-action="edit"]'
SAVE = "button[data-action=save]:visible"
DUPLICATE = ".modal button[data-name=save]"
LEAVE_FORM = ".dialog-confirm button[data-name=confirm]"
WARNING = ".popover"
ALERT = "#notification.alert-danger"


class CrmError(Exception):
    """A step that did not work, in words the agent can say aloud."""


def same(field: str, a: str, b: str) -> bool:
    """EspoCRM reformats phone numbers and lowercases emails, so compare the meaning."""
    if field == "phone":
        # The demo stores a phone number without any digits too, so then compare the text.
        return (re.sub(r"\D", "", a) or a) == (re.sub(r"\D", "", b) or b)
    if field == "email":
        return a.strip().lower() == b.strip().lower()
    return " ".join(a.split()) == " ".join(b.split())


async def _plain_look(route: Route) -> None:
    """Show the default theme, left to right, in this browser only. The shared account is not changed."""
    try:
        response = await route.fetch()
    except PlaywrightError:  # the conversation ended meanwhile, or the site did not answer and login() tries again
        with contextlib.suppress(PlaywrightError):
            await route.abort()
        return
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
        self.signed_out = False
        page.on("response", self._notice_sign_out)

    def _notice_sign_out(self, response: Response) -> None:
        # EspoCRM keeps showing the old page when the session has ended, so the page itself does not tell.
        if response.status == 401:
            self.signed_out = True

    @classmethod
    async def open(cls, browser: Browser, size: tuple[int, int] = WIDE) -> Crm:
        context = await browser.new_context(viewport={"width": size[0], "height": size[1]}, locale="en-US")
        context.set_default_timeout(STEP_MS)
        await context.route(re.compile(r"/api/v1/App/user\??$"), _plain_look)
        await context.route("**/*", _only_the_demo)
        return cls(await context.new_page())

    async def login(self) -> None:
        for last_try in (False, True):
            try:
                # The demo signs in by itself with this address.
                await self.page.goto(f"{BASE}?login=1&l=en_US", wait_until="commit")
                await self.page.wait_for_selector(NAVBAR, state="attached", timeout=OPEN_MS)
                self.signed_out = False
                return
            except PlaywrightError as error:
                if last_try:
                    raise CrmError(
                        "The EspoCRM demo site did not open in two tries. Please end this conversation and start a new one later."
                    ) from error
                await asyncio.sleep(2)

    async def open_form(self) -> dict[str, str]:
        """Contacts, then Create Contact, the way a person gets there."""
        await self._sign_in_again()
        await self._leave_dialog()
        if self.page.viewport_size == {"width": PHONE[0], "height": PHONE[1]}:
            await self._point_and_click(MENU)
        await self._point_and_click(NAVBAR)
        await self._leave_form_for('#main a[href="#Contact/create"]')
        await self._point_and_click('#main a[href="#Contact/create"]')
        await self.page.wait_for_selector(FIELDS["last_name"])
        return await self.read_form()

    async def edit_saved(self) -> dict[str, str]:
        """Open the contact saved in this session for a correction."""
        if not self.record_url:
            raise CrmError("No contact has been saved in this conversation yet.")
        if self.page.url == self.record_url and await self.on_form():
            return await self.read_form()
        await self._sign_in_again()
        await self._leave_dialog()
        await self.page.goto(self.record_url)
        try:
            await self._leave_form_for(EDIT)
        except PlaywrightError as error:
            raise CrmError("The saved contact did not open. Another visitor of this public demo may have removed it.") from error
        await self._point_and_click(EDIT)
        await self.page.wait_for_selector(FIELDS["last_name"])
        return await self.read_form()

    async def _sign_in_again(self) -> None:
        if self.signed_out or not await self.page.locator(NAVBAR).count():  # or a page that did not load
            await self.login()

    async def on_form(self) -> bool:
        return await self.page.locator(FIELDS["last_name"]).count() > 0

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

    async def save(self, allow_duplicate: bool, stopped: Callable[[], bool]) -> dict:
        """Save, open the record again from the server and compare every field with the form."""
        wanted = await self.read_form()
        if not await self.page.locator(DUPLICATE).count():
            # Old warnings fade out by themselves; wait so that they are not taken for new ones.
            await self._gone(WARNING)
            await self._press_save(SAVE, stopped)
            await self._save_answered()
        if await self.page.locator(DUPLICATE).count():
            if not allow_duplicate:
                rows = await self.page.locator(".modal table tr").all_inner_texts()
                return {"saved": False, "possible_duplicates": [" ".join(r.split())[:120] for r in rows[1:6]]}
            await self._press_save(DUPLICATE, stopped)
            await self._gone(DUPLICATE)
            await self._save_answered()
        problems = await self.page.locator(WARNING).all_inner_texts()
        if problems:
            return {"saved": False, "problems": sorted(set(problems))}
        if await self.on_form():
            alert = " ".join((await self.page.locator(ALERT).inner_text()).split())
            raise CrmError(f"EspoCRM did not confirm the save, it says: {alert}. The contact may or may not exist.")
        return await self._check_saved(wanted)

    async def _press_save(self, button: str, stopped: Callable[[], bool]) -> None:
        await self._point_at(button)
        if stopped():
            raise CrmError("The person started talking, so Save was not pressed.")
        await self.page.locator(button).first.click()

    async def _save_answered(self) -> None:
        """Wait until EspoCRM shows the saved record, a warning, a question about duplicates or an error."""
        try:
            await self.page.wait_for_function(
                """([form, ...answers]) => answers.some(css => document.querySelector(css)) ||
                    (location.hash.startsWith("#Contact/view/") && !document.querySelector(form))""",
                arg=[FIELDS["last_name"], WARNING, DUPLICATE, ALERT],
            )
        except PlaywrightError as error:
            raise CrmError("EspoCRM did not confirm the save. The contact may or may not exist.") from error
        if self.signed_out:
            raise CrmError("EspoCRM signed out and did not save. The form has to be opened and filled in again.")

    async def _check_saved(self, wanted: dict[str, str]) -> dict:
        self.record_url = self.page.url
        result = {"saved": True, "verified": False, "stored": {}, "mismatches": {}, "url": self.record_url}
        try:
            await self.page.reload(wait_until="commit")
            stored = await self.read_record()
        except PlaywrightError:
            return {**result, "error": "The contact is saved, but it did not open again, so the values are not checked."}
        expected = {
            "full_name": f"{wanted['first_name']} {wanted['last_name']}",
            "email": wanted["email"],
            "phone": wanted["phone"],
        }
        wrong = {k: {"wanted": v, "stored": stored[k]} for k, v in expected.items() if not same(k, v, stored[k])}
        return {**result, "verified": not wrong, "stored": stored, "mismatches": wrong}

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

    async def _leave_form_for(self, css: str) -> None:
        """Wait for the next page. EspoCRM first asks whether to leave a form with unsaved values."""
        await self.page.locator(f"{css}, {LEAVE_FORM}").first.wait_for()
        if await self.page.locator(LEAVE_FORM).count():
            await self._point_and_click(LEAVE_FORM)

    async def _gone(self, css: str) -> None:
        await self.page.wait_for_function("css => !document.querySelector(css)", arg=css)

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
