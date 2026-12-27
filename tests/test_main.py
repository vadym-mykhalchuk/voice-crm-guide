import asyncio
import json

import pytest
from fastapi.testclient import TestClient
from playwright.async_api import Error as PlaywrightError
from starlette.websockets import WebSocketDisconnect
from websockets.exceptions import InvalidMessage

from app import main
from app.crm import CrmError, _plain_look

HOME = {"origin": "http://testserver"}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(main, "limits", main.Limits())
    monkeypatch.setenv("DEEPGRAM_API_KEY", "secret-for-the-test")
    return TestClient(main.app)


def test_page_does_not_contain_the_key(client):
    page = client.get("/")
    assert page.status_code == 200 and "secret-for-the-test" not in page.text
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    assert client.get("/static/index.html").status_code == 404  # there it would come without these headers


@pytest.mark.parametrize("headers", [{}, {"origin": "https://evil.example"}])
def test_other_sites_cannot_start_a_conversation(client, headers):
    with pytest.raises(WebSocketDisconnect), client.websocket_connect("/ws", headers=headers):
        pass


def test_a_full_demo_says_so(client):
    main.limits.active = main.AT_ONCE
    with client.websocket_connect("/ws", headers=HOME) as socket:
        assert "try again" in socket.receive_json()["text"]


def test_a_missing_key_is_reported_without_details(client, monkeypatch):
    monkeypatch.delenv("DEEPGRAM_API_KEY")
    with client.websocket_connect("/ws", headers=HOME) as socket:
        assert socket.receive_json() == {"type": "end", "text": "The voice service is not set up on this server."}
    assert main.limits.active == 0


def test_minutes_add_up_and_start_again_the_next_day():
    now = [86400.0 * 100]
    limits = main.Limits(clock=lambda: now[0])
    for _ in range(12):
        assert limits.refusal() is None
        with limits.session():
            now[0] += main.SESSION_SECONDS
    assert "tomorrow" in limits.refusal()
    now[0] += 86400
    assert limits.refusal() is None


def test_a_failed_conversation_frees_its_place():
    limits = main.Limits()
    with pytest.raises(RuntimeError), limits.session():
        raise RuntimeError
    assert limits.active == 0


class FakeAgent:
    """Deepgram's side: says the given messages, then nothing more."""

    def __init__(self, *messages):
        self.messages, self.sent = messages, []

    async def send(self, data):
        self.sent.append(data)

    async def __aiter__(self):
        for message in self.messages:
            await asyncio.sleep(0.001)
            yield json.dumps({"type": message})
        await asyncio.Event().wait()


class FakeSocket:
    """The page's side: sends the given messages, then nothing more."""

    def __init__(self, *messages):
        self.messages = list(messages)

    async def receive(self):
        if not self.messages:
            await asyncio.Event().wait()
        return {"type": "websocket.receive", **self.messages.pop(0)}


class FakeSession:
    async def on_message(self, message):
        pass


@pytest.mark.anyio
async def test_settings_wait_for_welcome_and_sound_waits_for_settings_applied(monkeypatch):
    monkeypatch.setattr(main, "QUIET_SECONDS", 0.05)
    listening, seen = asyncio.Event(), asyncio.Event()
    silent = FakeAgent()
    await main.answer(silent, FakeSession(), listening)
    assert silent.sent == []

    agent = FakeAgent("Welcome")
    await main.answer(agent, FakeSession(), listening)
    assert [json.loads(m)["type"] for m in agent.sent] == ["Settings"] and not listening.is_set()

    page = [{"bytes": b"sound"}, {"text": "stop"}]
    agent = FakeAgent("SettingsApplied")
    await main.hear(FakeSocket(*page), agent, listening, seen)
    assert agent.sent == []
    await main.answer(agent, FakeSession(), listening)
    await main.hear(FakeSocket(*page), agent, listening, seen)
    assert agent.sent == [b"sound"]


