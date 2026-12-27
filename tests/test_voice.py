"""The rules around the agent, without a browser and without the network."""

import asyncio
import json

import pytest

from app.crm import FIELDS, CrmError
from app.voice import TOOLS, Session

pytestmark = pytest.mark.anyio
JANE = {"first_name": "Jane", "last_name": "O'Neil", "email": "jane@example.com", "phone": ""}


class FakeCrm:
    def __init__(self):
        self.form = dict.fromkeys(FIELDS, "")
        self.saves = []
        self.next_save = None
        self.pause = None

    async def open_form(self):
        self.form = dict.fromkeys(FIELDS, "")
        return dict(self.form)

    async def read_form(self):
        return dict(self.form)

    async def set_fields(self, values, stopped):
        for name, value in values.items():
            if stopped():
                break
            self.form[name] = value
            if self.pause:
                await self.pause()
        return dict(self.form)

    async def save(self, allow_duplicate):
        self.saves.append((dict(self.form), allow_duplicate))
        if self.pause:
            await self.pause()
        if isinstance(self.next_save, Exception):
            raise self.next_save
        return self.next_save or {"saved": True, "verified": True}


class Talk:
    """Plays Deepgram's side of the conversation."""

    def __init__(self):
        self.crm, self.sent, self.shown, self.calls = FakeCrm(), [], [], 0
        ready = asyncio.get_running_loop().create_future()
        ready.set_result(None)
        self.session = Session(self.crm, ready, self._agent, self._browser)

    async def _agent(self, text):
        self.sent.append(json.loads(text))

    async def _browser(self, data):
        self.shown.append(data)

    async def says(self, role, text):
        if role == "user":
            await self.session.on_message('{"type": "UserStartedSpeaking"}')
        await self.session.on_message(json.dumps({"type": "ConversationText", "role": role, "content": text}))

    async def request(self, name, **arguments):
        self.calls += 1
        call = {"id": f"fc_{self.calls}", "name": name, "arguments": json.dumps(arguments), "client_side": True}
        await self.session.on_message(json.dumps({"type": "FunctionCallRequest", "functions": [call]}))
        return call["id"]

    async def tool(self, name, **arguments):
        call_id = await self.request(name, **arguments)
        await self.settle()
        answer = self.sent[-1]
        assert answer["type"] == "FunctionCallResponse" and answer["id"] == call_id
        return json.loads(answer["content"])

    async def settle(self):
        while self.session.tasks:
            await asyncio.gather(*self.session.tasks)


@pytest.fixture
async def talk():
    return Talk()


async def test_saves_after_read_back_and_answer(talk):
    await talk.tool("open_contact_form")
    await talk.tool("set_fields", **JANE)
    await talk.says("assistant", "I have Jane O'Neil, jane at example dot com. Shall I save it?")
    await talk.says("user", "Yes, please.")
    assert (await talk.tool("save_contact"))["saved"]
    assert talk.crm.saves == [(JANE, False)]
    # One answer is good for one save.
    assert not (await talk.tool("save_contact"))["saved"]
    assert len(talk.crm.saves) == 1


async def test_refuses_to_save_what_the_person_did_not_confirm(talk):
    await talk.tool("open_contact_form")
    await talk.tool("set_fields", **JANE)
    assert "error" in await talk.tool("save_contact")  # nothing was read back

    await talk.says("assistant", "Let me save that for you.")
    await talk.says("user", "Hm.")
    assert "error" in await talk.tool("save_contact")  # something was said, but not the name

    await talk.says("assistant", "That is Jane O'Neil. Save?")
    assert "error" in await talk.tool("save_contact")  # no answer yet
    assert talk.crm.saves == []


async def test_a_correction_needs_a_new_answer(talk):
    await talk.tool("open_contact_form")
    await talk.tool("set_fields", **JANE)
    await talk.says("assistant", "Jane O'Neil. Save?")
    await talk.says("user", "Wait, her first name is Joan.")
    assert (await talk.tool("set_fields", first_name="Joan"))["form"]["first_name"] == "Joan"
    assert "error" in await talk.tool("save_contact")
    await talk.says("assistant", "Now it is Joan O'Neil. Save?")
    await talk.says("user", "Yes.")
    assert (await talk.tool("save_contact"))["saved"]
    assert talk.crm.saves[0][0]["first_name"] == "Joan"


