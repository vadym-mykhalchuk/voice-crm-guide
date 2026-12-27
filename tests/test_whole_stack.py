"""The whole product as a visitor meets it: page and microphone, server, live screen, the real EspoCRM demo.

Only Deepgram is replaced, by the script in fake_deepgram.py, so no key is needed. Run with: pytest -m live
Uses made-up people only and deletes exactly the contacts it created.
"""

import asyncio
import base64
import re
import secrets
from types import SimpleNamespace

import pytest
import uvicorn
from playwright.async_api import async_playwright, expect
from websockets.asyncio.server import serve

from app import main
from app.crm import FIELDS, Crm
from tests.fake_deepgram import FakeDeepgram

pytestmark = [pytest.mark.live, pytest.mark.anyio]
WEB_PORT, VOICE_PORT = 8971, 8972

# Listens to what really reaches the loudspeaker, whatever way the page plays it.
EAR = """
const connect = AudioNode.prototype.connect;
AudioNode.prototype.connect = function (to, ...rest) {
  if (to instanceof AudioDestinationNode) connect.call(this, window.ear = this.context.ear ??= this.context.createAnalyser());
  return connect.call(this, to, ...rest);
};"""
IS_LOUD = """() => {
  if (window.ear?.context.state !== 'running') return false;
  const wave = new Float32Array(ear.fftSize);
  ear.getFloatTimeDomainData(wave);
  return wave.some(sample => Math.abs(sample) > 0.01);
}"""
# Mean difference per colour value, 0 to 255, between the live view and a screenshot, both shrunk to hide JPEG noise.
DIFFERENCE = """async png => {
  const pixels = image => {
    const small = new OffscreenCanvas(64, 36).getContext('2d');
    small.imageSmoothingQuality = 'high';
    small.drawImage(image, 0, 0, 64, 36);
    return small.getImageData(0, 0, 64, 36).data;
  };
  const shot = new Blob([Uint8Array.from(atob(png), c => c.charCodeAt(0))], {type: 'image/png'});
  const seen = pixels(document.getElementById('view')), real = pixels(await createImageBitmap(shot));
  return seen.reduce((sum, value, i) => sum + Math.abs(value - real[i]), 0) / seen.length;
}"""
DELETE_BY_LAST_NAME = """async name => {
  const where = {'where[0][type]': 'equals', 'where[0][attribute]': 'lastName', 'where[0][value]': name};
  const found = await (await fetch('api/v1/Contact?' + new URLSearchParams(where))).json();
  const remove = {method: 'DELETE', headers: {'Content-Type': 'application/json'}};
  return Promise.all(found.list.map(async ({id}) => (await fetch('api/v1/Contact/' + id, remove)).status));
}"""


async def until(check, seconds=10):
    async with asyncio.timeout(seconds):
        while not await check():
            await asyncio.sleep(0.05)


class Visitor:
    """The page in the visitor's browser, plus a look behind the scenes at the guide's own browser."""

    def __init__(self, page, deepgram, server):
        self.page, self.deepgram, self.server = page, deepgram, server
        self.guides = []  # the server's browser for each conversation
        self.toggle, self.state, self.words, self.steps, self.notice = (
            page.locator(f"#{name}") for name in ("toggle", "state", "words", "steps", "notice")
        )

    async def start(self):
        """Press Start; returns the agent's side of the new conversation."""
        await self.toggle.click()
        agent = await asyncio.wait_for(self.deepgram.conversations.get(), 20)
        await asyncio.wait_for(agent.ready.wait(), 20)
        return agent

    @property
    def guide(self):
        return self.guides[-1].page

    async def hears_sound(self):
        return await self.page.evaluate(IS_LOUD)

    async def hears_nothing(self):
        return not await self.hears_sound()

    async def sees_the_guide_work(self):
        shot = base64.b64encode(await self.guide.screenshot()).decode()
        return await self.page.evaluate(DIFFERENCE, shot) < 1

    async def is_back_at_the_start(self):
        """Ready for another conversation, with nothing left running."""
        await expect(self.state).to_have_text(re.compile("Not started|Conversation ended"))
        await expect(self.toggle).to_be_enabled()
        await until(self.hears_nothing, 1)
        await until(self.place_is_free)

    async def place_is_free(self):
        return main.limits.active == 0 and all(guide.page.is_closed() for guide in self.guides)


@pytest.fixture
async def browser():
    async with async_playwright() as p:
        # The full Chromium: the headless shell cannot refuse a microphone.
        browser = await p.chromium.launch(channel="chromium", args=["--use-fake-device-for-media-stream"])
        yield browser
        await browser.close()


