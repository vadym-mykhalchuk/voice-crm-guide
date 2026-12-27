"""The CRM driver against the real public demo. Run with: pytest -m live

Uses made-up people only and deletes exactly the contacts it created.
"""

import json
import re
import secrets
import time

import pytest
from playwright.async_api import async_playwright

from app.crm import FIELDS, NAVBAR, Crm, CrmError

pytestmark = [pytest.mark.live, pytest.mark.anyio]
never = lambda: False


async def call(crm, method, path, body=None):
    """The demo's own API, with the session of this browser."""
    return await crm.page.evaluate(
        """async ([method, path, body]) => {
            const answer = await fetch('api/v1/' + path, {method, body, headers: {'Content-Type': 'application/json'}});
            return [answer.status, await answer.json().catch(() => null)]; // some answers have no body
        }""",
        [method, path, body and json.dumps(body)],
    )


@pytest.fixture
async def crm():
    async with async_playwright() as p:
        browser = await p.chromium.launch()
        crm = await Crm.open(browser)
        await crm.login()
        crm.created = set()
        yield crm
        for contact in crm.created:
            status, _ = await call(crm, "DELETE", contact)
            assert status == 200, f"left behind: {contact}"
        await browser.close()


@pytest.fixture
def person():
    tag = "".join(secrets.choice("abcdefghijklmnopqrstuvwxyz") for _ in range(8))
    return {"first_name": "Zoë-Ann", "last_name": f"O'{tag} Fixture", "email": f"{tag}@example.com", "phone": "+1 415 555 0132"}


async def save(crm, allow_duplicate=False):
    result = await crm.save(allow_duplicate, never)
    if result["saved"]:
        crm.created.add(result["url"].split("#")[1].replace("/view", ""))
    return result


async def test_creates_corrects_and_reports_a_duplicate(crm, person):
    assert await crm.open_form() == dict.fromkeys(FIELDS, "")
    assert await crm.set_fields(person, never) == person
    result = await save(crm)
    assert result["verified"] and result["mismatches"] == {}
    assert result["stored"]["full_name"] == f"Zoë-Ann {person['last_name']}"

    assert await crm.edit_saved() == person
    changed = await crm.set_fields({"first_name": "Zoriana", "phone": ""}, never)
    assert await crm.edit_saved() == changed == {**person, "first_name": "Zoriana", "phone": ""}
    edited = await save(crm)
    assert edited["verified"] and edited["url"] == result["url"]
    assert edited["stored"] == {"full_name": f"Zoriana {person['last_name']}", "email": person["email"], "phone": ""}

    await crm.open_form()
    await crm.set_fields(person, never)
    again = await save(crm)
    assert not again["saved"] and person["last_name"] in again["possible_duplicates"][0]
    # Correcting the form closes the warning instead of creating a second record.
    assert (await crm.set_fields({"first_name": "Zenon"}, never))["first_name"] == "Zenon"
    second = await save(crm, allow_duplicate=True)
    assert second["verified"] and second["url"] != result["url"]

    # A half-filled form does not block the way to the saved contact.
    await crm.open_form()
    await crm.set_fields({"first_name": "Zorian"}, never)
    assert (await crm.edit_saved())["first_name"] == "Zenon"


async def test_starts_over_from_a_filled_form(crm, person):
    await crm.open_form()
    await crm.set_fields(person, never)
    assert await crm.open_form() == dict.fromkeys(FIELDS, "")


async def test_wrong_input_is_reported_and_nothing_is_saved(crm, person):
    await crm.open_form()
    await crm.set_fields({**person, "last_name": "", "email": "jane at example"}, never)
    result = await save(crm)
    assert result == {"saved": False, "problems": ["Email should be a valid email", "Last Name is required"]}
    await crm.set_fields(person, never)
    assert (await save(crm))["verified"]


async def test_a_server_error_is_reported_at_once_and_can_be_retried(crm, person):
    await crm.open_form()
    await crm.set_fields(person, never)
    await crm.page.route("**/api/v1/Contact", lambda route: route.fulfill(status=500), times=1)
    started = time.monotonic()
    with pytest.raises(CrmError, match="Internal server error"):
        await crm.save(False, never)
    assert time.monotonic() - started < 5
    assert (await save(crm))["verified"]


async def test_a_saved_contact_that_cannot_be_checked_is_still_saved(crm, person):
    await crm.open_form()
    await crm.set_fields(person, never)
    await crm.page.route(re.compile(r"espocrm\.com/\?l=en_US$"), lambda route: route.abort(), times=1)
    result = await save(crm)
    assert result["saved"] and not result["verified"] and "not checked" in result["error"]
    assert await crm.open_form() == dict.fromkeys(FIELDS, "")
    assert await crm.edit_saved() == person


async def test_a_removed_contact_is_named_as_the_reason(crm, person):
    await crm.open_form()
    await crm.set_fields(person, never)
    await save(crm)
    await call(crm, "DELETE", crm.created.pop())
    await crm.page.goto("about:blank")
    with pytest.raises(CrmError, match="removed"):
        await crm.edit_saved()


async def test_signs_in_again_when_the_session_ended(crm, person):
    await crm.open_form()
    await crm.set_fields(person, never)
    # What Log Out does, but without leaving the form.
    token = await crm.page.evaluate("atob(localStorage['espo-user-auth']).split(':')[1]")
    assert (await call(crm, "POST", "App/destroyAuthToken", {"token": token}))[0] == 200
    with pytest.raises(CrmError, match="signed out"):
        await crm.save(False, never)
    assert await crm.open_form() == dict.fromkeys(FIELDS, "")


async def test_login_survives_one_failed_load(crm):
    await crm.page.route("**/*login=1*", lambda route: route.abort(), times=1)
    await crm.login()
    assert await crm.page.locator(NAVBAR).count()


async def test_stops_before_the_next_field(crm, person):
    await crm.open_form()
    answers = iter([False, True])
    form = await crm.set_fields(person, lambda: next(answers))
    assert form == {**dict.fromkeys(FIELDS, ""), "first_name": person["first_name"]}


async def test_talking_stops_save_before_the_click(crm, person):
    await crm.open_form()
    await crm.set_fields(person, never)
    with pytest.raises(CrmError, match="Save was not pressed"):
        await crm.save(False, lambda: True)
    assert await crm.read_form() == person


async def test_form_tools_need_the_form(crm):
    with pytest.raises(CrmError):
        await crm.read_form()


async def test_shared_account_look_does_not_reach_the_viewer(crm):
    await crm.page.reload()
    await crm.page.wait_for_selector(NAVBAR, state="attached")
    assert await crm.page.evaluate("document.documentElement.dir") != "rtl"
