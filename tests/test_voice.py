"""The rules around the agent, without a browser and without the network."""

import asyncio
import json

import pytest

from app.crm import FIELDS, CrmError
from app.voice import VOICE_RATE, Session, settings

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

    async def edit_saved(self):
        self.form = dict(self.saves[-1][0])
        return dict(self.form)

    async def read_form(self):
        if self.form is None:
            raise CrmError("The contact form is not open.")
        return dict(self.form)

    async def set_fields(self, values, stopped):
        await self.read_form()
        for name, value in values.items():
            if stopped():
                break
            self.form[name] = value
            if self.pause:
                await self.pause()
        return dict(self.form)

    async def save(self, allow_duplicate, stopped):
        if stopped():
            raise CrmError("The person started talking, so Save was not pressed.")
        self.saves.append((dict(self.form), allow_duplicate))
        if self.pause:
            await self.pause()
        if isinstance(self.next_save, Exception):
            raise self.next_save
        if self.next_save:
            return self.next_save
        self.form = None
        return {"saved": True, "verified": True}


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

    async def starts(self):
        await self.session.on_message('{"type": "UserStartedSpeaking"}')

    async def text(self, role, text):
        await self.session.on_message(json.dumps({"type": "ConversationText", "role": role, "content": text}))

    async def says(self, role, text, seconds=0.1):
        """The agent's sound arrives at once, so what the person says next comes that many seconds before its end."""
        if role == "user":
            await self.starts()
        await self.text(role, text)
        if role == "assistant":
            await self.session.on_message(bytes(int(seconds * 2 * VOICE_RATE)))

    async def cancel(self, call_id):
        await self.session.on_message(json.dumps({"type": "FunctionCallCancelled", "functions": [{"id": call_id}]}))

    async def fill(self, **changes):
        await self.tool("open_contact_form")
        await self.tool("set_fields", **{**JANE, **changes})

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
    await talk.fill()
    await talk.says("assistant", "I have Jane O'Neil, jane at example dot com. Shall I save it?")
    await talk.says("user", "Yes, please.")
    assert (await talk.tool("save_contact"))["saved"]
    assert talk.crm.saves == [(JANE, False)]


async def test_refuses_to_save_what_the_person_did_not_confirm(talk):
    await talk.fill()
    assert "error" in await talk.tool("save_contact")  # nothing was read back

    await talk.says("assistant", "Let me save that for you.")
    await talk.says("user", "Hm.")
    assert "error" in await talk.tool("save_contact")  # something was said, but not the name

    await talk.says("assistant", "That is Jane O'Neil. Save?")
    assert "error" in await talk.tool("save_contact")  # no answer yet
    assert talk.crm.saves == []


async def test_a_correction_needs_a_new_answer(talk):
    await talk.fill()
    await talk.says("assistant", "Jane O'Neil. Save?")
    await talk.says("user", "Wait, her first name is Joan.")
    assert (await talk.tool("set_fields", first_name="Joan"))["form"]["first_name"] == "Joan"
    assert "error" in await talk.tool("save_contact")
    await talk.says("assistant", "Now it is Joan O'Neil. Save?")
    await talk.says("user", "Yes.")
    assert (await talk.tool("save_contact"))["saved"]
    assert talk.crm.saves[0][0]["first_name"] == "Joan"


async def test_a_form_changed_behind_the_agent_is_not_saved(talk):
    await talk.fill()
    await talk.says("assistant", "Jane O'Neil. Save?")
    await talk.says("user", "Yes.")
    talk.crm.form["email"] = "other@example.com"
    result = await talk.tool("save_contact")
    assert not result["saved"] and result["form"]["email"] == "other@example.com"
    assert talk.crm.saves == []


async def test_talking_stops_the_typing_and_the_sound(talk):
    async def interrupt():
        talk.crm.pause = None
        await talk.starts()

    await talk.tool("open_contact_form")
    talk.crm.pause = interrupt
    result = await talk.tool("set_fields", **JANE)
    assert result["form"] == {**dict.fromkeys(FIELDS, ""), "first_name": "Jane"}
    assert result["interrupted_before"] == ["last_name", "email"]
    assert '{"type": "interrupt"}' in talk.shown


async def test_a_cancelled_save_is_finished_and_reported(talk):
    async def cancel():
        talk.crm.pause = None
        await talk.starts()
        await talk.cancel(f"fc_{talk.calls}")

    await talk.fill()
    await talk.says("assistant", "Jane O'Neil. Save?")
    await talk.says("user", "Yes.")
    talk.crm.pause = cancel
    await talk.request("save_contact")
    await talk.settle()
    fact, news = talk.sent[-2:]
    assert fact["type"] == "UpdatePrompt" and '"saved": true' in fact["prompt"]
    assert news["type"] == "InjectAgentMessage" and "was saved" in news["message"]  # without it the person hears nothing
    assert (await talk.tool("get_action_log"))["actions"][-1]["action"] == "save_contact"


