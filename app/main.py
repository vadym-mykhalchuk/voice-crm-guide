"""The web server: one page, one WebSocket per conversation, and the limits that protect the voice credit."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import os
import time
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page, async_playwright
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import InvalidStatus, WebSocketException

from app.crm import BASE, PHONE, WIDE, Crm, CrmError
from app.voice import URL, Session, settings

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
log = logging.getLogger("web")

SESSION_SECONDS = 10 * 60
QUIET_SECONDS = 2 * 60  # a forgotten tab must not use up the ten minutes
MIC_SECONDS = 15  # the page sends sound all the time, also when nobody speaks
CHROMIUM = [
    "--disable-dev-shm-usage",
    # The route filter in crm.py does not see redirects and WebSockets; this makes every other host unreachable.
    f"--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE {urlsplit(BASE).hostname}",
]
AT_ONCE = int(os.environ.get("MAX_SESSIONS", "2"))
SECONDS_PER_DAY = 120 * 60
STATIC = Path(__file__).parent / "static"
Send = Callable[[str | bytes], Awaitable[None]]

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory=STATIC))


class Limits:
    # shortcut: counted in memory, so a restart starts the day again; keep it in a store if there is ever real traffic
    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self.clock, self.active, self.day, self.used = clock, 0, 0, 0.0

    def refusal(self) -> str | None:
        today = int(self.clock() // 86400)
        if today != self.day:
            self.day, self.used = today, 0.0
        if self.used >= SECONDS_PER_DAY:
            return "The demo has used up its voice minutes for today. Please come back tomorrow."
        if self.active >= AT_ONCE:
            return "Other people are using the demo right now. Please try again in a few minutes."
        return None

    @contextlib.contextmanager
    def session(self) -> Iterator[None]:
        started = self.clock()
        self.active += 1
        try:
            yield
        finally:
            self.active -= 1
            self.used += self.clock() - started


limits = Limits()


@app.get("/")
async def page() -> FileResponse:
    return FileResponse(
        STATIC.parent / "index.html",  # not in static, which is served without these headers
        headers={
            "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'",
            "Permissions-Policy": "microphone=(self)",
            "Cache-Control": "no-cache",
        },
    )


@app.get("/healthz")
async def healthz() -> dict:
    return {"ok": True, "active": limits.active}


@app.websocket("/ws")
async def talk(socket: WebSocket) -> None:
    # Browsers always send Origin; another site must not be able to spend this demo's minutes.
    if urlsplit(socket.headers.get("origin", "")).netloc != socket.headers.get("host"):
        await socket.close(1008)
        return
    await socket.accept()
    end = limits.refusal()
    if end is None:
        with limits.session():
            end = await converse(socket)
    with contextlib.suppress(RuntimeError, WebSocketDisconnect):
        await socket.send_text(json.dumps({"type": "end", "text": end}))
        await socket.close()


async def converse(socket: WebSocket) -> str:
    """Run one conversation; returns why it ended, in words for the page."""

    async def to_browser(data: str | bytes) -> None:
        # The browser may leave at any moment; hear() below notices and ends the session.
        with contextlib.suppress(RuntimeError, WebSocketDisconnect):
            await (socket.send_text(data) if isinstance(data, str) else socket.send_bytes(data))

    key = os.environ.get("DEEPGRAM_API_KEY")
    if not key:
        log.error("DEEPGRAM_API_KEY is not set")
        return "The voice service is not set up on this server."
    try:
        async with (
            asyncio.timeout(SESSION_SECONDS) as limit,
            async_playwright() as playwright,
            await playwright.chromium.launch(args=CHROMIUM) as browser,
            connect(URL, additional_headers={"Authorization": f"Token {key}"}, max_size=None) as agent,
        ):
            crm = await Crm.open(browser, PHONE if socket.query_params.get("view") == "phone" else WIDE)
            ready = asyncio.create_task(crm.login())
            session = Session(crm, ready, agent.send, to_browser)
            listening, seen = asyncio.Event(), asyncio.Event()
            sides = [
                asyncio.create_task(hear(socket, agent, listening, seen)),
                asyncio.create_task(answer(agent, session, listening)),
                asyncio.create_task(watch(crm.page, ready, to_browser, seen)),
            ]
            try:
                done, _ = await asyncio.wait(sides, return_when=asyncio.FIRST_COMPLETED)
                return done.pop().result()
            finally:
                for task in [*sides, ready, *session.tasks]:
                    task.cancel()
                await asyncio.gather(*sides, ready, *session.tasks, return_exceptions=True)
    except InvalidStatus as error:
        log.error("deepgram refused the connection: HTTP %s %s", error.response.status_code, (error.response.body or b"")[:300])
        return "The voice service refused the connection."
    except PlaywrightError as error:
        log.error("chromium failed: %s", str(error).partition("\n")[0])
        return "The browser could not start. Please try again."
    except (OSError, WebSocketException) as error:
        if limit.expired():
            return "The ten minute limit for one conversation is over. You can start a new one."
        log.error("connection to deepgram failed: %s", type(error).__name__)
        return "The connection to the voice service was lost. Please start again."


async def hear(socket: WebSocket, agent: ClientConnection, listening: asyncio.Event, seen: asyncio.Event) -> str:
    """Microphone to Deepgram, until the person leaves or the page falls silent without saying goodbye."""
    while True:
        try:
            async with asyncio.timeout(MIC_SECONDS):
                message = await socket.receive()
        except TimeoutError:
            return "No sound arrived from your microphone for a while, so the conversation ended. Please start again."
        if message["type"] == "websocket.disconnect":
            return "The person left."
        if message.get("bytes") and listening.is_set():
            await agent.send(message["bytes"])
        elif message.get("text") == "seen":
            seen.set()
        elif message.get("text") == "stop":
            return "The conversation is over."


async def answer(agent: ClientConnection, session: Session, listening: asyncio.Event) -> str:
    """Deepgram to the session. Its order is fixed: Welcome, our Settings, SettingsApplied, and only then sound."""
    now = asyncio.get_running_loop().time
    try:
        async with asyncio.timeout(QUIET_SECONDS) as quiet:
            async for message in agent:
                await session.on_message(message)
                kind = json.loads(message).get("type") if isinstance(message, str) else "sound"
                if kind != "LatencyReport":  # these keep coming while nobody speaks
                    quiet.reschedule(now() + QUIET_SECONDS)
                if kind == "Welcome":
                    log.info("deepgram request %s", json.loads(message).get("request_id"))
                    await agent.send(json.dumps(settings()))
                elif kind == "SettingsApplied":
                    listening.set()
                elif kind == "Error":
                    return "The voice service reported an error. Please start again."
    except TimeoutError:
        return "Nobody spoke for two minutes, so the conversation ended. You can start a new one."
    return "The voice service ended the conversation."


async def watch(page: Page, ready: asyncio.Task[None], to_browser: Send, seen: asyncio.Event) -> str:
    """Show EspoCRM once it is signed in, and end the conversation when there is no EspoCRM to work in."""
    try:
        await ready
        await show_screen(page, to_browser, seen)
        await page.wait_for_event("crash", timeout=0)
    except CrmError as error:
        return f"{error} Please try again in a few minutes."
    except PlaywrightError as error:
        log.error("chromium stopped: %s", str(error).partition("\n")[0])
    return "The browser stopped working. Please start again."


async def show_screen(page: Page, to_browser: Send, seen: asyncio.Event) -> None:
    """Send the page as JPEG frames. The next one waits until the viewer has this one, because frames queued on a slow
    connection would delay the voice behind them."""
    cdp = await page.context.new_cdp_session(page)
    running: set[asyncio.Task] = set()

    async def forward(frame: dict) -> None:
        seen.clear()
        await to_browser(b"\x01" + base64.b64decode(frame["data"]))
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(1):
                await seen.wait()
        # The session can end while a frame is on its way.
        with contextlib.suppress(Exception):
            await cdp.send("Page.screencastFrameAck", {"sessionId": frame["sessionId"]})

    def on_frame(frame: dict) -> None:
        task = asyncio.create_task(forward(frame))
        running.add(task)
        task.add_done_callback(running.discard)

    cdp.on("Page.screencastFrame", on_frame)
    await cdp.send("Page.startScreencast", {"format": "jpeg", "quality": 70})