async def test_a_form_changed_behind_the_agent_is_not_saved(talk):
    await talk.tool("open_contact_form")
    await talk.tool("set_fields", **JANE)
    await talk.says("assistant", "Jane O'Neil. Save?")
    await talk.says("user", "Yes.")
    talk.crm.form["email"] = "other@example.com"
    result = await talk.tool("save_contact")
    assert not result["saved"] and result["form"]["email"] == "other@example.com"
    assert talk.crm.saves == []


async def test_talking_stops_the_typing_and_the_sound(talk):
    async def interrupt():
        talk.crm.pause = None
        await talk.session.on_message('{"type": "UserStartedSpeaking"}')

    await talk.tool("open_contact_form")
    talk.crm.pause = interrupt
    result = await talk.tool("set_fields", **JANE)
    assert result["form"] == {**dict.fromkeys(FIELDS, ""), "first_name": "Jane"}
    assert result["interrupted_before"] == ["last_name", "email"]
    assert '{"type": "interrupt"}' in talk.shown


async def test_a_cancelled_save_is_finished_and_reported(talk):
    async def cancel():
        talk.crm.pause = None
        await talk.session.on_message('{"type": "UserStartedSpeaking"}')
        await talk.session.on_message(json.dumps({"type": "FunctionCallCancelled", "functions": [{"id": f"fc_{talk.calls}"}]}))

    await talk.tool("open_contact_form")
    await talk.tool("set_fields", **JANE)
    await talk.says("assistant", "Jane O'Neil. Save?")
    await talk.says("user", "Yes.")
    talk.crm.pause = cancel
    await talk.request("save_contact")
    await talk.settle()
    assert talk.sent[-1]["type"] == "UpdatePrompt" and '"saved": true' in talk.sent[-1]["prompt"]
    assert (await talk.tool("get_action_log"))["actions"][-1]["action"] == "save_contact"


async def test_a_call_cancelled_before_it_starts_does_nothing(talk):
    release = asyncio.Event()
    await talk.tool("open_contact_form")
    talk.crm.pause = release.wait
    await talk.request("set_fields", first_name="Jane")
    waiting = await talk.request("set_fields", last_name="Wrong")
    await talk.session.on_message(json.dumps({"type": "FunctionCallCancelled", "functions": [{"id": waiting}]}))
    release.set()
    await talk.settle()
    assert talk.crm.form["last_name"] == ""


async def test_duplicate_needs_a_report_and_another_answer(talk):
    await talk.tool("open_contact_form")
    await talk.tool("set_fields", **JANE)
    await talk.says("assistant", "Jane O'Neil. Save?")
    await talk.says("user", "Yes.")
    talk.crm.next_save = {"saved": False, "possible_duplicates": ["Jane O'Neil"]}
    assert not (await talk.tool("save_contact", create_duplicate=True))["saved"]
    assert talk.crm.saves[-1][1] is False  # the model cannot skip the warning
    await talk.says("assistant", "There is already a Jane O'Neil. Create another one?")
    await talk.says("user", "Yes, create it.")
    talk.crm.next_save = None
    assert (await talk.tool("save_contact", create_duplicate=True))["saved"]
    assert talk.crm.saves[-1][1] is True


async def test_failures_reach_the_agent_and_one_answer_is_not_reused(talk):
    await talk.tool("open_contact_form")
    await talk.tool("set_fields", **JANE)
    await talk.says("assistant", "Jane O'Neil. Save?")
    await talk.says("user", "Yes.")
    talk.crm.next_save = CrmError("EspoCRM did not confirm the save.")
    assert await talk.tool("save_contact") == {"error": "EspoCRM did not confirm the save."}
    talk.crm.next_save = None
    assert "error" in await talk.tool("save_contact")
    assert await talk.tool("set_fields", nickname="JJ") == {"error": "No known field was given."}
    assert "error" in await talk.tool("delete_everything")


def test_only_save_waits_for_the_end_of_the_turn():
    assert [t["name"] for t in TOOLS if t.get("defer_until_eot")] == ["save_contact"]
