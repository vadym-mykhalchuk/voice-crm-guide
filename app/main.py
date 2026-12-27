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
from playwright.async_api import Page, async_playwright
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from app.crm import HEIGHT, WIDTH, Crm
from app.voice import URL, Session, settings

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
log = logging.getLogger("web")

SESSION_SECONDS = 10 * 60
AT_ONCE = int(os.environ.get("MAX_SESSIONS", "2"))
SECONDS_PER_DAY = 120 * 60
STATIC = Path(__file__).parent / "static"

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
        STATIC / "index.html",
        headers={
            "Content-Security-Policy": "default-src 'self'; script-src 'self' blob:; "
            "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'",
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
        # The browser may leave at any moment; listen() below notices and ends the session.
        with contextlib.suppress(RuntimeError, WebSocketDisconnect):
            await (socket.send_text(data) if isinstance(data, str) else socket.send_bytes(data))

    key = os.environ.get("DEEPGRAM_API_KEY")
    if not key:
        log.error("DEEPGRAM_API_KEY is not set")
        return "The voice service is not set up on this server."
    try:
        async with (
            asyncio.timeout(SESSION_SECONDS),
            async_playwright() as playwright,
            connect(URL, additional_headers={"Authorization": f"Token {key}"}, max_size=None) as agent,
        ):
            browser = await playwright.chromium.launch(args=["--disable-dev-shm-usage"])
            crm = await Crm.open(browser)
            await show_screen(crm.page, to_browser)
            ready = asyncio.create_task(crm.login())
            await agent.send(json.dumps(settings()))
            session = Session(crm, ready, agent.send, to_browser)
            sides = [asyncio.create_task(hear(socket, agent)), asyncio.create_task(answer(agent, session))]
            try:
                done, _ = await asyncio.wait(sides, return_when=asyncio.FIRST_COMPLETED)
                return done.pop().result()
            finally:
                for task in [*sides, ready, *session.tasks]:
                    task.cancel()
                await asyncio.gather(*sides, ready, *session.tasks, return_exceptions=True)
                await browser.close()
    except TimeoutError:
        return "The ten minute limit for one conversation is over. You can start a new one."
    except InvalidStatus as error:
        log.error("deepgram refused the connection: HTTP %s", error.response.status_code)
        return "The voice service refused the connection."
    except (OSError, ConnectionClosed) as error:
        log.error("connection to deepgram failed: %s", type(error).__name__)
        return "The connection to the voice service was lost. Please start again."


async def hear(socket: WebSocket, agent: ClientConnection) -> str:
    """Microphone to Deepgram, until the person leaves."""
    while True:
        message = await socket.receive()
        if message["type"] == "websocket.disconnect":
            return "The person left."
        if message.get("bytes"):
            await agent.send(message["bytes"])
        elif message.get("text") == "stop":
            return "The conversation is over."


async def answer(agent: ClientConnection, session: Session) -> str:
    """Deepgram to the session, until Deepgram closes."""
    async for message in agent:
        await session.on_message(message)
    return "The voice service ended the conversation."


async def show_screen(page: Page, to_browser: Callable[[bytes], Awaitable[None]]) -> None:
    """Send the page as JPEG frames. Each frame is acknowledged after it was sent, so a slow viewer gets fewer frames."""
    cdp = await page.context.new_cdp_session(page)
    running: set[asyncio.Task] = set()

    async def forward(frame: dict) -> None:
        await to_browser(b"\x01" + base64.b64decode(frame["data"]))
        # The session can end while a frame is on its way.
        with contextlib.suppress(Exception):
            await cdp.send("Page.screencastFrameAck", {"sessionId": frame["sessionId"]})

    def on_frame(frame: dict) -> None:
        task = asyncio.create_task(forward(frame))
        running.add(task)
        task.add_done_callback(running.discard)

    cdp.on("Page.screencastFrame", on_frame)
    await cdp.send("Page.startScreencast", {"format": "jpeg", "quality": 70, "maxWidth": WIDTH, "maxHeight": HEIGHT})
