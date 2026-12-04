"""Sending: inbox rotation, warmup ramp, daily caps, sending window,
human-like gaps, threaded follow-ups. In dry_run mode emails are written to
data/outbox as .eml files instead of being sent."""
import os
import random
import smtplib
import time
from datetime import datetime, timedelta, date, timezone
from email.message import EmailMessage
from email.utils import make_msgid, formataddr, formatdate
from zoneinfo import ZoneInfo

from .verify import TransientError


class PermanentRecipientError(Exception):
    pass


class InboxError(Exception):
    """Problem with the sending inbox itself (bad password, blocked)."""


class _Safe(dict):
    def __missing__(self, key):
        return ""


def local_now(cfg):
    return datetime.now(ZoneInfo(cfg["sender"]["timezone"]))


def today(cfg):
    return local_now(cfg).date().isoformat()


def in_window(cfg, at=None):
    s = cfg["sender"]
    at = at or local_now(cfg)
    if at.weekday() not in s["send_days"]:
        return False
    hm = at.strftime("%H:%M")
    return s["window_start"] <= hm < s["window_end"]


def inbox_cap_today(db, cfg, inbox):
    """Warmup ramp: start small, grow daily until the inbox's daily_cap."""
    st = db.one("SELECT first_send_day FROM inbox_state WHERE inbox=?", (inbox["email"],))
    if not st or not st["first_send_day"]:
        days = 0
    else:
        days = (date.fromisoformat(today(cfg)) - date.fromisoformat(st["first_send_day"])).days
    w = cfg["warmup"]
    return min(inbox["daily_cap"], w["start_per_day"] + w["increase_per_day"] * max(days, 0))


def sent_today(db, cfg, inbox_email):
    r = db.one("SELECT sent FROM inbox_usage WHERE inbox=? AND day=?",
               (inbox_email, today(cfg)))
    return r["sent"] if r else 0


def inbox_paused(db, inbox_email):
    r = db.one("SELECT paused_reason FROM inbox_state WHERE inbox=?", (inbox_email,))
    return bool(r and r["paused_reason"])


def remaining_today(db, cfg, inbox):
    if not inbox.get("enabled", True) or inbox_paused(db, inbox["email"]):
        return 0
    return max(0, inbox_cap_today(db, cfg, inbox) - sent_today(db, cfg, inbox["email"]))


def record_send(db, cfg, inbox_email):
    d = today(cfg)
    db.x("INSERT INTO inbox_usage(inbox,day,sent) VALUES(?,?,1) "
         "ON CONFLICT(inbox,day) DO UPDATE SET sent=sent+1", (inbox_email, d))
    db.x("INSERT INTO inbox_state(inbox,first_send_day) VALUES(?,?) "
         "ON CONFLICT(inbox) DO UPDATE SET first_send_day=COALESCE(first_send_day, ?)",
         (inbox_email, d, d))


class Pacer:
    """Keeps a random gap between sends from the same inbox."""
    def __init__(self, cfg):
        self.cfg = cfg
        self.next_ok = {}

    def ready(self, inbox_email):
        return time.time() >= self.next_ok.get(inbox_email, 0)

    def mark(self, inbox_email):
        s = self.cfg["sender"]
        self.next_ok[inbox_email] = time.time() + random.randint(
            s["min_gap_seconds"], s["max_gap_seconds"])


def render(template, lead, cfg):
    data = _Safe({k: (lead[k] or "") for k in lead.keys()})
    data["first_name"] = (lead["first_name"] or "there").strip().title()
    data["sender_name"] = cfg["sender"]["from_name"]
    data["sender_company"] = cfg["sender"]["company_name"]
    return template.format_map(data)


def build_message(cfg, inbox, lead, step_idx):
    seq = cfg["sequence"]
    step = seq[step_idx]
    first_subject = render(seq[0]["subject"], lead, cfg)
    subject = render(step["subject"], lead, cfg) if step.get("subject") else "Re: " + first_subject
    s = cfg["sender"]
    body = render(step["body"], lead, cfg).strip()
    body += (f"\n\n{s['from_name']}\n{s['company_name']}\n{s['postal_address']}\n\n"
             "If this isn't relevant, reply \"unsubscribe\" and I won't contact you again.")
    msg = EmailMessage()
    msg["From"] = formataddr((s["from_name"], inbox["email"]))
    msg["To"] = lead["email"]
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=inbox["email"].split("@")[1])
    msg["List-Unsubscribe"] = f"<mailto:{inbox['email']}?subject=unsubscribe>"
    if step_idx > 0 and lead["thread_message_id"]:
        msg["In-Reply-To"] = lead["thread_message_id"]
        msg["References"] = lead["thread_message_id"]
    msg.set_content(body)
    return msg


def deliver(cfg, inbox, msg):
    if cfg["dry_run"]:
        safe = msg["Message-ID"].strip("<>").replace("@", "_at_").replace("/", "_")
        with open(os.path.join(cfg["outbox_dir"], safe + ".eml"), "wb") as f:
            f.write(bytes(msg))
        return
    try:
        if inbox["smtp_port"] == 465:
            server = smtplib.SMTP_SSL(inbox["smtp_host"], 465, timeout=30)
        else:
            server = smtplib.SMTP(inbox["smtp_host"], inbox["smtp_port"], timeout=30)
            server.ehlo()
            if inbox.get("starttls", True):
                server.starttls()
                server.ehlo()
        with server:
            if inbox.get("password"):
                server.login(inbox.get("username", inbox["email"]), inbox["password"])
            server.send_message(msg)
    except smtplib.SMTPAuthenticationError as e:
        raise InboxError(f"Login failed: {e}") from e
    except smtplib.SMTPRecipientsRefused as e:
        codes = [code for code, _ in e.recipients.values()]
        # 5xx = permanent (no such user). 4xx = temporary (greylisting,
        # mailbox busy, rate limited): retry later, don't block the lead.
        if codes and all(500 <= c < 600 for c in codes):
            raise PermanentRecipientError(str(e)) from e
        raise TransientError(f"Temporary recipient rejection: {e}") from e
    except smtplib.SMTPResponseException as e:
        if 500 <= e.smtp_code < 600 and e.smtp_code not in (552,):
            if e.smtp_code in (550, 551, 553) and b"spam" not in (e.smtp_error or b"").lower():
                raise PermanentRecipientError(f"{e.smtp_code} {e.smtp_error!r}") from e
            raise InboxError(f"{e.smtp_code} {e.smtp_error!r}") from e
        raise TransientError(f"SMTP {e.smtp_code}: {e.smtp_error!r}") from e
    except (smtplib.SMTPException, OSError) as e:
        raise TransientError(f"SMTP connection problem: {e}") from e


def next_action_after(cfg, step_idx_sent):
    seq = cfg["sequence"]
    if step_idx_sent + 1 >= len(seq):
        return None
    days = seq[step_idx_sent + 1].get("wait_days", 3)
    return (datetime.now(timezone.utc) + timedelta(days=days)).isoformat(timespec="seconds")
