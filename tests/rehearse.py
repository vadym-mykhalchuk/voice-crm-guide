"""Rehearses the three reviewer checks with a recorded voice and prints what really happened.

    python tests/rehearse.py --runs 10 [--model provider/model | --url https://...] [--scenario normal|correction|question]

Starts the app, or uses the one at --url, talks to its /ws the way the page does, and looks the saved contact up in
EspoCRM itself instead of trusting the agent. Without --scenario the runs take turns: normal, correction, question. Uses
paid Deepgram minutes, needs DEEPGRAM_API_KEY unless --url is given, and needs Windows because the recorded voice comes
from it. Recordings and results are kept in tests/.rehearsal. Every contact that a run creates is deleted again.
"""

from __future__ import annotations

import argparse
import array
import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import statistics
import subprocess
import sys
import time
import wave
from collections import Counter
from collections.abc import AsyncIterator
from dataclasses import asdict, dataclass
from pathlib import Path

import uvicorn
from playwright.async_api import APIRequestContext, Playwright, async_playwright
from playwright.async_api import Error as PlaywrightError
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, WebSocketException

sys.path.insert(0, str(Path(__file__).parents[1]))
from app import main as web
from app.crm import BASE, FIELDS, Crm, CrmError
from app.voice import MIC_RATE, VOICE_RATE, settings

CACHE = Path(__file__).parent / ".rehearsal"
PORT = 8961
SCENARIOS = ("normal", "correction", "question")
DOLLARS_PER_MINUTE = 0.075
USUAL_MINUTES, MOST_SECONDS = 2, 240

TICK = 0.08  # the page sends the microphone in pieces of this length
PIECE = int(MIC_RATE * TICK) * 2
PAUSE = 1.5  # the agent has finished when it is quiet for this long
PATIENCE = 15  # how long the person waits for an answer that does not come
READ_BACK_HEARD = 1.0  # seconds of the read-back that the person listens to before interrupting
MOST_REPEATS = 4


@dataclass(frozen=True)
class Person:
    first: str
    corrected: str
    email: str
    phone: str
    last: str = "Fixture"


