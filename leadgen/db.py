"""SQLite storage. Every lead's position in the pipeline is persisted, so the
system can be stopped, crash, or reboot and resume exactly where it left off."""
import sqlite3
import threading
from datetime import datetime, timezone

SCHEMA = """
CREATE TABLE IF NOT EXISTS leads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT UNIQUE NOT NULL,
    first_name TEXT, last_name TEXT, title TEXT,
    company TEXT, domain TEXT, website TEXT, city TEXT, industry TEXT,
    status TEXT NOT NULL DEFAULT 'new',
    verify_status TEXT,
    icebreaker TEXT,
    step INTEGER NOT NULL DEFAULT 0,
    inbox TEXT,
    thread_message_id TEXT,
    next_action_at TEXT,
    retries INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    created_at TEXT, updated_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_leads_status ON leads(status, next_action_at);

CREATE TABLE IF NOT EXISTS sends (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lead_id INTEGER, inbox TEXT, step INTEGER,
    message_id TEXT, subject TEXT, sent_at TEXT, dry_run INTEGER,
    status TEXT NOT NULL DEFAULT 'sent'
);
CREATE INDEX IF NOT EXISTS idx_sends_msgid ON sends(message_id);

CREATE TABLE IF NOT EXISTS inbox_usage (
    inbox TEXT, day TEXT, sent INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (inbox, day)
);

CREATE TABLE IF NOT EXISTS inbox_state (
    inbox TEXT PRIMARY KEY, first_send_day TEXT, paused_reason TEXT
);

CREATE TABLE IF NOT EXISTS suppression (
    email TEXT PRIMARY KEY, reason TEXT, added_at TEXT
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT, level TEXT, message TEXT
);

CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
"""

# Pipeline states
NEW, VERIFIED, INVALID, READY, ACTIVE = "new", "verified", "invalid", "ready", "active"
SENDING = "sending"   # email handed to SMTP, result not recorded yet
REPLIED, BOUNCED, UNSUBSCRIBED, FINISHED, FAILED = (
    "replied", "bounced", "unsubscribed", "finished", "failed")
ALL_STATES = [NEW, VERIFIED, INVALID, READY, SENDING, ACTIVE, REPLIED, BOUNCED,
              UNSUBSCRIBED, FINISHED, FAILED]


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class DB:
    def __init__(self, path):
        self.path = path
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(path, check_same_thread=False, timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)
        cols = [r[1] for r in self.conn.execute("PRAGMA table_info(sends)")]
        if "status" not in cols:  # databases created before this column existed
            self.conn.execute("ALTER TABLE sends ADD COLUMN status TEXT NOT NULL DEFAULT 'sent'")
        self.conn.commit()

    def q(self, sql, args=()):
        with self._lock:
            return self.conn.execute(sql, args).fetchall()

    def one(self, sql, args=()):
        rows = self.q(sql, args)
        return rows[0] if rows else None

    def x(self, sql, args=()):
        with self._lock:
            cur = self.conn.execute(sql, args)
            self.conn.commit()
            return cur

    # --- settings -------------------------------------------------------
    def get_setting(self, key, default=None):
        r = self.one("SELECT value FROM settings WHERE key=?", (key,))
        return r["value"] if r else default

    def set_setting(self, key, value):
        self.x("INSERT INTO settings(key,value) VALUES(?,?) "
               "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))

    def is_running(self):
        return self.get_setting("running", "0") == "1"

    # --- events ---------------------------------------------------------
    def log(self, message, level="info"):
        self.x("INSERT INTO events(at,level,message) VALUES(?,?,?)",
               (now_iso(), level, message))
        print(f"[{level}] {message}", flush=True)

    # --- leads ----------------------------------------------------------
    def update_lead(self, lead_id, **fields):
        fields["updated_at"] = now_iso()
        cols = ", ".join(f"{k}=?" for k in fields)
        self.x(f"UPDATE leads SET {cols} WHERE id=?", (*fields.values(), lead_id))

    def suppressed(self, email):
        return self.one("SELECT 1 FROM suppression WHERE email=?",
                        (email.lower(),)) is not None

    def suppress(self, email, reason):
        self.x("INSERT OR IGNORE INTO suppression(email,reason,added_at) VALUES(?,?,?)",
               (email.lower(), reason, now_iso()))

    def counts(self):
        rows = self.q("SELECT status, COUNT(*) c FROM leads GROUP BY status")
        out = {s: 0 for s in ALL_STATES}
        out.update({r["status"]: r["c"] for r in rows})
        return out