@pytest.mark.anyio
async def test_a_forgotten_tab_and_a_dead_connection_end_the_conversation(monkeypatch):
    monkeypatch.setattr(main, "QUIET_SECONDS", 0.05)
    monkeypatch.setattr(main, "MIC_SECONDS", 0.05)
    agent, event = FakeAgent(*["LatencyReport"] * 9999), asyncio.Event()  # Deepgram sends these all the time
    async with asyncio.timeout(2):
        assert "Nobody spoke" in await main.answer(agent, FakeSession(), event)
    assert "No sound arrived" in await main.hear(FakeSocket({"bytes": b"sound"}), agent, event, event)


@pytest.mark.anyio
async def test_an_error_from_deepgram_ends_the_conversation():
    assert "reported an error" in await main.answer(FakeAgent("Error"), FakeSession(), asyncio.Event())


@pytest.mark.anyio
async def test_a_failed_sign_in_ends_the_conversation():
    async def login():
        raise CrmError("The EspoCRM demo site did not open.")

    end = await main.watch(None, asyncio.create_task(login()), None, asyncio.Event())
    assert end == "The EspoCRM demo site did not open. Please try again in a few minutes."


class FakePlaywright:
    """Stands in for async_playwright() and for everything it opens."""

    chromium = property(lambda self: self)

    async def launch(self, **_):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        pass


def end_of_conversation(client):
    with client.websocket_connect("/ws", headers=HOME) as socket:
        end = socket.receive_json()["text"]
    assert main.limits.active == 0
    return end


def test_a_chromium_that_does_not_start_is_reported_before_deepgram_is_called(client, monkeypatch):
    class Broken(FakePlaywright):
        async def launch(self, **_):
            raise PlaywrightError("Executable doesn't exist")

    monkeypatch.setattr(main, "async_playwright", Broken)
    monkeypatch.setattr(main, "connect", None)
    assert end_of_conversation(client) == "The browser could not start. Please try again."


@pytest.mark.parametrize("error", [TimeoutError(), InvalidMessage("no answer")])
def test_a_failed_handshake_is_not_called_the_ten_minute_limit(client, monkeypatch, error):
    class NoAnswer(FakePlaywright):
        async def __aenter__(self):
            raise error

    monkeypatch.setattr(main, "async_playwright", FakePlaywright)
    monkeypatch.setattr(main, "connect", lambda *_, **__: NoAnswer())
    assert "was lost" in end_of_conversation(client)


def test_the_ten_minute_limit_is_named(client, monkeypatch):
    class Endless(FakePlaywright):
        async def __aenter__(self):
            await asyncio.sleep(5)

    monkeypatch.setattr(main, "SESSION_SECONDS", 0.05)
    monkeypatch.setattr(main, "async_playwright", FakePlaywright)
    monkeypatch.setattr(main, "connect", lambda *_, **__: Endless())
    assert "ten minute limit" in end_of_conversation(client)


@pytest.mark.anyio
async def test_the_next_frame_waits_for_the_viewer():
    class Cdp:
        acks = 0

        def on(self, _, handler):
            self.handler = handler

        async def send(self, method, _):
            self.acks += method == "Page.screencastFrameAck"

    class PageWithCdp:
        cdp = Cdp()
        context = property(lambda self: self)

        async def new_cdp_session(self, _):
            return self.cdp

    sent, seen, page = [], asyncio.Event(), PageWithCdp()

    async def to_browser(data):
        sent.append(data)

    await main.show_screen(page, to_browser, seen)
    page.cdp.handler({"data": "aGk=", "sessionId": 1})
    await asyncio.sleep(0.05)
    assert sent == [b"\x01hi"] and page.cdp.acks == 0
    seen.set()
    await asyncio.sleep(0.05)
    assert page.cdp.acks == 1


def test_a_request_cut_off_by_the_end_of_a_conversation_raises_nothing():
    class ClosedRoute:
        async def fetch(self):
            raise PlaywrightError("Request context disposed")

        abort = fetch

    asyncio.run(_plain_look(ClosedRoute()))
