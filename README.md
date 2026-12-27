# Voice guide for EspoCRM

Talk to it, and it creates a contact in the public [EspoCRM demo](https://demo.us.espocrm.com/) while you watch.
It drives a real browser, says what it is doing, can be interrupted at any point, and reopens the saved record to check
it before saying that it is saved.

## How it works

```
your browser ── microphone, voice, live screen ── WebSocket ── server (FastAPI)
                                                               ├─ Deepgram Voice Agent: hears, decides, speaks
                                                               └─ Chromium (Playwright): works in EspoCRM
```

| File | Role |
|---|---|
| `app/crm.py` | Drives the contact form and reports what the page shows after each step |
| `app/voice.py` | The agent's instructions and tools, interruptions, the rule for when Save is allowed |
| `app/main.py` | The page, the WebSocket, the live screen, limits |
| `app/static/` | The page: microphone, playback, live view, transcript, action log |

Three rules are enforced by the server and not left to the model:

- **Save needs an answer.** The form must be unchanged since the agent read the name aloud, and the person must have
  spoken after that. Any correction starts this over.
- **Talking stops the work.** Typing stops before the next field. A Save that was already pressed is finished and its
  result is reported.
- **"Saved" means checked.** The record is loaded again from the server and compared field by field.

## Run it

Python 3.11 and a [Deepgram](https://deepgram.com/) key are needed.

```
pip install -r requirements-dev.txt
playwright install chromium
cp .env.example .env        # put the key into this file
uvicorn app.main:app --port 8000
```

Open http://localhost:8000. Browsers give a page the microphone only on `localhost` or over https.

## Tests

```
pytest            # rules, limits, page; no network
pytest -m live    # the form on the real EspoCRM demo; deletes the contacts it creates
```

## Limits

A conversation lasts up to ten minutes, two can run at once (`MAX_SESSIONS`), and all of them together get two hours a
day. The EspoCRM demo is shared and public: use made-up details.