async def test_a_call_cancelled_before_it_starts_does_nothing(talk):
    release = asyncio.Event()
    await talk.tool("open_contact_form")
    talk.crm.pause = release.wait
    await talk.request("set_fields", first_name="Jane")
    waiting = await talk.request("set_fields", last_name="Wrong")
    await talk.cancel(waiting)
    release.set()
    await talk.settle()
    assert talk.crm.form["last_name"] == ""


async def test_duplicate_needs_a_report_and_another_answer(talk):
    await talk.fill()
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
    await talk.fill()
    await talk.says("assistant", "Jane O'Neil. Save?")
    await talk.says("user", "Yes.")
    talk.crm.next_save = CrmError("EspoCRM did not confirm the save.")
    assert await talk.tool("save_contact") == {"error": "EspoCRM did not confirm the save."}
    talk.crm.next_save = None
    assert "error" in await talk.tool("save_contact")
    assert await talk.tool("set_fields", nickname="JJ") == {"error": "No known field was given."}
    assert "error" in await talk.tool("delete_everything")


def test_settings_follow_the_chosen_model_and_every_tool_waits_for_the_end_of_the_turn(monkeypatch):
    monkeypatch.setenv("THINK_MODEL", "groq/openai/gpt-oss-20b")
    first, fallback = settings()["agent"]["think"]
    assert first["provider"] == {"type": "groq", "model": "openai/gpt-oss-20b"}
    assert first["functions"] == fallback["functions"] and all(tool["defer_until_eot"] for tool in first["functions"])


@pytest.mark.parametrize(
    ("last_name", "said", "saved"),
    [
        ("Smith", "Jane, S, M, I, T, H.", True),
        ("O'Neil", "Jane O Neil.", True),
        ("Ma", "Your email is in the form.", False),
        ("Li", "I will click the button.", False),
    ],
)
async def test_the_name_must_be_said_as_a_name(talk, last_name, said, saved):
    await talk.fill(last_name=last_name)
    await talk.says("assistant", said + " Shall I save it?")
    await talk.says("user", "Yes.")
    assert (await talk.tool("save_contact"))["saved"] is saved


async def test_a_sound_during_the_read_back_is_not_an_answer(talk):
    await talk.fill()
    await talk.says("assistant", "I have Jane O'Neil, jane at example dot com. Shall I save it?", seconds=6)
    await talk.says("user", "Mm-hm.")
    assert not (await talk.tool("save_contact"))["saved"]
    await talk.says("user", "Yes.")
    assert not (await talk.tool("save_contact"))["saved"]  # the values were still never heard
    await talk.says("assistant", "I have Jane O'Neil, jane at example dot com. Shall I save it?")
    await talk.says("user", "Yes.")
    assert (await talk.tool("save_contact"))["saved"]


async def test_a_read_back_prepared_while_the_person_still_talks_is_not_heard(talk):
    await talk.fill()
    await talk.starts()
    await talk.text("assistant", "I have Jane O'Neil. Shall I save it?")  # no sound: the turn is not confirmed
    await talk.text("user", "That is her name")
    assert not (await talk.tool("save_contact"))["saved"]
    await talk.says("user", "and she works in Boston.")
    assert not (await talk.tool("save_contact"))["saved"]


async def test_an_answer_to_another_question_does_not_allow_save(talk):
    await talk.fill()
    await talk.says("assistant", "Got it, Jane O'Neil. What is the phone number?")
    await talk.says("user", "What is a team?")
    assert not (await talk.tool("save_contact"))["saved"]


async def test_each_question_needs_its_own_answer(talk):
    await talk.fill()
    await talk.says("assistant", "I have Jane O'Neil. Shall I save it?")
    await talk.says("user", "What is a team?")
    await talk.says("assistant", "Teams decide who can see the contact. Shall I save it?")
    assert not (await talk.tool("save_contact"))["saved"]
    await talk.says("user", "Yes.")
    assert (await talk.tool("read_form"))["form"] == JANE  # looking at unchanged values takes nothing back
    assert (await talk.tool("save_contact"))["saved"]


async def test_save_may_be_requested_before_the_text_of_the_answer(talk):
    await talk.fill()
    await talk.says("assistant", "Jane O'Neil. Save?")
    await talk.starts()
    assert (await talk.tool("save_contact"))["saved"]


async def test_an_interrupted_correction_is_not_reported_as_typed(talk):
    async def interrupt():
        await talk.starts()

    await talk.fill()
    talk.crm.pause = interrupt
    result = await talk.tool("set_fields", first_name="Joan", email="joan@example.com")
    assert result["form"] == {**JANE, "first_name": "Joan"}
    assert result["interrupted_before"] == ["email"]