@pytest.fixture
async def visitor(browser, monkeypatch):
    monkeypatch.setenv("DEEPGRAM_API_KEY", "not-a-key")
    monkeypatch.setattr(main, "URL", f"ws://127.0.0.1:{VOICE_PORT}")
    monkeypatch.setattr(main, "limits", main.Limits())
    deepgram, errors = FakeDeepgram(), []
    loop = asyncio.get_running_loop()
    report = loop.get_exception_handler()

    def ignore_resets(loop, context):
        # On Windows asyncio raises this from its own clean-up when a browser drops its connection.
        if not isinstance(context.get("exception"), ConnectionResetError):
            report(loop, context)

    loop.set_exception_handler(ignore_resets)
    server = uvicorn.Server(uvicorn.Config(main.app, port=WEB_PORT, log_level="warning"))
    async with serve(deepgram, "127.0.0.1", VOICE_PORT):
        running = asyncio.create_task(server.serve())
        context = await browser.new_context(permissions=["microphone"])
        await context.add_init_script(EAR)
        visitor = Visitor(await context.new_page(), deepgram, server)

        async def open_and_remember(*args):
            visitor.guides.append(await Crm.open(*args))
            return visitor.guides[-1]

        monkeypatch.setattr(main, "Crm", SimpleNamespace(open=open_and_remember))
        visitor.page.on("pageerror", lambda error: errors.append(error))
        while not server.started:
            await asyncio.sleep(0.05)
        await visitor.page.goto(f"http://127.0.0.1:{WEB_PORT}/")
        yield visitor
        await context.close()
        server.should_exit = True
        await running
    assert errors == []


@pytest.fixture
async def crm(browser):
    """Somebody else's browser at the EspoCRM demo, to check what was really stored."""
    crm = await Crm.open(browser)
    await crm.login()
    return crm


@pytest.fixture
async def person(crm):
    """Goes before `visitor` in a test, so that the guide has stopped working when the contact is deleted."""
    tag = "".join(secrets.choice("abcdefghijklmnopqrstuvwxyz") for _ in range(8))
    person = {
        "first_name": "Jon",
        "last_name": f"{tag.title()}Fixture",
        "email": f"{tag}@example.com",
        "phone": "+1 415 555 0132",
    }
    yield person
    assert set(await crm.page.evaluate(DELETE_BY_LAST_NAME, person["last_name"])) <= {200}


async def test_talks_while_it_works_and_the_details_are_saved(crm, person, visitor):
    agent = await visitor.start()
    await agent.calls("get_action_log")  # answered only when the login is over
    await agent.hears("Yes, let's add a contact.")
    await agent.says("I am opening the contact form.", seconds=6)
    await agent.calls("open_contact_form")
    await until(visitor.sees_the_guide_work)
    assert await visitor.hears_sound()
    assert agent.loudest > 1000  # the microphone reaches the agent

    assert (await agent.calls("set_fields", **person))["form"] == person
    await agent.says(f"I have Jon {person['last_name']}. Shall I save it?")
    await until(visitor.hears_nothing)  # an answer given before the question was heard does not count
    await agent.hears("Yes, please.")
    assert (await agent.calls("save_contact"))["verified"]
    await until(visitor.sees_the_guide_work)

    link = await visitor.steps.locator("a").get_attribute("href")
    await crm.page.goto(link)
    assert await crm.read_record() == {
        "full_name": f"Jon {person['last_name']}",
        "email": person["email"],
        "phone": person["phone"],
    }


async def test_a_phone_gets_the_narrow_crm(person, visitor):
    await visitor.page.set_viewport_size({"width": 390, "height": 844})
    agent = await visitor.start()
    await agent.calls("open_contact_form")
    assert (await agent.calls("set_fields", **person))["form"] == person
    await until(visitor.sees_the_guide_work)
    assert (await agent.calls("open_contact_form"))["form"] == dict.fromkeys(FIELDS, "")  # starts over
    assert await visitor.page.evaluate("[view.width, view.height, document.documentElement.scrollWidth]") == [390, 560, 390]


