"""Regression tests for: dry runs advancing leads, 4xx treated as permanent,
and duplicate sends after a crash."""
import email, os, sys, tempfile, yaml
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from aiosmtpd.controller import Controller
from leadgen import config as C, db as D
from leadgen.db import DB
from leadgen.engine import Engine
from leadgen.importer import import_csv

received = []
class Handler:
    async def handle_RCPT(self, server, session, envelope, address, rcpt_options):
        if address.startswith("grey"):
            return "450 4.2.0 Greylisted, try again later"
        envelope.rcpt_tos.append(address); return "250 OK"
    async def handle_DATA(self, server, session, envelope):
        received.append(email.message_from_bytes(envelope.content)); return "250 OK"

ctl = Controller(Handler(), hostname="127.0.0.1", port=8026); ctl.start()

def setup(dry_run, tmp=None, leads=()):
    tmp = tmp or tempfile.mkdtemp()
    cfg_d = {"dry_run": dry_run, "database": f"{tmp}/t.db", "outbox_dir": f"{tmp}/out",
      "sender": {"send_days": list(range(7)), "window_start": "00:00", "window_end": "23:59",
                 "min_gap_seconds": 0, "max_gap_seconds": 0},
      "warmup": {"start_per_day": 25, "increase_per_day": 0},
      "inboxes": [{"email": "s0@mydomain.test", "smtp_host": "127.0.0.1", "smtp_port": 8026,
                   "starttls": False, "daily_cap": 25}],
      "sequence": [{"subject": "hi {first_name}", "body": "{icebreaker}"},
                   {"wait_days": 3, "body": "follow up"}],
      "verification": {"mode": "trust", "accept": ["valid"]},
      "personalization": {"enabled": False, "fallback": "Line for {company}."},
      "reply_tracking": {"enabled": False},
      "engine": {"tick_seconds": 1, "max_retries": 3, "batch_size": 50}}
    open(f"{tmp}/c.yaml", "w").write(yaml.dump(cfg_d))
    cfg = C.load(f"{tmp}/c.yaml"); db = DB(cfg["database"])
    if leads:
        with open(f"{tmp}/l.csv", "w") as f:
            f.write("email,first name,company,email status\n")
            for e in leads: f.write(f"{e},X,Co,verified\n")
        import_csv(db, f"{tmp}/l.csv")
    db.set_setting("running", "1")
    return tmp, cfg, db

# --- 1. temporary (4xx) rejection must NOT bounce/suppress -------------------
tmp, cfg, db = setup(False, leads=["grey1@a.test"])
eng = Engine(cfg, db)
for _ in range(3): eng.tick()
lead = db.one("SELECT * FROM leads WHERE email='grey1@a.test'")
assert lead["status"] == "ready", lead["status"]
assert not db.suppressed("grey1@a.test")
assert lead["retries"] == 1 and "Temporary" in lead["last_error"]
assert db.one("SELECT COUNT(*) n FROM sends")["n"] == 0, "refused email must not count as sent"
print("1. 450 greylisting -> retried later, not bounced or suppressed")

# --- 2. crash right after SMTP must not resend --------------------------------
tmp, cfg, db = setup(False, leads=["crash@b.test"])
eng = Engine(cfg, db)
def boom(*a, **k): raise RuntimeError("simulated crash after SMTP accepted the email")
eng._mark_sent = boom
before = len(received)
eng.tick()
assert len(received) == before + 1, "email went out once"
assert db.one("SELECT status FROM leads WHERE email='crash@b.test'")["status"] == "sending"
# "restart": fresh engine on the same database
eng2 = Engine(C.load(f"{tmp}/c.yaml"), DB(cfg["database"]))
eng2.startup()
lead = db.one("SELECT * FROM leads WHERE email='crash@b.test'")
assert lead["status"] == "active" and lead["step"] == 1, dict(lead)
assert db.one("SELECT status FROM sends WHERE lead_id=?", (lead["id"],))["status"] == "unconfirmed"
for _ in range(3): eng2.tick()
assert len([m for m in received if m["To"] == "crash@b.test"]) == 1, "sent twice!"
print("2. crash after send -> recovered as sent, not sent again")

# --- 3. dry run must not move leads forward ------------------------------------
tmp, cfg, db = setup(True, leads=["d1@c.test", "d2@c.test"])
eng = Engine(cfg, db)
for _ in range(3): eng.tick()
assert all(r["step"] == 1 for r in db.q("SELECT step FROM leads")), "dry run should simulate step 1"
tmp, cfg_live, db = setup(False, tmp=tmp)          # flip dry_run off, same database
eng = Engine(cfg_live, db); eng.startup()
rows = db.q("SELECT * FROM leads")
assert all(r["step"] == 0 and r["status"] == "ready" and r["inbox"] is None for r in rows), [dict(r) for r in rows]
assert db.one("SELECT COUNT(*) n FROM sends")["n"] == 0
assert db.one("SELECT COUNT(*) n FROM inbox_usage")["n"] == 0
before = len(received)
for _ in range(3): eng.tick()
assert len(received) == before + 2
assert all(m["Subject"].startswith("hi ") for m in received[-2:]), "live run must start at email 1"
print("3a. dry run -> live: leads start from email 1, usage/warmup reset")

# mixed: real step 1 sent live, then a dry run "sends" step 2 -> back to step 1
lead = db.one("SELECT * FROM leads WHERE email='d1@c.test'")
db.update_lead(lead["id"], next_action_at="2000-01-01T00:00:00+00:00")
tmp, cfg_dry, db = setup(True, tmp=tmp)
eng = Engine(cfg_dry, db)
for _ in range(2): eng.tick()
assert db.one("SELECT step FROM leads WHERE id=?", (lead["id"],))["step"] == 2
tmp, cfg_live, db = setup(False, tmp=tmp)
Engine(cfg_live, db).startup()
l = db.one("SELECT * FROM leads WHERE id=?", (lead["id"],))
assert l["step"] == 1 and l["status"] == "active" and l["thread_message_id"], dict(l)
assert db.one("SELECT sent FROM inbox_usage")["sent"] == 2, "only the 2 real sends count"
print("3b. live -> dry -> live: follow-up is still owed, real usage kept")

ctl.stop(); print("\nALL FIX TESTS PASSED")
