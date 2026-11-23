"""End-to-end test against a local SMTP server (no internet, no real email)."""
import email, os, sys, tempfile, time, yaml
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from aiosmtpd.controller import Controller
from leadgen import config as C, db as D
from leadgen.db import DB
from leadgen.engine import Engine, relaunch_failed
from leadgen.importer import import_csv
from leadgen.replies import classify, apply
from leadgen import sender as S

received = []
class Handler:
    async def handle_RCPT(self, server, session, envelope, address, rcpt_options):
        if address.startswith("bounce"):
            return "550 5.1.1 User unknown"
        envelope.rcpt_tos.append(address); return "250 OK"
    async def handle_DATA(self, server, session, envelope):
        received.append(email.message_from_bytes(envelope.content)); return "250 OK"

ctl = Controller(Handler(), hostname="127.0.0.1", port=8025); ctl.start()
tmp = tempfile.mkdtemp()
cfg_d = {"dry_run": False, "database": f"{tmp}/t.db", "outbox_dir": f"{tmp}/out",
  "sender": {"send_days": list(range(7)), "window_start": "00:00", "window_end": "23:59",
             "min_gap_seconds": 0, "max_gap_seconds": 0},
  "warmup": {"start_per_day": 3, "increase_per_day": 2},
  "inboxes": [{"email": f"s{i}@mydomain.test", "smtp_host": "127.0.0.1", "smtp_port": 8025,
               "starttls": False, "daily_cap": 25} for i in range(2)],
  "sequence": [{"subject": "hi {first_name}", "body": "{icebreaker}"},
               {"wait_days": 3, "body": "follow up"}],
  "verification": {"mode": "trust", "accept": ["valid"]},
  "personalization": {"enabled": False, "fallback": "Line for {company}."},
  "reply_tracking": {"enabled": False}, "engine": {"tick_seconds": 1, "max_retries": 2, "batch_size": 50}}
open(f"{tmp}/c.yaml", "w").write(yaml.dump(cfg_d))
cfg = C.load(f"{tmp}/c.yaml"); db = DB(cfg["database"])
with open(f"{tmp}/l.csv", "w") as f:
    f.write("email,first name,company,email status\n")
    for i in range(8): f.write(f"p{i}@acme{i}.test,P{i},Acme{i},verified\n")
    f.write("bounce1@x.test,B,Bx,verified\ninfo@role.test,R,Role,verified\n")
    f.write("p0@acme0.test,dupe,dupe,verified\nnot-an-email,a,b,verified\n")
assert import_csv(db, f"{tmp}/l.csv") == 10
db.set_setting("running", "1")
eng = Engine(cfg, db)
for _ in range(6): eng.tick()
c = db.counts(); print("after ticks:", c)
assert c["invalid"] == 1, "role address must be rejected"
sent = db.one("SELECT COUNT(*) n FROM sends")["n"]
assert sent == 6, f"warmup cap 3/inbox x2 = 6 sends today, got {sent}"
print("warmup cap respected:", sent, "sends; SMTP received", len(received))

# bounce handling: force the bounce lead to send next
db.x("UPDATE inbox_usage SET sent=0")
for _ in range(4): eng.tick()
b = db.one("SELECT status FROM leads WHERE email='bounce1@x.test'")["status"]
assert b == "bounced" and db.suppressed("bounce1@x.test"); print("hard bounce -> bounced + suppressed")

# follow-up threading: make first lead's follow-up due
lead = db.one("SELECT * FROM leads WHERE step=1 LIMIT 1")
db.update_lead(lead["id"], next_action_at="2000-01-01T00:00:00+00:00")
db.x("UPDATE inbox_usage SET sent=0")
for _ in range(3): eng.tick()
fu = [m for m in received if m["To"] == lead["email"]]
assert len(fu) == 2 and fu[1]["Subject"].startswith("Re: ") and fu[1]["In-Reply-To"] == lead["thread_message_id"]
assert db.one("SELECT * FROM sends WHERE lead_id=? AND step=1", (lead["id"],))["inbox"] == lead["inbox"]
assert db.one("SELECT status FROM leads WHERE id=?", (lead["id"],))["status"] == "finished"
print("follow-up threaded, same inbox, lead finished")

# reply classification
def mk(frm, subj, body, irt=None, extra=None):
    m = email.message.EmailMessage(); m["From"] = frm; m["Subject"] = subj
    if irt: m["In-Reply-To"] = irt
    for k, v in (extra or {}).items(): m[k] = v
    m.set_content(body); return m
l2 = db.one("SELECT * FROM leads WHERE status='active' LIMIT 1")
k, _ = classify(db, mk(l2["email"], "Automatic reply: away", "I'm on leave", extra={"Auto-Submitted": "auto-replied"})); assert k == "ooo"
k, ld = classify(db, mk("someone@else.test", "Re: hi", "Sure, let's talk Tuesday", irt=l2["thread_message_id"])); assert k == "reply"
apply(db, k, ld); assert db.one("SELECT status FROM leads WHERE id=?", (l2["id"],))["status"] == "replied"
l3 = db.one("SELECT * FROM leads WHERE status='active' LIMIT 1")
k, ld = classify(db, mk(l3["email"], "Re: hi", "Please unsubscribe me.")); assert k == "unsubscribe"
apply(db, k, ld); assert db.suppressed(l3["email"])
l4 = db.one("SELECT * FROM leads WHERE status='active' LIMIT 1")
k, ld = classify(db, mk("MAILER-DAEMON@mx.test", "Undelivered Mail Returned to Sender", f"Final-Recipient: rfc822; {l4['email']}")); assert k == "bounce"
print("reply / OOO / unsubscribe / bounce detection OK")

# SMTP outage -> retries -> failed -> relaunch -> sends
with open(f"{tmp}/l2.csv", "w") as f:
    f.write("email,first name,company,email status\nq1@z1.test,Q,Z1,verified\nq2@z2.test,Q,Z2,verified\n")
import_csv(db, f"{tmp}/l2.csv")
ctl.stop()
db.x("UPDATE inbox_usage SET sent=0")
for _ in range(4):
    eng.pacer.next_ok.clear(); eng.tick()
    db.x("UPDATE leads SET next_action_at=NULL WHERE status='ready'")
    db.x("UPDATE inbox_usage SET sent=0")
print("during outage:", db.counts())
assert db.counts()["failed"] >= 1
ctl = Controller(Handler(), hostname="127.0.0.1", port=8025); ctl.start()
relaunch_failed(db)
for _ in range(3): eng.pacer.next_ok.clear(); eng.tick()
print("after relaunch:", db.counts())
assert db.counts()["failed"] == 0

# crash/resume: new engine object on same DB continues
eng2 = Engine(C.load(f"{tmp}/c.yaml"), DB(cfg["database"]))
eng2.tick(); print("resume with fresh process OK")

# off switch
db.set_setting("running", "0"); before = len(received)
db.x("UPDATE inbox_usage SET sent=0"); eng.tick(); assert len(received) == before
print("off switch stops sending")
ctl.stop(); print("\nALL TESTS PASSED")
