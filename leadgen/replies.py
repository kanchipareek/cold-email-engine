"""Reply tracking over IMAP. Detects human replies (stops the sequence),
unsubscribe requests (suppresses forever), bounces (marks bounced) and
ignores out-of-office auto-replies."""
import email
import imaplib
import re
from email.header import decode_header, make_header
from email.utils import parseaddr

from . import db as D

UNSUB = re.compile(r"\b(unsubscribe|remove me|take me off|stop emailing|do not contact|"
                   r"not interested|opt out)\b", re.I)
OOO = re.compile(r"(out of (the )?office|automatic reply|auto-?reply|away from|on leave|"
                 r"vacation)", re.I)
BOUNCE_FROM = re.compile(r"(mailer-daemon|postmaster|mail delivery)", re.I)
BOUNCE_SUBJ = re.compile(r"(undeliver|delivery status|delivery failure|failure notice|"
                         r"returned mail|could not be delivered)", re.I)
EMAIL_IN_TEXT = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")


def _hdr(msg, name):
    v = msg.get(name)
    if not v:
        return ""
    try:
        return str(make_header(decode_header(v)))
    except Exception:
        return str(v)


def _body(msg, limit=6000):
    parts = []
    for part in msg.walk():
        if part.get_content_type() in ("text/plain", "message/delivery-status"):
            payload = part.get_payload(decode=True)
            if payload:
                parts.append(payload.decode(part.get_content_charset() or "utf-8", "replace"))
            elif part.get_content_type() == "message/delivery-status":
                parts.append(str(part))
    return "\n".join(parts)[:limit]


def classify(db, msg):
    """Returns (kind, lead_row) where kind in reply|unsubscribe|bounce|ooo|None."""
    frm = parseaddr(_hdr(msg, "From"))[1].lower()
    subject = _hdr(msg, "Subject")
    body = _body(msg)

    if BOUNCE_FROM.search(frm) or BOUNCE_SUBJ.search(subject):
        for addr in EMAIL_IN_TEXT.findall(body):
            lead = db.one("SELECT * FROM leads WHERE email=?", (addr.lower(),))
            if lead:
                return "bounce", lead
        return None, None

    lead = None
    refs = (_hdr(msg, "In-Reply-To") + " " + _hdr(msg, "References")).split()
    for ref in refs:
        s = db.one("SELECT lead_id FROM sends WHERE message_id=?", (ref.strip(),))
        if s:
            lead = db.one("SELECT * FROM leads WHERE id=?", (s["lead_id"],))
            break
    if not lead and frm:
        lead = db.one("SELECT * FROM leads WHERE email=?", (frm,))
    if not lead:
        return None, None

    if (msg.get("Auto-Submitted", "no").lower() != "no" or OOO.search(subject)
            or msg.get("X-Autoreply") or msg.get("X-Autorespond")):
        return "ooo", lead
    first_lines = "\n".join(l for l in body.splitlines()[:15] if not l.startswith(">"))
    if UNSUB.search(subject) or UNSUB.search(first_lines):
        return "unsubscribe", lead
    return "reply", lead


def apply(db, kind, lead):
    if kind == "reply":
        if lead["status"] not in (D.REPLIED, D.UNSUBSCRIBED):
            db.update_lead(lead["id"], status=D.REPLIED, next_action_at=None)
            db.log(f"Reply from {lead['email']} ({lead['company']}) - sequence stopped")
    elif kind == "unsubscribe":
        db.update_lead(lead["id"], status=D.UNSUBSCRIBED, next_action_at=None)
        db.suppress(lead["email"], "unsubscribed")
        db.log(f"Unsubscribe from {lead['email']} - added to suppression list")
    elif kind == "bounce":
        db.update_lead(lead["id"], status=D.BOUNCED, next_action_at=None)
        db.suppress(lead["email"], "bounced")
        db.log(f"Bounce for {lead['email']}", "warn")
    elif kind == "ooo":
        db.log(f"Out-of-office from {lead['email']} - ignored, sequence continues")


def poll_inbox(db, inbox):
    key = f"imap_last_uid:{inbox['email']}"
    last_uid = int(db.get_setting(key, "0"))
    host = inbox.get("imap_host")
    if not host:
        return 0
    m = imaplib.IMAP4_SSL(host, inbox["imap_port"], timeout=30)
    try:
        m.login(inbox.get("username", inbox["email"]), inbox["password"])
        m.select("INBOX", readonly=True)
        typ, data = m.uid("search", None, f"UID {last_uid + 1}:*")
        uids = [int(u) for u in (data[0] or b"").split() if int(u) > last_uid]
        handled = 0
        for uid in uids:
            typ, msgdata = m.uid("fetch", str(uid), "(BODY.PEEK[])")
            if not msgdata or not msgdata[0]:
                continue
            msg = email.message_from_bytes(msgdata[0][1])
            kind, lead = classify(db, msg)
            if kind:
                apply(db, kind, lead)
                handled += 1
            db.set_setting(key, uid)
        return handled
    finally:
        try:
            m.logout()
        except Exception:
            pass
