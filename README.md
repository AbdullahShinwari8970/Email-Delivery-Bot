# Gmail → LLM → Auto-Reply

A script that polls a Gmail inbox, sends any new incoming email to Google's
Gemini API with a hardcoded prompt, and replies to the sender with the
model's response.

## How "on receipt of an email" actually works (pick one)

Gmail gives you two real mechanisms — there's no built-in "run this script when
mail arrives" hook, you build one of these:

**1. Polling (what this script does)**
Your script asks the Gmail API "any new messages?" every N seconds/minutes.
Simple, no public server needed, runs on your laptop or any VM. Latency = your
poll interval. This is the right starting point.

**2. Push notifications (Gmail API `watch()` + Cloud Pub/Sub)**
You call `users.watch()` once, which tells Gmail to publish a message to a
Google Cloud Pub/Sub topic every time the mailbox changes. You then need a
publicly reachable HTTPS endpoint (a small Flask/FastAPI server, deployed
somewhere with a real URL — Cloud Run, a VPS, etc.) subscribed to that topic.
Real-time, but more moving parts: a GCP project, a Pub/Sub topic, an always-on
public webhook, and the watch has to be renewed every 7 days. Worth doing once
polling works and you actually need low latency.

This README/script implements **polling**; the "Going real-time" section at
the bottom sketches what changes for push.

## Architecture

```
poll loop (every 60s)
  → Gmail API: list unread INBOX messages without label "LLM-Processed"
  → for each: extract sender, subject, plain-text body
  → skip if sender == your own address (loop prevention)
  → send {hardcoded_prompt + email body} to the Gemini API
  → Gmail API: send reply (same thread, proper In-Reply-To/References headers)
  → Gmail API: label original "LLM-Processed", mark read
```

## 1. Gmail API credentials (OAuth)

1. Go to https://console.cloud.google.com/ → create a project (or pick an existing one).
2. APIs & Services → Library → enable **Gmail API**.
3. APIs & Services → OAuth consent screen → configure it (External is fine for
   personal use; add your own Gmail as a test user so you don't need Google's
   app-verification review).
4. APIs & Services → Credentials → Create Credentials → OAuth client ID →
   **Desktop app**. Download the JSON — save it as `credentials.json` next to
   `main.py`.
5. First time you run the script, it opens a browser, you approve the scopes,
   and it caches a `token.json` so you don't log in again.

Scopes used: `gmail.modify` (read + label/mark-as-read) and `gmail.send`
(reply). Not the full `mail.google.com` scope — narrower is safer since this
script will have standing access to your inbox.

## 2. Gemini API key (free, no credit card)

1. Go to https://aistudio.google.com/apikey (sign in with the same or any
   Google account — doesn't have to be the Gmail account the bot runs on).
2. Click **Create API key**. No billing setup required for the free tier.
3. Copy the key — it starts with `AIza...`.

`main.py` currently targets `gemini-3.8-flash`, the current fast free-tier
model as of Sept 2026 (Google retires older model IDs for new API keys
periodically — if you get a 404 "model no longer available" error, the
message itself names the replacement; set it via the `GEMINI_MODEL` variable
in `.env` rather than editing main.py). Free-tier rate limits are modest
(fine for personal-inbox volume) — check
https://ai.google.dev/gemini-api/docs/rate-limits if you start seeing
rate-limit errors.

## 3. Install & configure

```bash
cd gmail_llm_autoresponder
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

Edit `.env`:
```
GEMINI_API_KEY=AIza...
MY_EMAIL=you@gmail.com          # used for loop prevention
POLL_INTERVAL_SECONDS=60
GEMINI_MODEL=gemini-3.8-flash   # optional, this is the default
```

Edit the `HARDCODED_PROMPT` constant near the top of `main.py` — that's the
instruction prepended to every incoming email before it's sent to the model.

## 4. Run it

```bash
python3 main.py
```

First run opens a browser for the Google OAuth consent. After that it polls
silently. Leave the terminal open, or run it as a background process:

```bash
nohup python3 main.py > autoresponder.log 2>&1 &
```

For something that survives reboots, wrap it in a systemd service (a `.service`
file with `ExecStart=/path/to/venv/bin/python3 /path/to/main.py`,
`Restart=always`) — ask me for one if you want it, or run it on a schedule
with cron instead of the internal `while True` loop (set `POLL_INTERVAL_SECONDS`
irrelevant then, just `python3 main.py --once` — see the `--once` flag).

## Loop-prevention / safety notes (read this before pointing it at a real inbox)

- **It ignores its own sent mail** (`MY_EMAIL` check) so it can't reply to itself.
- **It only replies once per thread**: before replying it checks whether any
  message in the thread was already sent from your address, and skips if so.
  Without this, two auto-responders emailing each other (or a mailer-daemon)
  loop forever.
- It labels processed mail `LLM-Processed` rather than only relying on
  "read/unread," so re-running the script or a flaky poll cycle can't
  double-process or double-reply to the same email.
- It does **not** filter by sender/subject beyond the above — every unread
  email in the inbox gets a reply. If you only want this for a specific alias
  or subject pattern, narrow the Gmail search query (`QUERY` constant in
  `main.py`) — e.g. `is:unread -label:LLM-Processed to:support@yourdomain.com`.
- Consider a rate cap (e.g. skip if you've already sent >20 auto-replies in
  the last hour) if this will ever face the public internet — ask and I'll
  add it.

## Going real-time (push instead of polling)

If you outgrow polling: create a Pub/Sub topic, grant
`gmail-api-push@system.gserviceaccount.com` publish rights on it, call
`users().watch(userId='me', body={'topicName': ..., 'labelIds': ['INBOX']})`
once (and re-call it every ~7 days, it expires), stand up a small HTTPS
endpoint subscribed to that topic, and move the "list unread → process" logic
from the poll loop into that endpoint's handler (the push payload only tells
you *something* changed, not what — you still call `history.list` to find the
new message). Happy to build this variant once the polling version is doing
what you want.
