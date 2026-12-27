"""The CRM driver against the real public demo. Run with: pytest -m live

Uses made-up people only and deletes exactly the contacts it created.
"""

import secrets

import pytest
from playwright.async_api import async_playwright

from app.crm import FIELDS, Crm, CrmError

pytestmark = [pytest.mark.live, pytest.mark.anyio]
never = lambda: False


@pytest.fixture
async def crm():
    async with async_playwright() as p:
        browser = await p.chromium.launch()
        crm = await Crm.open(browser)
        await crm.login()
        crm.created = []
        yield crm
        for url in crm.created:
            status = await crm.page.evaluate(
                "async id => (await fetch('api/v1/Contact/' + id, {method: 'DELETE', headers: {'Content-Type': 'application/json'}})).status",
                url.rsplit("/", 1)[1],
            )
            assert status == 200, f"left behind: {url}"
        await browser.close()


@pytest.fixture
def person():
    tag = "".join(secrets.choice("abcdefghijklmnopqrstuvwxyz") for _ in range(8))
    return {"first_name": "Zorian", "last_name": f"Test{tag}", "email": f"{tag}@example.com", "phone": "+1 415 555 0132"}


async def test_creates_reads_back_and_reports_a_duplicate(crm, person):
    assert await crm.open_form() == dict.fromkeys(FIELDS, "")
    assert await crm.set_fields(person, never) == person
    result = await crm.save()
    crm.created.append(result["url"])
    assert result["verified"] and result["mismatches"] == {}
    assert result["stored"]["full_name"] == f"Zorian {person['last_name']}"

    assert await crm.edit_saved() == person
    await crm.set_fields({"first_name": "Zoriana"}, never)
    edited = await crm.save()
    assert edited["verified"] and edited["url"].rsplit("/", 1)[1] == result["url"].rsplit("/", 1)[1]
    assert edited["stored"]["full_name"] == f"Zoriana {person['last_name']}"

    await crm.open_form()
    await crm.set_fields(person, never)
    again = await crm.save()
    assert not again["saved"] and person["last_name"] in again["possible_duplicates"][0]
    # Correcting the form closes the warning instead of creating a second record.
    assert (await crm.set_fields({"first_name": "Zenon"}, never))["first_name"] == "Zenon"


async def test_wrong_input_is_reported_and_nothing_is_saved(crm, person):
    await crm.open_form()
    await crm.set_fields({**person, "last_name": "", "email": "not-an-email"}, never)
    result = await crm.save()
    assert not result["saved"]
    assert any("Last Name" in p for p in result["problems"]) and any("Email" in p for p in result["problems"])
    assert await crm.on_form()


async def test_stops_before_the_next_field(crm, person):
    await crm.open_form()
    answers = iter([False, True])
    form = await crm.set_fields(person, lambda: next(answers))
    assert form == {**dict.fromkeys(FIELDS, ""), "first_name": "Zorian"}


async def test_form_tools_need_the_form(crm):
    with pytest.raises(CrmError):
        await crm.read_form()


async def test_shared_account_look_does_not_reach_the_viewer(crm):
    await crm.page.reload()
    await crm.page.wait_for_selector('#navbar a[href="#Contact"]', state="attached")
    assert await crm.page.evaluate("document.documentElement.dir") != "rtl"