async def test_talking_before_save_is_pressed_stops_it(talk):
    await talk.fill()
    await talk.says("assistant", "Jane O'Neil. Save?")
    await talk.says("user", "Yes.")
    read_form = talk.crm.read_form

    async def interrupt():
        await talk.starts()
        return await read_form()

    talk.crm.read_form = interrupt
    assert "error" in await talk.tool("save_contact")
    assert talk.crm.saves == []


async def test_a_correction_during_save_goes_through_the_saved_record(talk):
    async def correct():
        talk.crm.pause = None
        await talk.starts()
        await talk.cancel(f"fc_{talk.calls}")
        await talk.request("set_fields", first_name="Joan")

    await talk.fill()
    await talk.says("assistant", "Jane O'Neil. Save?")
    await talk.says("user", "Yes.")
    talk.crm.pause = correct
    await talk.request("save_contact")
    await talk.settle()
    fact, _, answer = talk.sent[-3:]
    assert fact["type"] == "UpdatePrompt" and '"saved": true' in fact["prompt"]
    assert "not open" in answer["content"]

    await talk.tool("edit_saved_contact")
    await talk.tool("set_fields", first_name="Joan")
    assert not (await talk.tool("save_contact"))["saved"]
    await talk.says("assistant", "Now it is Joan O'Neil. Save?")
    await talk.says("user", "Yes.")
    assert (await talk.tool("save_contact"))["saved"]
    assert [form["first_name"] for form, _ in talk.crm.saves] == ["Jane", "Joan"]


async def test_a_cancel_that_crosses_the_answer_still_reports_the_result(talk):
    await talk.fill()
    await talk.cancel(f"fc_{talk.calls}")
    assert talk.sent[-1]["type"] == "UpdatePrompt" and "jane@example.com" in talk.sent[-1]["prompt"]
    sent = len(talk.sent)
    await talk.tool("get_action_log")
    await talk.cancel(f"fc_{talk.calls}")
    assert len(talk.sent) == sent + 1  # the log changes nothing and does not belong in the prompt


async def test_a_change_after_a_duplicate_report_needs_a_new_report(talk):
    await talk.fill()
    await talk.says("assistant", "Jane O'Neil. Save?")
    await talk.says("user", "Yes.")
    talk.crm.next_save = {"saved": False, "possible_duplicates": ["Jane O'Neil"]}
    await talk.tool("save_contact")
    await talk.tool("set_fields", first_name="Joan")
    await talk.says("assistant", "Joan O'Neil. Save?")
    await talk.says("user", "Yes.")
    await talk.tool("save_contact", create_duplicate=True)
    assert talk.crm.saves[-1][1] is False


async def test_calls_in_one_request_run_in_order_and_the_same_id_saves_once(talk):
    calls = [
        {"id": "a", "name": "open_contact_form", "arguments": "{}", "client_side": True, "thought_signature": "sig"},
        {"id": "b", "name": "set_fields", "arguments": json.dumps(JANE), "client_side": True},
    ]
    await talk.session.on_message(json.dumps({"type": "FunctionCallRequest", "functions": calls}))
    await talk.settle()
    assert [m["id"] for m in talk.sent] == ["a", "b"] and talk.crm.form == JANE
    assert [m.get("thought_signature") for m in talk.sent] == ["sig", None]

    await talk.says("assistant", "Jane O'Neil. Save?")
    await talk.says("user", "Yes.")
    save = {"id": "c", "name": "save_contact", "arguments": "{}", "client_side": True}
    await talk.session.on_message(json.dumps({"type": "FunctionCallRequest", "functions": [save, save]}))
    await talk.settle()
    assert len(talk.crm.saves) == 1


async def test_an_unexpected_failure_is_answered_and_the_next_call_works(talk):
    async def fail():
        raise KeyError("email")

    await talk.tool("open_contact_form")
    talk.crm.pause = fail
    assert "error" in await talk.tool("set_fields", first_name="Jane")
    assert json.loads(talk.shown[-1])["result"]["error"] and json.loads(talk.shown[-2]) == {"type": "busy", "on": False}
    talk.crm.pause = None
    assert (await talk.tool("read_form"))["form"]["first_name"] == "Jane"


async def test_every_call_reports_that_the_site_did_not_open(talk):
    ready = asyncio.get_running_loop().create_future()
    ready.set_exception(CrmError("The EspoCRM demo site did not open."))
    talk.session.ready = ready
    for _ in range(2):
        assert await talk.tool("open_contact_form") == {"error": "The EspoCRM demo site did not open."}


async def test_a_call_cancelled_while_the_site_opens_does_nothing(talk):
    ready = asyncio.get_running_loop().create_future()
    talk.session.ready = ready
    call_id = await talk.request("open_contact_form")
    await asyncio.sleep(0)
    await talk.cancel(call_id)
    ready.set_result(None)
    await talk.settle()
    assert talk.sent == [] and talk.session.actions == []
