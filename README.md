# Voice guide for EspoCRM

Talk to it, and it creates a contact in the public [EspoCRM demo](https://demo.us.espocrm.com/) while you watch. It works in a real
browser, says what it is doing, and can be interrupted at any point.

[Live demo](https://voice-crm-guide-production.up.railway.app): press Start talking and use made-up details, the CRM is public

[Technical notes](docs/technical-notes.pdf): how it works, the decisions, what was measured

| File | Role |
|---|---|
| `app/voice.py` | The agent's instructions and tools, interruptions, the rule for when Save is allowed |
| `app/crm.py` | Drives the contact form and checks the saved record |
| `app/main.py` | The page, the WebSocket, the live screen, limits |
| `app/index.html`, `app/static/` | The page: microphone, playback, live view, transcript, action list |
| `tests/rehearse.py` | Talks to the running guide with a recorded voice and counts what was really saved (Windows, uses paid minutes) |

## Run it

You need Python 3.11 and a [Deepgram](https://deepgram.com/) API key.

```
pip install -r requirements-dev.txt
playwright install chromium
cp .env.example .env        # put the key into this file
uvicorn app.main:app --port 8000
```

Open http://localhost:8000. Browsers allow the microphone only on `localhost` or over https.

`.env.example` also has the language model and the number of conversations at once. The `Dockerfile` is for hosting.

## Tests

```
pytest            # rules, limits, page; no network
pytest -m live    # the real EspoCRM demo with a scripted voice service, no key needed; about ten minutes, deletes its contacts
ruff check .
```

`python docs/build_notes.py` builds the PDF from `docs/technical-notes.html`. It stops while a link or a measured
number is still missing here or in the notes; `--draft` builds a draft anyway.
