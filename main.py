"""
Gmail -> LLM -> auto-reply.

Polls a Gmail inbox for new unread mail, sends each email to Gemini with a
hardcoded prompt, and replies to the sender with the model's response.

See README.md for setup (Gmail OAuth credentials + Gemini API key).
"""

import base64
import logging
import re
import os
import sys
import time
from email.mime.text import MIMEText
from pathlib import Path

from dotenv import load_dotenv
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from google import genai

# Anchor every relative path to this script's own folder, not the current
# working directory — that way it doesn't matter whether you run this from
# IntelliJ, a terminal opened elsewhere, or a double-click: credentials.json,
# .env and token.json are always read/written next to main.py itself.
BASE_DIR = Path(__file__).resolve().parent

load_dotenv(BASE_DIR / ".env")

# ---------------------------------------------------------------------------
# Logging - shown in the terminal immediately AND saved to bot.log
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-7s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(BASE_DIR / "bot.log", encoding="utf-8"),
    ],
)
for noisy in ("googleapiclient", "google_auth_oauthlib", "httpx", "google_genai"):
    logging.getLogger(noisy).setLevel(logging.WARNING)
log = logging.getLogger("emailbot")

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

# The instruction prepended to every incoming email before it goes to the model.
# Edit this to whatever behavior you want the auto-responder to have.
HARDCODED_PROMPT = (
    "You are an email auto-responder. Read the email below and write a "
    "concise, polite, helpful reply. Do not include a subject line or "
    "greeting like 'Dear X' unless appropriate; just write the reply body.\n\n"
    "--- INCOMING EMAIL ---\n"
)

SCOPES = [
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/gmail.send",
]

MY_EMAIL = os.environ.get("MY_EMAIL", "").lower().strip()
POLL_INTERVAL_SECONDS = int(os.environ.get("POLL_INTERVAL_SECONDS", "60"))
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.8-flash")
LABEL_NAME = "LLM-Processed"

MAX_BOT_REPLIES_PER_THREAD = int(os.environ.get("MAX_BOT_REPLIES_PER_THREAD", "5"))

# Senders containing any of these are never replied to.
NO_REPLY_SENDERS = ("noreply", "no-reply", "donotreply", "do-not-reply", "mailer-daemon", "postmaster")

# Only unread inbox mail that hasn't already been labeled processed.
QUERY = f"is:unread -label:{LABEL_NAME}"

POLICY_FILE = BASE_DIR / "company_policy.md"
COMPANY_POLICY = POLICY_FILE.read_text(encoding="utf-8") if POLICY_FILE.exists() else ""

CREDS_FILE = BASE_DIR / "credentials.json"
TOKEN_FILE = BASE_DIR / "token.json"

if not GEMINI_API_KEY:
    sys.exit("GEMINI_API_KEY is not set (check your .env file).")
if not MY_EMAIL:
    sys.exit("MY_EMAIL is not set (check your .env file) — needed for loop prevention.")

gemini_client = genai.Client(api_key=GEMINI_API_KEY)


# ---------------------------------------------------------------------------
# Gmail auth
# ---------------------------------------------------------------------------

