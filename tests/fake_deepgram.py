"""A stand-in for Deepgram's Voice Agent, so that the whole product can be tested without a key.

The test decides what the person says and what the model does; this module puts it into Deepgram's messages, in the
order that its documentation describes: https://developers.deepgram.com/docs/voice-agent-message-flow
"""

from __future__ import annotations

import asyncio
import json
import math
from array import array

from websockets.asyncio.server import ServerConnection

WAIT = 40  # seconds for one tool call; the first one includes the login to EspoCRM
CHUNK = 4800  # bytes, 0.1 seconds of sound


class Conversation:
    """One connection, seen from the agent: it says things, hears things and calls the app's tools."""

    def __init__(self, socket: ServerConnection) -> None:
        self.socket = socket
        self.settings: dict = {}
        self.ready = asyncio.Event()
        self.loudest = 0  # the loudest microphone sample so far
        self.calls_made = 0
        self.waiting: dict[str, asyncio.Future[dict]] = {}
        self.cancelled: list[str] = []
        self.answered_after_cancel: list[str] = []
        self.facts: asyncio.Queue[str] = asyncio.Queue()  # texts that the app added to the prompt

    async def listen(self) -> None:
        """Read what the app sends until it hangs up."""
        await self.send("Welcome", request_id="fake")
        async for message in self.socket:
            if isinstance(message, bytes):
                assert self.settings, "sound arrived before Settings"
                self.loudest = max(self.loudest, *map(abs, array("h", message)))
                continue
            data = json.loads(message)
            if data["type"] == "Settings":
                self.settings = data
                await self.send("SettingsApplied")
                await self.says(data["agent"]["greeting"], seconds=0.5)
                self.ready.set()
            elif data["type"] == "FunctionCallResponse":
                if data["id"] in self.cancelled:
                    self.answered_after_cancel.append(data["name"])
                else:
                    self.waiting[data["id"]].set_result(json.loads(data["content"]))
            elif data["type"] == "UpdatePrompt":
                self.facts.put_nowait(data["prompt"])
                await self.send("PromptUpdated")
            elif data["type"] == "InjectAgentMessage":
                await self.says(data["message"])

    async def send(self, kind: str, **fields) -> None:
        await self.socket.send(json.dumps({"type": kind, **fields}))

    async def says(self, text: str, seconds: float = 0.2) -> None:
        """Text first, then a tone instead of a voice. Like the real service it sends faster than it can be played."""
        await self.send("ConversationText", role="assistant", content=text)
        if self.settings.get("flags", {}).get("experimental"):
            await self.send("AgentStartedSpeaking", total_latency=0.0, tts_latency=0.0, ttt_latency=0.0)
        rate = self.settings["audio"]["output"]["sample_rate"]
        tone = array("h", (int(3000 * math.sin(i / 8)) for i in range(int(rate * seconds)))).tobytes()
        for start in range(0, len(tone), CHUNK):
            await self.socket.send(tone[start : start + CHUNK])
        await self.send("AgentAudioDone")

    async def hears(self, text: str) -> None:
        await self.send("UserStartedSpeaking")
        await self.send("ConversationText", role="user", content=text)

    async def calls(self, name: str, **arguments) -> dict:
        """Call one of the app's tools and return its answer."""
        return await self.answer(await self.request(name, **arguments))

    async def request(self, name: str, **arguments) -> str:
        self.calls_made += 1
        call = {"id": f"fc_{self.calls_made}", "name": name, "arguments": json.dumps(arguments), "client_side": True}
        self.waiting[call["id"]] = asyncio.get_running_loop().create_future()
        await self.send("FunctionCallRequest", functions=[call])
        return call["id"]

    async def answer(self, call_id: str) -> dict:
        return await asyncio.wait_for(self.waiting[call_id], WAIT)

    async def is_interrupted(self, call_id: str, name: str) -> str:
        """The person talks over a running call: Deepgram gives the call up. Returns what the app reports about it."""
        self.cancelled.append(call_id)
        await self.send("UserStartedSpeaking")
        await self.send("FunctionCallCancelled", functions=[{"id": call_id, "name": name}])
        return await asyncio.wait_for(self.facts.get(), WAIT)


class FakeDeepgram:
    """The connection handler. Conversations queue up here in the order in which they were started."""

    def __init__(self) -> None:
        self.conversations: asyncio.Queue[Conversation] = asyncio.Queue()

    async def __call__(self, socket: ServerConnection) -> None:
        conversation = Conversation(socket)
        self.conversations.put_nowait(conversation)
        await conversation.listen()
