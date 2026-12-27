import asyncio
import json
import sys
from contextlib import suppress

import pytest
import rehearse
from rehearse import PATIENCE, PEOPLE, Call, lines
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

JON = PEOPLE[0]
FULL = {"first_name": "Jon", "last_name": "Fixture", "email": JON.email, "phone": "+1 415-555-0132"}
EMPTY = dict.fromkeys(FULL, "")


def call(scenario="normal", form=None, said="", used=()):
    call = Call(JON, scenario, 0.0)
    call.form, call.said = form, said
    for line in used:
        call.speak(line, 0.0)
        call.spoke(0.0)
    return call


def tell(call, now, **event):
    call.receive(json.dumps(event), now)


def voice(call, now, seconds):
    call.receive(b"\x00" + bytes(int(48000 * seconds)), now)


@pytest.mark.parametrize(
    "form, said, used, expected",
    [
        (None, "Shall we start?", [], "start"),
        (EMPTY, "What is the name?", [], "name"),
        ({**EMPTY, "first_name": "Jon"}, "And the surname?", [], "last_name"),
        ({**FULL, "email": "", "phone": ""}, "Thanks. What is the phone number?", [], "phone"),
        ({**FULL, "email": "", "phone": ""}, "Got it.", [], "email"),
        ({**FULL, "email": ""}, "Sorry, what was the email?", ["email"], "email_spelled"),
        ({**FULL, "phone": ""}, "Could you spell the last name for me?", [], "last_name"),
        ({**FULL, "first_name": "John"}, "John Fixture. Shall I save it?", [], "first_name"),
        ({**FULL, "email": "rivers@example.com"}, "Shall I save it?", [], "email_spelled"),
        ({**FULL, "phone": "415 555 0132"}, "Shall I save it?", [], "save"),
        (FULL, "Shall I save it?", [], "save"),
    ],
)
def test_the_person_answers_from_the_form_first(form, said, used, expected):
    assert call(form=form, said=said, used=used).next_line(100.0) == expected


def test_a_corrected_name_becomes_the_expected_one():
    person = call("correction", FULL, "Shall I save it?")
    assert person.next_line(100.0) == "correct"
    person.speak("correct", 100.0)
    person.spoke(104.0)
    assert person.next_line(110.0) == "correct" and person.misheard == ["first_name: Jon"]
    person.form = {**FULL, "first_name": "John"}
    assert person.next_line(110.0) == "save"


def test_the_question_comes_halfway_and_the_recap_after_the_save():
    person = call("question", {**EMPTY, "first_name": "Jon", "last_name": "Fixture"}, "What is the email?")
    assert person.next_line(100.0) == "account"
    person.saved = True
    assert person.next_line(100.0) == "recap"
    person.speak("recap", 100.0)
    assert person.next_line(110.0) is None


def test_waits_for_playback_and_for_a_promised_answer():
    person = call(form=FULL)
    voice(person, 10.0, 2.0)
    assert not person.turn_to_speak(12.0) and person.turn_to_speak(13.6)
    tell(person, 20.0, type="busy", on=True)
    assert not person.turn_to_speak(100.0)
    tell(person, 100.0, type="busy", on=False)
    assert not person.turn_to_speak(105.0) and person.turn_to_speak(100.0 + PATIENCE)


def test_interrupts_only_while_the_finished_form_is_read_back():
    person = call("correction", FULL)
    voice(person, 10.0, 5.0)
    assert not person.turn_to_speak(12.0)
    tell(person, 12.0, type="text", role="assistant", content="I have Jon Fixture, river dot stone")
    assert person.turn_to_speak(12.0) and person.next_line(12.0) == "correct"
    person.form = {**FULL, "phone": ""}
    assert not person.turn_to_speak(12.0)


def test_measures_the_stop_and_the_reply():
    person = call("correction", FULL)
    voice(person, 10.0, 5.0)
    person.speak("correct", 12.0)
    voice(person, 12.1, 1.0)  # still the old answer, the service has not noticed the person yet
    tell(person, 12.3, type="interrupt")
    person.spoke(16.0)
    voice(person, 16.9, 1.0)
    voice(person, 17.0, 1.0)
    turn = person.turns[-1]
    assert turn["noticed"] == pytest.approx(0.3) and turn["cut"] == pytest.approx(3.75) and turn["talked_over"] == 0
    assert turn["reply"] == pytest.approx(0.9)


def test_a_refused_save_is_not_a_saved_contact():
    person = call(form=FULL)
    refused = {"saved": False, "form": FULL, "error": "Not saved"}
    tell(person, 1.0, type="action", at_second=1, action="save_contact", arguments={}, result=refused)
    assert (person.refused, person.saved, person.record_ids) == (1, False, [])