def get_gmail_service():
    creds = None
    if os.path.exists(TOKEN_FILE):
        creds = Credentials.from_authorized_user_file(TOKEN_FILE, SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            if not os.path.exists(CREDS_FILE):
                sys.exit(
                    f"Missing {CREDS_FILE}. Download OAuth client credentials "
                    "from Google Cloud Console (see README step 1)."
                )
            flow = InstalledAppFlow.from_client_secrets_file(CREDS_FILE, SCOPES)
            creds = flow.run_local_server(port=0)
        with open(TOKEN_FILE, "w") as f:
            f.write(creds.to_json())
    return build("gmail", "v1", credentials=creds)


def get_or_create_label(service, name):
    labels = service.users().labels().list(userId="me").execute().get("labels", [])
    for label in labels:
        if label["name"] == name:
            return label["id"]
    created = (
        service.users()
        .labels()
        .create(userId="me", body={"name": name, "labelListVisibility": "labelShow", "messageListVisibility": "show"})
        .execute()
    )
    return created["id"]


# ---------------------------------------------------------------------------
# Email parsing helpers
# ---------------------------------------------------------------------------

def get_header(headers, name):
    for h in headers:
        if h["name"].lower() == name.lower():
            return h["value"]
    return ""


def extract_plain_text(payload):
    """Recursively walk the MIME structure for a text/plain part."""
    if payload.get("mimeType") == "text/plain" and "data" in payload.get("body", {}):
        return base64.urlsafe_b64decode(payload["body"]["data"]).decode("utf-8", errors="replace")

    for part in payload.get("parts", []) or []:
        text = extract_plain_text(part)
        if text:
            return text
    return ""


def strip_quoted_text(text):
    """Remove the quoted earlier email that mail clients add under a reply."""
    text = re.split(r"\n[^\n]*On .{0,200}?wrote:\s*\n", text, maxsplit=1, flags=re.S)[0]
    lines = [ln for ln in text.splitlines() if not ln.lstrip().startswith(">")]
    return "\n".join(lines).strip()


def get_thread_context(service, thread_id, current_msg_id):
    """
    Looks at the whole conversation and returns:
      - already_answered: we've already replied AFTER this message
      - my_reply_count:   how many replies the bot has sent in this thread
      - history:          earlier messages as text, for Gemini to use as context
    """
    thread = service.users().threads().get(userId="me", id=thread_id, format="full").execute()
    messages = sorted(thread.get("messages", []), key=lambda m: int(m.get("internalDate", 0)))

    current_time = next(int(m["internalDate"]) for m in messages if m["id"] == current_msg_id)
    my_reply_count = 0
    already_answered = False
    history = []

    for m in messages:
        sender = get_header(m["payload"]["headers"], "From")
        from_me = MY_EMAIL in sender.lower()
        when = int(m.get("internalDate", 0))
        if from_me:
            my_reply_count += 1
            if when > current_time:
                already_answered = True
        if when < current_time:
            body = strip_quoted_text(extract_plain_text(m["payload"]))[:2000]
            who = "US (the auto-responder)" if from_me else sender
            history.append(f"From: {who}\n{body}")

    return already_answered, my_reply_count, "\n\n".join(history)


# ---------------------------------------------------------------------------
# Core logic
# ---------------------------------------------------------------------------

BUSY_CODES = (429, 500, 503, 504)
RETRY_WAITS_SECONDS = [5, 15, 30]

_fallback_models = None
_current_model = None   # the model that last worked - tried first next time
_dead_models = set()    # models that returned 404 (not available to this key)


def get_fallback_models():
    """Other 'flash' models this API key can use, tried if the main one stays busy."""
    global _fallback_models
    if _fallback_models is None:
        _fallback_models = []
        try:
            for m in gemini_client.models.list():
                name = (m.name or "").removeprefix("models/")
                actions = getattr(m, "supported_actions", None) or []
                if ("flash" in name and name != GEMINI_MODEL
                        and "generateContent" in actions
                        and not any(x in name for x in ("image", "tts", "audio", "live", "embedding"))):
                    _fallback_models.append(name)
        except Exception as e:
            log.warning(f"Couldn't list backup models: {e}")
    return _fallback_models


def build_prompt(email_body, history=""):
    if history:
        email_body = (
            "(This is a follow-up in an ongoing conversation. Use the earlier "
            "messages for context, answer the NEW message, and don't repeat "
            "information already given unless asked.)\n\n"
            "--- EARLIER MESSAGES IN THIS CONVERSATION (oldest first) ---\n"
            + history + "\n--- END OF EARLIER MESSAGES ---\n\n"
            "--- NEW MESSAGE TO REPLY TO ---\n" + email_body
        )
    if COMPANY_POLICY:
        return (
            "You are the email auto-responder for the company described in the "
            "policy below. Base every reply ONLY on this policy and follow its "
            "rules for automated replies exactly.\n\n"
            "--- COMPANY POLICY ---\n" + COMPANY_POLICY + "\n--- END OF POLICY ---\n\n"
            + HARDCODED_PROMPT + email_body
        )
    return HARDCODED_PROMPT + email_body


def _generate(model, email_body, history=""):
    response = gemini_client.models.generate_content(
        model=model,
        contents=build_prompt(email_body, history),
    )
    return (response.text or "").strip()


def _is_busy(err):
    code = getattr(err, "code", None) or getattr(err, "status_code", None)
    return code in BUSY_CODES or "UNAVAILABLE" in str(err) or "RESOURCE_EXHAUSTED" in str(err)


def ask_llm(email_body: str, history: str = "") -> str:
    global _current_model
    model = _current_model or GEMINI_MODEL

    # 1) Try the current model, waiting and retrying if Gemini is overloaded.
    for attempt, wait in enumerate([0] + RETRY_WAITS_SECONDS):
        if wait:
            log.warning(f"Gemini is busy - waiting {wait}s and retrying ({attempt}/{len(RETRY_WAITS_SECONDS)})...")
            time.sleep(wait)
        try:
            log.info(f"Asking Gemini ({model}) to write a reply...")
            return _generate(model, email_body, history)
        except Exception as e:
            if not _is_busy(e):
                raise
            last_error = e

    # 2) Still busy: try other flash models once each.
    for backup in [GEMINI_MODEL] + get_fallback_models():
        if backup == model or backup in _dead_models:
            continue
        log.warning(f"Trying backup model {backup}...")
        try:
            reply = _generate(backup, email_body, history)
            _current_model = backup
            log.info(f"Switched to {backup} - will use it first from now on")
            return reply
        except Exception as e:
            if "404" in str(e) or "NOT_FOUND" in str(e):
                _dead_models.add(backup)
            last_error = e
    raise last_error


def send_reply(service, to_addr, subject, body_text, thread_id, in_reply_to_msg_id):
    if not subject.lower().startswith("re:"):
        subject = "Re: " + subject

    msg = MIMEText(body_text)
    msg["To"] = to_addr
    msg["Subject"] = subject
    if in_reply_to_msg_id:
        msg["In-Reply-To"] = in_reply_to_msg_id
        msg["References"] = in_reply_to_msg_id

    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
    service.users().messages().send(
        userId="me", body={"raw": raw, "threadId": thread_id}
    ).execute()


def process_message(service, label_id, msg_meta):
    msg_id = msg_meta["id"]
    msg = service.users().messages().get(userId="me", id=msg_id, format="full").execute()
    headers = msg["payload"]["headers"]

    from_header = get_header(headers, "From")
    if MY_EMAIL in from_header.lower():
        # Never reply to ourselves.
        log.info(f"Skipping - sent by me ({from_header})")
        mark_processed(service, label_id, msg_id)
        return

    if any(x in from_header.lower() for x in NO_REPLY_SENDERS):
        # Automated senders (Google, newsletters, bounces) - nobody reads replies.
        log.info(f"Skipping - automated sender ({from_header})")
        mark_processed(service, label_id, msg_id)
        return

    thread_id = msg["threadId"]
    already_answered, my_reply_count, history = get_thread_context(service, thread_id, msg_id)
    if already_answered:
        log.info(f"Skipping - already answered this message ({from_header})")
        mark_processed(service, label_id, msg_id)
        return
    if my_reply_count >= MAX_BOT_REPLIES_PER_THREAD:
        # Safety cap so two bots can't email each other forever.
        log.warning(f"Skipping - already sent {my_reply_count} replies in this thread "
                    f"(limit {MAX_BOT_REPLIES_PER_THREAD}) ({from_header})")
        mark_processed(service, label_id, msg_id)
        return

    subject = get_header(headers, "Subject") or "(no subject)"
    message_id_header = get_header(headers, "Message-ID")
    body = strip_quoted_text(extract_plain_text(msg["payload"])) or "(no plain-text body found)"

    if history:
        log.info(f"Processing follow-up from {from_header} - {subject!r} (reply {my_reply_count + 1} in this conversation)")
    else:
        log.info(f"Processing email from {from_header} - {subject!r}")

    reply_text = ask_llm(body, history)
    send_reply(service, from_header, subject, reply_text, thread_id, message_id_header)
    mark_processed(service, label_id, msg_id)

    log.info(f"Replied to {from_header} ({len(reply_text)} characters)")


def mark_processed(service, label_id, msg_id):
    service.users().messages().modify(
        userId="me",
        id=msg_id,
        body={"addLabelIds": [label_id], "removeLabelIds": ["UNREAD"]},
    ).execute()


def poll_once(service, label_id):
    result = service.users().messages().list(userId="me", q=QUERY, labelIds=["INBOX"]).execute()
    messages = result.get("messages", [])
    if messages:
        log.info(f"Found {len(messages)} new unread email(s)")
    else:
        log.info("No new unread emails (emails already opened/read are ignored)")
    for msg_meta in messages:
        try:
            process_message(service, label_id, msg_meta)
        except HttpError as e:
            log.error(f"Gmail API error on message {msg_meta['id']}: {e}")
        except Exception as e:
            log.error(f"Error processing message {msg_meta['id']}: {e} (will retry next check)")


def main():
    run_once = "--once" in sys.argv
    log.info("Starting email bot...")
    log.info(f"Policy: {'company_policy.md loaded (' + str(len(COMPANY_POLICY)) + ' characters)' if COMPANY_POLICY else 'NOT FOUND - generic replies'}")
    service = get_gmail_service()
    profile = service.users().getProfile(userId="me").execute()
    log.info(f"Connected to Gmail as {profile['emailAddress']}")
    if profile["emailAddress"].lower() != MY_EMAIL:
        log.warning(f"MY_EMAIL in .env ({MY_EMAIL}) doesn't match the logged-in account!")
    label_id = get_or_create_label(service, LABEL_NAME)

    if run_once:
        poll_once(service, label_id)
        return

    log.info(f"Checking every {POLL_INTERVAL_SECONDS}s. Press Ctrl+C to stop.")
    try:
        while True:
            try:
                poll_once(service, label_id)
            except Exception as e:
                # e.g. Wi-Fi dropped - don't crash, just try again next time.
                log.error(f"Couldn't check inbox: {e}")
            time.sleep(POLL_INTERVAL_SECONDS)
    except KeyboardInterrupt:
        log.info("Stopped by user.")


if __name__ == "__main__":
    main()
