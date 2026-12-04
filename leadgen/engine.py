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
            # Write-ahead: record the attempt BEFORE handing it to SMTP. If we
            # crash mid-send, startup recovery sees the pending row and does
            # not send the same email twice.
            send_id = self.db.x(
                "INSERT INTO sends(lead_id,inbox,step,message_id,subject,sent_at,dry_run,status)"
                " VALUES(?,?,?,?,?,?,?,'pending')", (lead["id"], inbox["email"], step,
                msg["Message-ID"], msg["Subject"], D.now_iso(), int(self.cfg["dry_run"]))).lastrowid
            self.db.update_lead(lead["id"], status=D.SENDING)

            def undo(lead=lead, send_id=send_id):
                # SMTP refused it, so nothing went out: drop the pending row
                self.db.x("DELETE FROM sends WHERE id=?", (send_id,))
                self.db.update_lead(lead["id"], status=lead["status"])
            try:
                deliver(self.cfg, inbox, msg)
            except PermanentRecipientError as e:
                undo()
                self.db.update_lead(lead["id"], status=D.BOUNCED, last_error=str(e)[:500])
                self.db.suppress(lead["email"], "hard bounce")
                self.db.log(f"Hard bounce {lead['email']}: {e}", "warn")
                continue
            except InboxError as e:
                undo()
                self.db.x("INSERT INTO inbox_state(inbox,paused_reason) VALUES(?,?) "
                          "ON CONFLICT(inbox) DO UPDATE SET paused_reason=excluded.paused_reason",
                          (inbox["email"], str(e)[:300]))
                self.db.log(f"Inbox {inbox['email']} paused: {e}", "error")
                continue
            except TransientError as e:
                undo()
                self._retry_or_fail(lead, e)
                continue
            except Exception:
                undo()
                raise
            self.pacer.mark(inbox["email"])
            self._mark_sent(lead, send_id, inbox["email"], step, msg["Message-ID"], "sent")
            tag = "[DRY RUN] " if self.cfg["dry_run"] else ""
            self.db.log(f"{tag}Sent step {step + 1} to {lead['email']} via {inbox['email']}")

    def _mark_sent(self, lead, send_id, inbox_email, step, message_id, status):
        self.db.x("UPDATE sends SET status=? WHERE id=?", (status, send_id))
        record_send(self.db, self.cfg, inbox_email)
        nxt = next_action_after(self.cfg, step)
        self.db.update_lead(
            lead["id"], step=step + 1, inbox=inbox_email, retries=0, last_error=None,
            thread_message_id=lead["thread_message_id"] or message_id,
            status=D.ACTIVE if nxt else D.FINISHED, next_action_at=nxt)

    # --- startup recovery ---------------------------------------------------
    def recover_interrupted_sends(self):
        """Leads left in 'sending' mean we crashed between SMTP and recording
        the result. The email may have gone out, so we assume it did (never
        risk emailing someone twice) and move the lead on."""
        n = 0
        for lead in self.db.q("SELECT * FROM leads WHERE status=?", (D.SENDING,)):
            pending = self.db.one("SELECT * FROM sends WHERE lead_id=? AND status='pending' "
                                  "ORDER BY id DESC LIMIT 1", (lead["id"],))
            if pending:
                self._mark_sent(lead, pending["id"], pending["inbox"], pending["step"],
                                pending["message_id"], "unconfirmed")
                self.db.log(f"Recovered interrupted send to {lead['email']} (step "
                            f"{pending['step'] + 1}): treated as sent so it isn't sent twice", "warn")
            else:
                self.db.update_lead(lead["id"], status=D.ACTIVE if lead["step"] else D.READY)
            n += 1
        return n

    def reset_dry_run_progress(self):
        """Dry-run 'sends' never reached anyone. When running live, put every
        lead back to the step its REAL sends reached, and rebuild inbox usage
        and warmup from real sends only."""
        ids = [r["lead_id"] for r in self.db.q(
            "SELECT DISTINCT lead_id FROM sends WHERE dry_run=1")]
        if not ids:
            return 0
        seq = self.cfg["sequence"]
        reset = 0
        for lid in ids:
            lead = self.db.one("SELECT * FROM leads WHERE id=?", (lid,))
            if not lead or lead["status"] not in (D.ACTIVE, D.FINISHED, D.SENDING, D.FAILED):
                continue
            live = self.db.q("SELECT * FROM sends WHERE lead_id=? AND dry_run=0 ORDER BY step",
                             (lid,))
            true_step = live[-1]["step"] + 1 if live else 0
            if lead["step"] == true_step and lead["status"] != D.SENDING:
                continue
            if true_step == 0:
                status = D.READY if lead["icebreaker"] else (
                    D.VERIFIED if lead["verify_status"] == "valid" else D.NEW)
                self.db.update_lead(lid, step=0, status=status, inbox=None,
                                    thread_message_id=None, next_action_at=None, retries=0)
            else:
                last = datetime.fromisoformat(live[-1]["sent_at"])
                if true_step < len(seq):
                    nxt = (last + timedelta(days=seq[true_step].get("wait_days", 3))
                           ).isoformat(timespec="seconds")
                    status = D.ACTIVE
                else:
                    nxt, status = None, D.FINISHED
                self.db.update_lead(lid, step=true_step, status=status, inbox=live[0]["inbox"],
                                    thread_message_id=live[0]["message_id"],
                                    next_action_at=nxt, retries=0)
            reset += 1
        self.db.x("DELETE FROM sends WHERE dry_run=1")
        self._rebuild_inbox_usage()
        self.db.log(f"Live mode: removed dry-run sends and reset {reset} leads to their real "
                    "progress, so nobody skips an email")
        return reset

    def _rebuild_inbox_usage(self):
        from zoneinfo import ZoneInfo
        tz = ZoneInfo(self.cfg["sender"]["timezone"])
        usage, first = {}, {}
        for r in self.db.q("SELECT inbox, sent_at FROM sends WHERE dry_run=0"):
            day = datetime.fromisoformat(r["sent_at"]).astimezone(tz).date().isoformat()
            usage[(r["inbox"], day)] = usage.get((r["inbox"], day), 0) + 1
            first[r["inbox"]] = min(first.get(r["inbox"], day), day)
        self.db.x("DELETE FROM inbox_usage")
        for (ib, day), n in usage.items():
            self.db.x("INSERT INTO inbox_usage(inbox,day,sent) VALUES(?,?,?)", (ib, day, n))
        self.db.x("UPDATE inbox_state SET first_send_day=NULL")
        for ib, day in first.items():
            self.db.x("INSERT INTO inbox_state(inbox,first_send_day) VALUES(?,?) "
                      "ON CONFLICT(inbox) DO UPDATE SET first_send_day=excluded.first_send_day",
                      (ib, day))

    def startup(self):
        self.recover_interrupted_sends()
        if not self.cfg["dry_run"]:
            self.reset_dry_run_progress()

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
        self.startup()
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