async def test_question_and_correction_before_save(crm, person, visitor):
    agent = await visitor.start()
    await agent.calls("open_contact_form")
    await agent.calls("set_fields", **person)
    await agent.says(f"I have Jon {person['last_name']}. Shall I save it?")
    await agent.hears("What does the account field mean?")
    await agent.says("It is the company the contact works for.")
    assert (await agent.calls("read_form"))["form"] == person

    await agent.says(f"So, Jon {person['last_name']}. Shall I save it?")
    # A tool call may come before the words that caused it: Deepgram holds the text until the turn is confirmed.
    await agent.send("UserStartedSpeaking")
    corrected = await agent.calls("set_fields", first_name="John")
    await agent.send("ConversationText", role="user", content="Wait, it is John with an h.")
    assert corrected["form"] == {**person, "first_name": "John"}
    assert not (await agent.calls("save_contact"))["saved"]  # nobody agreed to John yet

    await agent.says(f"Now it says John {person['last_name']}. Shall I save it?")
    await agent.hears("Yes.")
    assert (await agent.calls("save_contact"))["verified"]
    await crm.page.goto(await visitor.steps.locator("a").get_attribute("href"))
    assert (await crm.read_record())["full_name"] == f"John {person['last_name']}"

    log = (await agent.calls("get_action_log"))["actions"]
    done = [(entry["action"], entry["result"].get("saved")) for entry in log]
    assert done == [
        ("open_contact_form", None),
        ("set_fields", None),
        ("read_form", None),
        ("set_fields", None),
        ("save_contact", False),
        ("save_contact", True),
    ]
    await expect(visitor.steps.locator("> *")).to_have_count(len(log))
    await expect(visitor.words).to_contain_text("Wait, it is John with an h.")


async def test_talking_stops_the_voice_and_the_typing(person, visitor):
    agent = await visitor.start()
    await agent.calls("open_contact_form")
    await agent.says("I am typing the details now.", seconds=12)
    typing = await agent.request("set_fields", **person)
    await until(visitor.hears_sound)
    await until(lambda: visitor.guide.input_value(FIELDS["first_name"]))
    report = await agent.is_interrupted(typing, "set_fields")
    await until(visitor.hears_nothing, 1)

    form = (await agent.calls("read_form"))["form"]
    typed = {name: value for name, value in form.items() if value}
    assert "first_name" in typed and "phone" not in typed
    assert typed.items() <= person.items()  # every field is complete or empty
    left = [name for name in person if name not in typed]
    entry = (await agent.calls("get_action_log"))["actions"][1]
    assert entry["action"] == "set_fields" and entry["result"] == {"form": form, "interrupted_before": left}
    assert "interrupted" in report and person["first_name"] in report
    assert agent.answered_after_cancel == []
    await expect(visitor.steps.locator("> *").nth(1)).to_contain_text(re.compile("not typed.*phone", re.IGNORECASE | re.DOTALL))

    assert not (await agent.calls("save_contact"))["saved"]
    assert await visitor.steps.locator("a").count() == 0
    assert "#Contact/create" in visitor.guide.url


async def test_end_button_and_starting_again(visitor):
    first = await visitor.start()
    await first.calls("open_contact_form")
    await first.says("I will talk for a while.", seconds=12)
    await until(visitor.hears_sound)
    await visitor.toggle.click()
    await visitor.is_back_at_the_start()
    await expect(visitor.notice).to_be_hidden()
    await asyncio.wait_for(first.socket.wait_closed(), 5)

    second = await visitor.start()
    await expect(visitor.words).not_to_contain_text("I will talk for a while.")
    await expect(visitor.steps.locator("> *")).to_have_count(0)
    assert await second.calls("get_action_log") == {"actions": []}
    await second.says("Here I am again.", seconds=5)
    await until(visitor.hears_sound)


async def test_refused_microphone_is_explained(visitor):
    await visitor.page.context.clear_permissions()
    await visitor.toggle.click()
    await expect(visitor.notice).to_contain_text("microphone")
    await visitor.is_back_at_the_start()
    assert visitor.deepgram.conversations.empty()  # no minutes were spent


@pytest.mark.parametrize("lost", ["voice service", "web server"])
async def test_lost_connection_is_explained(visitor, lost):
    agent = await visitor.start()
    await agent.says("I will talk for a while.", seconds=12)
    await until(visitor.hears_sound)
    if lost == "voice service":
        agent.socket.transport.abort()
    else:
        visitor.server.should_exit = True
    await expect(visitor.notice).to_contain_text("connection")
    await visitor.is_back_at_the_start()


async def test_closing_the_page_frees_the_place(visitor):
    agent = await visitor.start()
    await visitor.page.close()
    await asyncio.wait_for(agent.socket.wait_closed(), 10)
    await until(visitor.place_is_free)