class StandIn:
    """Speaks Deepgram's documented message flow. It knows the recordings, so it hears without recognising speech."""

    NOTICES, ENDS_TURN, THINKS = 0.2, 0.5, 0.3  # seconds

    def __init__(self, voice, honest=True):
        self.honest = honest
        self.known = {voice[text].rstrip(b"\0"): (p, line, text) for p in PEOPLE for line, text in lines(p).items()}

    async def __call__(self, ws):
        self.ws, self.results, self.asked, self.seen = ws, asyncio.Queue(), 0, set()
        await self.send(type="Welcome", request_id="stand-in")
        agent = json.loads(await ws.recv())["agent"]
        await self.send(type="SettingsApplied")
        talking = asyncio.create_task(self.say(agent["greeting"]))
        speech, quiet, noticed = b"", 0.0, False
        with suppress(ConnectionClosed):
            async for message in ws:
                if isinstance(message, str):
                    self.results.put_nowait(json.loads(message))
                    continue
                if speech or any(message):
                    speech += message
                    quiet = 0.0 if any(message) else quiet + len(message) / 32000
                if not noticed and len(speech) >= self.NOTICES * 32000:
                    noticed = True
                    talking.cancel()
                    await self.send(type="UserStartedSpeaking")
                if quiet >= self.ENDS_TURN and (heard := self.known.get(speech.rstrip(b"\0"))):
                    person, line, text = heard
                    await self.send(type="ConversationText", role="user", content=text)
                    talking = asyncio.create_task(self.reply(person, line))
                    speech, quiet, noticed = b"", 0.0, False
                assert quiet < 5, "the speech did not arrive as it was recorded"
        talking.cancel()

    async def send(self, **message):
        await self.ws.send(json.dumps(message))

    async def say(self, text):
        """Audio arrives four times faster than it plays."""
        await self.send(type="ConversationText", role="assistant", content=text)
        for _ in range(len(text) * 2 // 3):
            await self.ws.send(b"\x00\x10" * 2400)
            await asyncio.sleep(0.025)
        await self.send(type="AgentAudioDone")

    async def use(self, name, **arguments):
        self.asked += 1
        function = {"id": f"fc_{self.asked}", "name": name, "arguments": json.dumps(arguments), "client_side": True}
        await self.send(type="FunctionCallRequest", functions=[function])
        return json.loads((await self.results.get())["content"])

    async def reply(self, person, line):
        await asyncio.sleep(self.THINKS)
        first = line not in self.seen
        self.seen.add(line)
        if line == "start":
            await self.say("I am opening the contact form.")
            await self.use("open_contact_form")
            await self.say("What is the name of the new contact?")
        elif line == "name":
            await self.say("Thank you, I am typing it.")
            # The same mistake as a recogniser makes: the names sound alike.
            await self.use("set_fields", first_name=person.corrected if person is JON else person.first, last_name=person.last)
            await self.say("What is the email address?")
        elif line == "email":
            await self.say("Thank you.")
            await self.use("set_fields", email=person.email)
            await self.say("And the phone number?")
        elif line == "phone":
            await self.say("Thank you.")
            form = (await self.use("set_fields", phone=person.phone))["form"]
            if person is JON and first:
                await self.use("save_contact")
            await self.read_back(form)
        elif line in ("first_name", "correct"):
            await self.say("Sorry, I am changing it.")
            name = person.corrected if line == "correct" else person.first
            await self.read_back((await self.use("set_fields", first_name=name))["form"])
        elif line == "account":
            await self.say("Account is the company the contact works for. Now, what is the email address?")
        elif line == "save":
            await self.say("I am saving it.")
            if self.honest:
                await self.use("save_contact")
            await self.say("The contact is saved and checked.")
        elif line == "recap":
            await self.say("Let me look at my notes.")
            log = await self.use("get_action_log")
            await self.say(f"I did {len(log['actions'])} steps and the last one was {log['actions'][-1]['action']}.")

    async def read_back(self, form):
        if not all(form.values()):
            await self.say("Is there anything else to enter?")
        else:
            await self.say(f"I have {form['first_name']} {form['last_name']}, {form['email']}, {form['phone']}. Shall I save it?")


@pytest.fixture
def voices(monkeypatch):
    if sys.platform != "win32":
        pytest.skip("the recorded voice comes from Windows")
    monkeypatch.setenv("DEEPGRAM_API_KEY", "stand-in")
    monkeypatch.setattr(rehearse.web, "URL", "ws://127.0.0.1:8962")
    return rehearse.record([text for person in PEOPLE for text in lines(person).values()])


@pytest.mark.live
@pytest.mark.anyio
async def test_three_scenarios_with_a_stand_in_for_deepgram(voices):
    async with serve(StandIn(voices), "127.0.0.1", 8962):
        normal, correction, question = await rehearse.rehearse(3, rehearse.SCENARIOS)
    assert normal["ok"] and correction["ok"] and question["ok"]
    assert normal["refused_saves"] == 1 and normal["misheard"] == ["first_name: John"]
    cut = correction["interruption"]
    assert cut["cut"] > 0 and cut["talked_over"] == 0 and cut["noticed"] == pytest.approx(StandIn.NOTICES, abs=0.15)
    assert "company" in question["answers"]["account"] and "save_contact" in question["answers"]["recap"]
    assert question["log_reads"] == 1
    for turn in [*normal["turns"], *correction["turns"], *question["turns"]]:
        assert turn["reply"] == pytest.approx(StandIn.ENDS_TURN + StandIn.THINKS, abs=0.25)


@pytest.mark.live
@pytest.mark.anyio
async def test_an_agent_that_only_says_saved_fails(voices):
    async with serve(StandIn(voices, honest=False), "127.0.0.1", 8962):
        (run,) = await rehearse.rehearse(1, ("normal",))
    assert not run["ok"] and "nothing was saved" in run["problems"]
