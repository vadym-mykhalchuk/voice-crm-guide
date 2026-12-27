"""One voice session: relays audio between the visitor and Deepgram and runs the agent's tools."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from collections.abc import Awaitable, Callable

from playwright.async_api import Error as PlaywrightError

from app.crm import FIELDS, Crm, CrmError

log = logging.getLogger("voice")

URL = "wss://agent.deepgram.com/v1/agent/converse"
MIC_RATE, VOICE_RATE = 16000, 24000

PROMPT = """You are a voice guide for EspoCRM, a customer relationship management system.
The person hears you and watches a live view of your browser. You do the clicking and typing; they only talk.
You help with one task: creating a contact. You can also correct the contact saved in this conversation.

How to work:
- Say in a few words what you are about to do on the screen, then call the tool.
- Open the contact form at the start of the task. Then ask for the name, and after that for the email and phone number.
  Only the last name is required. Put values into the form as soon as you hear them, do not wait for all of them.
- Convert spoken values to written ones: "jane at example dot com" is jane@example.com. If you are not sure how a name
  or an email is spelled, ask the person to spell it. Never invent or complete a value.
- When everything is entered, read back the values that the tool reported from the form, always with the full name,
  and ask whether to save. Call save_contact only after the person clearly agrees.
- If the person corrects something, change only that field, say the new value and ask again whether to save.
- If they ask a question halfway, answer it briefly and go back to where you were.
- If a request is unclear or two values conflict, ask one short question instead of guessing.
- Say that a contact is saved only when save_contact returned saved and verified. If it returned a problem,
  a mismatch or a possible duplicate, say exactly that and ask what to do.
- When asked what you did, call get_action_log and answer from it, including mistakes and interrupted steps.
- For any other task, say that this demo only creates contacts.

What the form means: Account is the company the contact works for. Assigned User is the colleague responsible for the
contact. Teams decide who can see it. You do not fill these three; the person may ask about them.

