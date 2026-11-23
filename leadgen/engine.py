r"""The pipeline engine. Each tick it moves leads one stage forward:

  new -> verified -> ready (personalized) -> active (in sequence) -> finished
                \-> invalid                       \-> replied / bounced / unsubscribed

Every transition is saved immediately, so stopping or crashing loses nothing.
Transient failures (DNS timeout, LLM offline, SMTP hiccup) are retried with
exponential backoff; after max_retries a lead is marked failed and can be
relaunched from the dashboard."""
import threading
import time
from datetime import datetime, timedelta, timezone

from . import db as D
from .personalize import personalize, fallback
from .replies import poll_inbox
from .sender import (Pacer, PermanentRecipientError, InboxError, build_message, deliver,
                     in_window, next_action_after, record_send, remaining_today)
from .verify import TransientError, verify_email


def _later(minutes):
    return (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat(timespec="seconds")


class Engine:
    def __init__(self, cfg, db):
        self.cfg = cfg
        self.db = db
        self.pacer = Pacer(cfg)
        self.stop_event = threading.Event()
        self.last_poll = 0

    # --- helpers ----------------------------------------------------------
    def _due(self, status, limit):
        return self.db.q(
            "SELECT * FROM leads WHERE status=? AND (next_action_at IS NULL OR next_action_at<=?) "
            "ORDER BY id LIMIT ?", (status, D.now_iso(), limit))

    def _retry_or_fail(self, lead, err, on_give_up=None):
        retries = lead["retries"] + 1
        if retries > self.cfg["engine"]["max_retries"]:
            if on_give_up:
                on_give_up()
            else:
                self.db.update_lead(lead["id"], status=D.FAILED, last_error=str(err)[:500])
                self.db.log(f"Gave up on {lead['email']}: {err}", "error")
            return
        backoff = 2 ** retries  # 2, 4, 8, 16 minutes
        self.db.update_lead(lead["id"], retries=retries, last_error=str(err)[:500],
                            next_action_at=_later(backoff))

    # --- stages -----------------------------------------------------------
    def stage_verify(self):
        vcfg = self.cfg["verification"]
        for lead in self._due(D.NEW, self.cfg["engine"]["batch_size"]):
            try:
                result = verify_email(lead["email"], lead["verify_status"], vcfg["mode"])
            except TransientError as e:
                self._retry_or_fail(lead, e)
                continue
            ok = result in vcfg["accept"]
            self.db.update_lead(lead["id"], verify_status=result, retries=0,
                                next_action_at=None, last_error=None,
                                status=D.VERIFIED if ok else D.INVALID)

    def stage_personalize(self):
        pcfg = self.cfg["personalization"]
        size = 5 if pcfg.get("enabled", True) else self.cfg["engine"]["batch_size"]
        for lead in self._due(D.VERIFIED, size):  # LLM is slow; small batches
            if self.stop_event.is_set() or not self.db.is_running():
                return
            try:
                line, source = personalize(pcfg, lead)
            except TransientError as e:
                def give_up(lead=lead):
                    self.db.update_lead(lead["id"], icebreaker=fallback(pcfg, lead),
                                        status=D.READY, retries=0, next_action_at=None)
                    self.db.log(f"LLM unavailable, used fallback line for {lead['email']}", "warn")
                if pcfg.get("on_llm_down", "retry") == "fallback":
                    give_up()
                else:
                    self._retry_or_fail(lead, e, on_give_up=give_up)
                continue
            self.db.update_lead(lead["id"], icebreaker=line, status=D.READY, retries=0,
                                next_action_at=None, last_error=None)

    def _pick_inbox(self, lead):
        inboxes = [i for i in self.cfg["inboxes"] if i.get("enabled", True)]
        if lead["inbox"]:  # follow-ups must come from the same inbox (same thread)
            inboxes = [i for i in inboxes if i["email"] == lead["inbox"]]
        candidates = [(remaining_today(self.db, self.cfg, i), i) for i in inboxes
                      if self.pacer.ready(i["email"])]
        candidates = [c for c in candidates if c[0] > 0]
        if not candidates:
            return None
        return max(candidates, key=lambda c: c[0])[1]

    def stage_send(self):
        if not self.cfg["inboxes"] or not in_window(self.cfg):
            return
        # follow-ups first (they are time-sensitive), then new leads
        due = self._due(D.ACTIVE, 50) + self._due(D.READY, 50)
        for lead in due:
            if self.stop_event.is_set() or not self.db.is_running():
                return
            if self.db.suppressed(lead["email"]):
                self.db.update_lead(lead["id"], status=D.UNSUBSCRIBED, next_action_at=None)
                continue
            inbox = self._pick_inbox(lead)
            if not inbox:
                continue
            step = lead["step"]
            msg = build_message(self.cfg, inbox, lead, step)
            try:
                deliver(self.cfg, inbox, msg)
            except PermanentRecipientError as e:
                self.db.update_lead(lead["id"], status=D.BOUNCED, last_error=str(e)[:500])
                self.db.suppress(lead["email"], "hard bounce")
                self.db.log(f"Hard bounce {lead['email']}: {e}", "warn")
                continue
            except InboxError as e:
                self.db.x("INSERT INTO inbox_state(inbox,paused_reason) VALUES(?,?) "
                          "ON CONFLICT(inbox) DO UPDATE SET paused_reason=excluded.paused_reason",
                          (inbox["email"], str(e)[:300]))
                self.db.log(f"Inbox {inbox['email']} paused: {e}", "error")
                continue
            except TransientError as e:
                self._retry_or_fail(lead, e)
                continue
            self.pacer.mark(inbox["email"])
            record_send(self.db, self.cfg, inbox["email"])
            self.db.x("INSERT INTO sends(lead_id,inbox,step,message_id,subject,sent_at,dry_run)"
                      " VALUES(?,?,?,?,?,?,?)", (lead["id"], inbox["email"], step,
                      msg["Message-ID"], msg["Subject"], D.now_iso(), int(self.cfg["dry_run"])))
            nxt = next_action_after(self.cfg, step)
            self.db.update_lead(
                lead["id"], step=step + 1, inbox=inbox["email"], retries=0, last_error=None,
                thread_message_id=lead["thread_message_id"] or msg["Message-ID"],
                status=D.ACTIVE if nxt else D.FINISHED, next_action_at=nxt)
            tag = "[DRY RUN] " if self.cfg["dry_run"] else ""
            self.db.log(f"{tag}Sent step {step + 1} to {lead['email']} via {inbox['email']}")

    def stage_replies(self):
        rcfg = self.cfg["reply_tracking"]
        if self.cfg["dry_run"] or not rcfg["enabled"]:
            return
        if time.time() - self.last_poll < rcfg["poll_minutes"] * 60:
            return
        self.last_poll = time.time()
        for inbox in self.cfg["inboxes"]:
            if not inbox.get("enabled", True) or not inbox.get("imap_host"):
                continue
            try:
                poll_inbox(self.db, inbox)
            except Exception as e:  # keep going on IMAP trouble
                self.db.log(f"Reply check failed for {inbox['email']}: {e}", "warn")

    def safety_check(self):
        """Auto-stop if bounces climb: protects your domains."""
        week_ago = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
        sent = self.db.one("SELECT COUNT(*) c FROM sends WHERE sent_at>=? AND dry_run=0",
                           (week_ago,))["c"]
        bounced = self.db.one("SELECT COUNT(*) c FROM leads WHERE status=? AND updated_at>=?",
                              (D.BOUNCED, week_ago))["c"]
        if sent >= 50 and bounced / sent > 0.04:
            self.db.set_setting("running", "0")
            self.db.log(f"AUTO-STOPPED: bounce rate {bounced/sent:.1%} over 7 days (>4%). "
                        "Clean your list before restarting.", "error")

    # --- loop -------------------------------------------------------------
    def tick(self):
        if not self.db.is_running():
            return
        for stage in (self.stage_replies, self.stage_verify, self.stage_personalize,
                      self.stage_send, self.safety_check):
            try:
                stage()
            except Exception as e:  # a bug in one stage must not kill the engine
                self.db.log(f"{stage.__name__} error: {e!r}", "error")

    def run_forever(self):
        self.db.log("Engine started" + (" in DRY RUN mode" if self.cfg["dry_run"] else ""))
        while not self.stop_event.is_set():
            self.tick()
            self.stop_event.wait(self.cfg["engine"]["tick_seconds"])

    def start_thread(self):
        t = threading.Thread(target=self.run_forever, daemon=True)
        t.start()
        return t


def relaunch_failed(db):
    """Put failed leads back at the last good stage."""
    n = 0
    for lead in db.q("SELECT * FROM leads WHERE status=?", (D.FAILED,)):
        if lead["step"] > 0:
            st = D.ACTIVE
        elif lead["icebreaker"]:
            st = D.READY
        elif lead["verify_status"] in ("valid",):
            st = D.VERIFIED
        else:
            st = D.NEW
        db.update_lead(lead["id"], status=st, retries=0, next_action_at=None, last_error=None)
        n += 1
    db.log(f"Relaunched {n} failed leads")
    return n