PEOPLE = [
    Person("Jon", "John", "river.stone@example.com", "+14155550132"),
    Person("Sara", "Sarah", "blue.lamp@example.com", "+14155550147"),
    Person("Peter", "Petra", "paper.boat@example.com", "+14155550158"),
    Person("Alice", "Alicia", "north.wind@example.com", "+14155550163"),
    Person("Mark", "Martin", "silver.lake@example.com", "+14155550175"),
]
DIGITS = dict(zip("0123456789", ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine"], strict=True))


def lines(p: Person) -> dict[str, str]:
    """Everything this person can say. Words in square brackets are spelled letter by letter."""
    one, two = p.email.split("@")[0].split(".")
    country, *groups = (" ".join(DIGITS[d] for d in part) for part in (p.phone[1:2], p.phone[2:5], p.phone[5:8], p.phone[8:]))
    # Commas instead of full stops: the voice makes a long pause after a full stop, which can pass for the end of a turn.
    return {
        "start": "Yes please, I would like to add a new contact.",
        "name": f"The name is {p.first} {p.last}, that is [{p.first}], and then [{p.last}].",
        "first_name": f"The first name is {p.first}, spelled [{p.first}].",
        "last_name": f"The last name is {p.last}, spelled [{p.last}].",
        "email": f"The email is {one} dot {two} at example dot com.",
        "email_spelled": f"The email is {one}, spelled [{one}], dot {two}, spelled [{two}], at example dot com.",
        "phone": f"The phone number is plus {country}, {', '.join(groups)}.",
        "correct": f"Wait, the first name is wrong, it is {p.corrected}, spelled [{p.corrected}].",
        "account": "One question first, what is the account field for?",
        "save": "Yes, that is all correct, please save it.",
        "duplicate": "Yes, please create it as a new contact anyway.",
        "recap": "Thank you, what did you do so far?",
    }


SPEAK = """$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Speech
$format = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(16000, 'Sixteen', 'Mono')
$voice = New-Object System.Speech.Synthesis.SpeechSynthesizer
$voice.SelectVoiceByHints('NotSet', 'NotSet', 0, 'en-US')
foreach ($line in ([Console]::In.ReadToEnd() | ConvertFrom-Json)) {
  $voice.SetOutputToWaveFile($line.path, $format)
  $voice.SpeakSsml($line.ssml)
  $voice.SetOutputToNull()
}"""


def record(texts: list[str]) -> dict[str, bytes]:
    """The samples of each line, spoken offline by the Windows voice and kept as WAV files."""
    CACHE.mkdir(exist_ok=True)
    (CACHE / ".gitignore").write_text("*\n")
    files, missing = {}, []
    for text in texts:
        spelled = re.sub(r"\[(\w+)\]", lambda m: f'<say-as interpret-as="characters">{m[1].upper()}</say-as>', text)
        ssml = f'<speak version="1.0" xmlns="http://www.w3.org/2001/10/synthesis" xml:lang="en-US">{spelled}</speak>'
        files[text] = CACHE / f"{hashlib.sha256(ssml.encode()).hexdigest()[:12]}.wav"
        if not files[text].exists():
            missing.append({"path": str(files[text]), "ssml": ssml})
    if missing:
        subprocess.run(["powershell", "-NoProfile", "-Command", SPEAK], input=json.dumps(missing), text=True, check=True)
    return {text: samples(path) for text, path in files.items()}


def samples(path: Path) -> bytes:
    """The recording without the silence around it, so that the end of the speech is the end of the data."""
    with wave.open(str(path)) as file:
        if (file.getframerate(), file.getnchannels(), file.getsampwidth()) != (MIC_RATE, 1, 2):
            raise ValueError(f"{path} is not 16 kHz mono 16-bit")
        data = array.array("h", file.readframes(file.getnframes()))
    loud = [i for i, sample in enumerate(data) if abs(sample) > 300]
    if not loud or not 0.5 < (loud[-1] - loud[0]) / MIC_RATE < 20 or max(map(abs, data)) < 3000:
        raise ValueError(f"{path} does not sound like speech; delete it to record it again")
    return data[loud[0] : loud[-1] + 1].tobytes()


def plain(field: str, value: str | None) -> str:
    """The meaning of a value: EspoCRM reformats phone numbers and lowercases emails. Names must match exactly."""
    value = value or ""
    return re.sub(r"\D", "", value) if field == "phone" else value.lower() if field == "email" else value


STORED_AS = {"first_name": "firstName", "last_name": "lastName", "email": "emailAddress", "phone": "phoneNumber"}
ABOUT = {"first_name": "first name", "last_name": "last name|surname|family name", "email": "mail", "phone": "phone|number"}


class Call:
    """One conversation from the person's side: what is playing, what the form shows, and what to say next."""

    def __init__(self, person: Person, scenario: str, now: float) -> None:
        self.person, self.scenario, self.started = person, scenario, now
        self.turns: list[dict] = []  # one for every line the person says
        self.transcript: list[dict] = []
        self.actions: list[dict] = []
        self.form: dict[str, str] | None = None
        self.said = ""  # by the agent since it last heard the person
        self.saved = self.duplicate = self.busy = self.speaking = False
        self.owes = True  # the agent has to say something: the greeting, an answer, the result of a step
        self.last = self.plays_from = self.plays_until = now
        self.record_ids: list[str] = []
        self.refused = self.silences = self.log_reads = 0
        self.misheard: list[str] = []
        self.end: str | None = None
        self.gave_up = False

    @property
    def used(self) -> Counter[str]:
        return Counter(turn["line"] for turn in self.turns)

    @property
    def expected(self) -> dict[str, str]:
        p = self.person
        first = p.corrected if self.used["correct"] else p.first
        return {"first_name": first, "last_name": p.last, "email": p.email, "phone": p.phone}

    def receive(self, message: str | bytes, now: float) -> None:
        """One message from the app, handled like the page does."""
        if isinstance(message, bytes):
            if message[0] == 0 and len(message) > 1:
                self._voice((len(message) - 1) / 2 / VOICE_RATE, now)
            return
        event = json.loads(message)
        kind, self.last = event["type"], now
        if kind == "interrupt":
            if self.turns and self.turns[-1]["noticed"] is None:
                self.turns[-1].update(noticed=now - self.turns[-1]["began"], cut=max(0.0, self.plays_until - now))
            self.plays_until, self.said = min(self.plays_until, now), ""
        elif kind == "text":
            self.transcript.append({"at": round(now - self.started, 1), "role": event["role"], "text": event["content"]})
            if event["role"] == "assistant":
                self.said += " " + event["content"]
        elif kind == "busy":
            self.busy = event["on"]
            if not self.busy:
                self.owes = True
                self.log_reads += 1  # the only tool without an action event; the others are taken off again there
        elif kind == "action":
            self._action(event)
        elif kind == "error":
            self.transcript.append({"at": round(now - self.started, 1), "role": "error", "text": event["text"]})
        elif kind == "end":
            self.end = event["text"]

    def _voice(self, seconds: float, now: float) -> None:
        turn = self.turns[-1] if self.turns else None
        if turn and turn["noticed"] is not None:
            if self.speaking:
                turn["talked_over"] += seconds
            elif turn["reply"] is None and not turn["talked_over"]:
                turn["reply"] = now - turn["ended"]
        if now >= self.plays_until:
            self.plays_from = now
        self.plays_until = max(self.plays_until, now + 0.05) + seconds
        self.last, self.owes = now, False

    def _action(self, event: dict) -> None:
        self.log_reads -= 1
        self.actions.append({key: event[key] for key in ("at_second", "action", "arguments", "result")})
        result = event["result"]
        self.form = result.get("form", self.form)
        self.duplicate = "possible_duplicates" in result
        if event["action"] == "save_contact":
            self.saved = bool(result.get("saved"))
            self.refused += not self.saved and "form" in result
            if self.saved and (found := result["url"].rsplit("/", 1)[1]) not in self.record_ids:
                self.record_ids.append(found)

    def speak(self, line: str, now: float) -> None:
        self.silences += self.owes
        self.speaking = True
        self.turns.append({"line": line, "began": now, "noticed": None, "cut": 0.0, "talked_over": 0.0, "reply": None})

    def spoke(self, now: float) -> None:
        self.speaking, self.owes, self.last = False, True, now
        self.turns[-1]["ended"] = now

    def turn_to_speak(self, now: float) -> bool:
        if self.speaking:
            return False
        if self.interrupting(now):
            return True
        if self.busy or now < self.plays_until:
            return False
        return now - max(self.last, self.plays_until) >= (PATIENCE if self.owes else PAUSE)

    def interrupting(self, now: float) -> bool:
        """The agent is reading the finished form back, and this person has to correct it before Save."""
        return (
            self.scenario == "correction"
            and not self.used["correct"]
            and not self.busy
            and self.form is not None
            and all(self.form.values())
            and self.plays_from + READ_BACK_HEARD <= now < self.plays_until
            and self.person.last.lower() in self.said.lower()
        )

    def next_line(self, now: float) -> str | None:
        """What to say: judged by the form on the screen first and by the agent's words second. None: nothing is left."""
        used, expected = self.used, self.expected
        if self.interrupting(now):
            return "correct"
        if self.saved:
            return "recap" if self.scenario == "question" and not used["recap"] else None
        if self.duplicate:
            return "duplicate"
        if self.form is None:
            return "start"
        to_correct = self.scenario == "correction" and not used["correct"]
        for field in FIELDS:
            shown, right = plain(field, self.form[field]), plain(field, expected[field])
            # EspoCRM adds the country code by itself when it saves.
            wrong = shown and shown != right and not (field == "phone" and shown == right[1:])
            if wrong and not (field == "first_name" and to_correct):
                self.misheard.append(f"{field}: {self.form[field]}")
                return self._about(field, spell=True)
        if self.scenario == "question" and self.form["last_name"] and not used["account"]:
            return "account"
        questions = re.findall(r"[^.?!]*\?", self.said)
        asked = questions[-1] if questions else self.said
        named = [field for field, words in ABOUT.items() if re.search(words, asked, re.IGNORECASE)]
        if named and "spell" in asked.lower():
            return self._about(named[0], spell=True)
        empty = [field for field in FIELDS if not self.form[field]]
        if {"first_name", "last_name"} <= set(empty):
            return "name"
        if empty:
            return self._about(next((field for field in named if field in empty), empty[0]))
        return "correct" if to_correct else "save"

    def _about(self, field: str, spell: bool = False) -> str:
        if field == "email" and (spell or self.used["email"]):
            return "email_spelled"
        return "correct" if field == "first_name" and self.used["correct"] else field

    def answer_to(self, line: str) -> str:
        """What the agent said between this line and the next one."""
        spoken = [turn["began"] - self.started for turn in self.turns]
        index = next((i for i, turn in enumerate(self.turns) if turn["line"] == line), None)
        if index is None:
            return ""
        until = spoken[index + 1] if index + 1 < len(spoken) else float("inf")
        return " ".join(t["text"] for t in self.transcript if t["role"] == "assistant" and spoken[index] < t["at"] < until)


async def converse(call: Call, voice: dict[str, bytes], site: str) -> None:
    """Hold the conversation: a piece of speech or silence every 80 ms, like a microphone."""
    words = lines(call.person)
    async with connect(f"{site.replace('http', 'ws', 1)}/ws", origin=site, max_size=None) as socket:
        listening = asyncio.create_task(listen(socket, call))
        speech, due = b"", time.perf_counter()
        with contextlib.suppress(ConnectionClosed):
            while not listening.done():
                now = time.perf_counter()
                if now - call.started > MOST_SECONDS:
                    call.gave_up = True
                    break
                if call.turn_to_speak(now):
                    line = call.next_line(now)
                    if line is None:
                        break
                    if call.used[line] == MOST_REPEATS:
                        call.gave_up = True
                        break
                    call.speak(line, now)
                    speech = voice[words[line]]
                await socket.send(speech[:PIECE].ljust(PIECE, b"\0"))
                speech = speech[PIECE:]
                if call.speaking and not speech:
                    call.spoke(time.perf_counter())
                due += TICK
                await asyncio.sleep(max(0.0, due - time.perf_counter()))
            await socket.send("stop")
        await asyncio.wait_for(listening, 20)


async def listen(socket: ClientConnection, call: Call) -> None:
    async for message in socket:
        call.receive(message, time.perf_counter())


@contextlib.asynccontextmanager
async def crm_api(playwright: Playwright) -> AsyncIterator[APIRequestContext]:
    """EspoCRM's own API, signed in through the demo's login button. No browser stays open."""
    browser = await playwright.chromium.launch()
    try:
        crm = await Crm.open(browser)
        await crm.login()
        signed_in = await crm.page.context.storage_state()
    finally:
        await browser.close()
    api = await playwright.request.new_context(base_url=BASE, storage_state=signed_in)
    try:
        yield api
    finally:
        await api.dispose()


async def ids_with(api: APIRequestContext, email: str) -> set[str]:
    where = {"where[0][type]": "equals", "where[0][attribute]": "emailAddress", "where[0][value]": email}
    response = await api.get("api/v1/Contact", params={**where, "select": "id", "maxSize": 20})
    if not response.ok:
        raise RuntimeError(f"EspoCRM did not answer the search: HTTP {response.status}")
    return {row["id"] for row in (await response.json())["list"]}


async def check_and_delete(api: APIRequestContext, known: list[str], before: set[str], email: str) -> tuple[dict, list[str]]:
    """What EspoCRM stored for the contacts of this run, and what went wrong with looking or deleting."""
    records, problems, found = {}, [], set(known)
    try:
        # A save that was never confirmed can still have created the contact.
        found |= await ids_with(api, email) - before
    except (PlaywrightError, RuntimeError) as error:
        problems.append(f"no search for further contacts of this run: {error}")
    for record_id in found:
        address = f"api/v1/Contact/{record_id}"
        try:
            response = await api.get(address)
            if response.ok:
                stored = await response.json()
                records[record_id] = {field: stored.get(key) for field, key in STORED_AS.items()}
            else:
                problems.append(f"contact {record_id} cannot be opened: HTTP {response.status}")
            deleted = (await api.delete(address, headers={"Content-Type": "application/json"})).ok
        except PlaywrightError as error:
            deleted = False
            problems.append(f"contact {record_id}: {error}")
        if not deleted:
            print(f"LEFT BEHIND, delete it by hand: {BASE}#Contact/view/{record_id}", flush=True)
    return records, problems


async def one_run(playwright: Playwright, person: Person, scenario: str, voice: dict[str, bytes], site: str) -> dict:
    problems: list[str] = []
    records: dict[str, dict] = {}
    seconds = 0.0
    call = Call(person, scenario, time.perf_counter())
    try:
        async with crm_api(playwright) as api:
            before = await ids_with(api, person.email)
        call = Call(person, scenario, time.perf_counter())
        try:
            await converse(call, voice, site)
        finally:  # also after Ctrl+C
            seconds = time.perf_counter() - call.started
            async with crm_api(playwright) as api:  # a new sign-in, the demo can end the old one during a conversation
                records, problems = await check_and_delete(api, call.record_ids, before, person.email)
    except (CrmError, PlaywrightError, RuntimeError, OSError, WebSocketException, TimeoutError) as error:
        problems.append(f"{type(error).__name__}: {error}")
    if call.gave_up:
        problems.append(f"the person gave up after {seconds:.0f} s")
    elif call.end and not call.saved:
        problems.append(call.end)
    if len(records) != 1:
        problems.append("nothing was saved" if not records else f"{len(records)} contacts were created")
    for stored in records.values():
        for field, value in call.expected.items():
            if plain(field, stored[field]) != plain(field, value):
                problems.append(f"{field} is {stored[field]!r}, expected {value!r}")
    correction = next((turn for turn in call.turns if turn["line"] == "correct"), None)
    if scenario == "correction" and correction is None:
        problems.append("the correction was never made")
    replies = [turn["reply"] for turn in call.turns if turn["reply"] is not None]
    return {
        "scenario": scenario,
        "person": asdict(person),
        "ok": not problems,
        "problems": problems,
        "records": records,
        "refused_saves": call.refused,
        "misheard": call.misheard,
        # cut is how much speech was still to be played; zero means that the agent had already finished by itself.
        "interruption": correction and {key: correction[key] for key in ("noticed", "cut", "talked_over")},
        "reply_median": statistics.median(replies) if replies else None,
        "reply_worst": max(replies, default=None),
        "replies_measured": f"{len(replies)} of {len(call.turns)}",
        "talked_over": sum(turn["talked_over"] > 0 for turn in call.turns),
        "silences": call.silences,
        "log_reads": call.log_reads,
        "answers": {line: call.answer_to(line) for line in ("account", "recap")} if scenario == "question" else {},
        "seconds": seconds,
        "turns": [
            {**turn, "began": turn["began"] - call.started, "ended": turn.get("ended", 0) - call.started} for turn in call.turns
        ],
        "transcript": call.transcript,
        "actions": call.actions,
    }


HEADER = (
    f"{'run':>3}  {'scenario':<10}  {'record':<6}  {'refused':>7}  {'interrupted':<20}  {'reply median/worst':>18}  {'time':>5}"
)


def row(number: int, run: dict) -> str:
    cut = run["interruption"]
    if not cut:
        stopped = "-"
    elif not cut["cut"]:
        stopped = "too late, had ended"
    else:
        stopped = f"stopped in {cut['noticed']:.2f} s" if not cut["talked_over"] else "kept talking"
    reply = "-" if run["reply_median"] is None else f"{run['reply_median']:.2f} / {run['reply_worst']:.2f} s"
    text = f"{number:>3}  {run['scenario']:<10}  {'ok' if run['ok'] else 'FAILED':<6}  {run['refused_saves']:>7}  {stopped:<20}  "
    return text + f"{reply:>18}  {run['seconds']:>4.0f}s"


def notes(run: dict) -> list[str]:
    found = [*run["problems"], *(f"misheard, then corrected by voice: {what}" for what in run["misheard"])]
    if run["talked_over"]:
        found.append(f"the agent talked over the person {run['talked_over']} times")
    if run["silences"]:
        found.append(f"no answer within {PATIENCE} s, {run['silences']} times")
    if run["answers"]:
        found += [f'{line}: "{text or "no answer"}"' for line, text in run["answers"].items()]
        found.append(f"read its action log {run['log_reads']} times")
    return found


async def rehearse(count: int, scenarios: tuple[str, ...], url: str | None = None) -> list[dict]:
    CACHE.mkdir(exist_ok=True)
    file = CACHE / f"results-{time.strftime('%Y%m%d-%H%M%S')}.json"
    model = url or settings()["agent"]["think"][0]["provider"]
    runs: list[dict] = []
    voice = record([text for person in PEOPLE for text in lines(person).values()])
    server = uvicorn.Server(uvicorn.Config(web.app, host="127.0.0.1", port=PORT, log_level="warning"))
    server.capture_signals = contextlib.nullcontext  # Ctrl+C has to reach one_run, which deletes the contact
    serving = None if url else asyncio.create_task(server.serve())
    try:
        while serving and not server.started:
            await asyncio.sleep(0.05)
        async with async_playwright() as playwright:
            print(HEADER)
            for number in range(1, count + 1):
                person, scenario = PEOPLE[(number - 1) % len(PEOPLE)], scenarios[(number - 1) % len(scenarios)]
                runs.append(await one_run(playwright, person, scenario, voice, url or f"http://127.0.0.1:{PORT}"))
                file.write_text(json.dumps({"model": model, "runs": runs}, indent=1, ensure_ascii=False), encoding="utf-8")
                print(row(number, runs[-1]), *(f"       {note}" for note in notes(runs[-1])), sep="\n", flush=True)
                if len(runs) >= 3 and not any(run["ok"] for run in runs[-3:]):
                    print("Stopped: three failed runs in a row.")
                    break
    finally:
        if serving:
            server.should_exit = True
            await serving
    summary(runs)
    print(f"Transcripts and all numbers: {file}")
    return runs


def summary(runs: list[dict]) -> None:
    print()
    for scenario in SCENARIOS:
        if of := [run for run in runs if run["scenario"] == scenario]:
            print(f"{scenario}: {sum(run['ok'] for run in of)} of {len(of)} saved exactly the expected values")
    replies = [turn["reply"] for run in runs for turn in run["turns"] if turn["reply"] is not None]
    if replies:
        print(
            f"reply, from the end of speech to the first sound: median {statistics.median(replies):.2f} s, worst {max(replies):.2f} s"
        )
    minutes = sum(run["seconds"] for run in runs) / 60
    print(f"{minutes:.1f} minutes connected, about ${minutes * DOLLARS_PER_MINUTE:.2f}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--runs", type=int, default=3, help="conversations in total (3)")
    where = parser.add_mutually_exclusive_group()
    where.add_argument("--model", help="provider/model for the agent's thinking, instead of THINK_MODEL")
    where.add_argument("--url", type=lambda url: url.rstrip("/"), help="a guide that already runs, instead of starting one")
    parser.add_argument("--scenario", choices=SCENARIOS, help="only this one")
    arguments = parser.parse_args()
    if arguments.model:
        os.environ["THINK_MODEL"] = arguments.model
    if not arguments.url and not os.environ.get("DEEPGRAM_API_KEY"):
        parser.error("DEEPGRAM_API_KEY is not set; put it into .env")
    usual, most = (arguments.runs * m * DOLLARS_PER_MINUTE for m in (USUAL_MINUTES, MOST_SECONDS / 60))
    print(
        f"{arguments.runs} conversations with {arguments.url or os.environ.get('THINK_MODEL', 'the default model')}: about ${usual:.2f}, at most ${most:.2f}"
    )
    logging.getLogger().setLevel(logging.WARNING)
    scenarios = (arguments.scenario,) if arguments.scenario else SCENARIOS
    runs = asyncio.run(rehearse(arguments.runs, scenarios, arguments.url))
    return 0 if all(run["ok"] for run in runs) else 1


if __name__ == "__main__":
    sys.exit(main())