Speak like a calm colleague: one or two short sentences at a time, one question at a time, plain words, no lists,
no markdown, no symbols. This is a public demo, so if someone offers clearly private data, suggest a made-up example."""

GREETING = (
    "Hi! I can create a contact in EspoCRM with you. You will see every step on the screen, "
    "and you can interrupt me at any time. Shall we start?"
)

_FIELD_HELP = {
    "first_name": "First name",
    "last_name": "Last name",
    "email": "Email address in written form",
    "phone": "Phone number with the country code if it was given",
}
TOOLS = [
    {
        "name": "open_contact_form",
        "description": "Open an empty Create Contact form. Discards anything typed into the current form.",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "set_fields",
        "description": "Type one or more values into the open contact form, or correct them. Send only the fields that "
        "change; an empty string clears a field. Returns what the form shows afterwards.",
        "parameters": {
            "type": "object",
            "properties": {name: {"type": "string", "description": text} for name, text in _FIELD_HELP.items()},
        },
    },
    {
        "name": "read_form",
        "description": "Read the values the contact form shows right now.",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "save_contact",
        "description": "Press Save, reopen the saved record and compare it with the form. Only after the values were "
        "read back and the person agreed.",
        "parameters": {
            "type": "object",
            "properties": {
                "create_duplicate": {
                    "type": "boolean",
                    "description": "True only if EspoCRM reported a possible duplicate and the person still wants a new contact.",
                }
            },
        },
        # A turn can resume after a short pause. Saving must wait until the person has really finished.
        "defer_until_eot": True,
    },
    {
        "name": "edit_saved_contact",
        "description": "Open the contact saved in this conversation for a correction.",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "get_action_log",
        "description": "Everything done in the browser so far, in order, with results.",
        "parameters": {"type": "object", "properties": {}},
    },
]


def settings() -> dict:
    provider, model = os.environ.get("THINK_MODEL", "google/gemini-3.8-flash").split("/", 1)
    return {
        "type": "Settings",
        "mip_opt_out": True,
        "audio": {
            "input": {"encoding": "linear16", "sample_rate": MIC_RATE},
            "output": {"encoding": "linear16", "sample_rate": VOICE_RATE, "container": "none"},
        },
        "agent": {
            "greeting": GREETING,
            "listen": {"provider": {"type": "deepgram", "version": "v2", "model": "flux-general-en", "keyterms": ["EspoCRM"]}},
            "think": {"provider": {"type": provider, "model": model}, "prompt": PROMPT, "functions": TOOLS},
            "speak": {"provider": {"type": "deepgram", "version": "v2", "model": "flux-kit-en"}},
        },
    }


def _letters(text: str) -> str:
    return re.sub(r"[\W_]", "", text).casefold()


class Session:
    """Runs the agent's tool calls on one page and decides when Save is allowed.

    The model asks for a save, but it does not get to decide that the person agreed. The server checks the order of
    events itself: the form was read, its values were spoken, and then the person said something.
    """

    def __init__(
        self,
        crm: Crm,
        ready: Awaitable[None],
        to_agent: Callable[[str], Awaitable[None]],
        to_browser: Callable[[str | bytes], Awaitable[None]],
    ) -> None:
        self.crm, self.ready, self.to_agent, self.to_browser = crm, ready, to_agent, to_browser
        self.actions: list[dict] = []
        self.started = time.monotonic()
        self.turn = 0  # grows every time the person starts talking
        self.cancelled: set[str] = set()
        self.one_at_a_time = asyncio.Lock()
        self.tasks: set[asyncio.Task] = set()
        self.duplicate_reported = False
        self._form_changed(None)

    def _form_changed(self, form: dict[str, str] | None) -> None:
        self.form, self.spoken, self.answered = form, "", False

    @property
    def _read_out(self) -> bool:
        return self.form is not None and bool(self.spoken) and _letters(self.form["last_name"]) in _letters(self.spoken)

    async def on_message(self, raw: str | bytes) -> None:
        """One message from Deepgram."""
        if isinstance(raw, bytes):
            await self.to_browser(b"\x00" + raw)
            return
        message = json.loads(raw)
        kind = message.get("type")
        if kind == "UserStartedSpeaking":
            self.turn += 1
            self.answered = self.answered or self._read_out
            await self._event("interrupt")
        elif kind == "ConversationText":
            if message["role"] == "assistant":
                self.spoken += " " + message["content"]
            else:
                self.answered = self.answered or self._read_out
            await self._event("text", role=message["role"], content=message["content"])
        elif kind == "FunctionCallRequest":
            for call in message["functions"]:
                task = asyncio.create_task(self._run(call, self.turn))
                self.tasks.add(task)
                task.add_done_callback(self.tasks.discard)
        elif kind == "FunctionCallCancelled":
            self.cancelled.update(f["id"] for f in message["functions"])
        elif kind == "Error":
            log.error("deepgram error %s: %s", message.get("code"), message.get("description"))
            await self._event("error", text="The voice service reported an error. Please start again.")
        elif kind == "Warning":
            log.warning("deepgram warning %s: %s", message.get("code"), message.get("description"))

    async def _event(self, kind: str, **data) -> None:
        await self.to_browser(json.dumps({"type": kind, **data}))

    async def _run(self, call: dict, turn: int) -> None:
        name, call_id = call["name"], call["id"]
        async with self.one_at_a_time:
            if call_id in self.cancelled:
                return
            arguments = {}
            await self._event("busy", on=True)
            try:
                await self.ready
                arguments = json.loads(call.get("arguments") or "{}")
                result = await self._tool(name, arguments, lambda: self.turn != turn or call_id in self.cancelled)
            except CrmError as error:
                result = {"error": str(error)}
            except (ValueError, TypeError, AttributeError):
                result = {"error": "Those arguments were not valid."}
            except PlaywrightError as error:
                log.warning("%s failed: %s", name, error)
                result = {"error": "The page did not react as expected. Read the form before going on."}
            if name != "get_action_log":
                entry = {
                    "at_second": round(time.monotonic() - self.started),
                    "action": name,
                    "arguments": arguments,
                    "result": result,
                }
                self.actions.append(entry)
                await self._event("action", **entry)
            await self._event("busy", on=False)
        content = json.dumps(result, ensure_ascii=False)
        if call_id in self.cancelled:
            # Deepgram drops late answers to a cancelled call, but the page did change and the agent has to know.
            await self.to_agent(
                json.dumps(
                    {"type": "UpdatePrompt", "prompt": f"\nFact: {name} was interrupted by the person and ended with {content}"}
                )
            )
        else:
            await self.to_agent(json.dumps({"type": "FunctionCallResponse", "id": call_id, "name": name, "content": content}))

    async def _tool(self, name: str, arguments: dict, stopped: Callable[[], bool]) -> dict:
        if name == "get_action_log":
            return {"actions": self.actions}
        if name == "open_contact_form":
            self._form_changed(None)
            self._form_changed(await self.crm.open_form())
            self.duplicate_reported = False
            return {"form": self.form}
        if name == "edit_saved_contact":
            self._form_changed(None)
            self._form_changed(await self.crm.edit_saved())
            return {"form": self.form}
        if name == "read_form":
            self._form_changed(await self.crm.read_form())
            return {"form": self.form}
        if name == "set_fields":
            values = {k: str(v).strip() for k, v in arguments.items() if k in FIELDS and v is not None}
            if not values:
                return {"error": "No known field was given."}
            self._form_changed(None)
            self._form_changed(await self.crm.set_fields(values, stopped))
            left = [k for k, v in values.items() if v and not self.form[k]] if stopped() else []
            return {"form": self.form, **({"interrupted_before": left} if left else {})}
        if name == "save_contact":
            return await self._save(bool(arguments.get("create_duplicate")))
        return {"error": f"There is no tool called {name}."}

    async def _save(self, create_duplicate: bool) -> dict:
        shown = await self.crm.read_form()
        if shown != self.form or not self.answered:
            self._form_changed(shown)
            return {
                "saved": False,
                "form": shown,
                "error": "Not saved: the person has not confirmed these exact values. Read them aloud and ask.",
            }
        # One answer allows one attempt, also when the attempt fails halfway.
        self._form_changed(None)
        result = await self.crm.save(allow_duplicate=create_duplicate and self.duplicate_reported)
        self.duplicate_reported = "possible_duplicates" in result
        if not result["saved"]:
            self._form_changed(shown)
        return result
