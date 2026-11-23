"""Local dashboard: status, per-inbox usage, capacity, on/off switch,
CSV upload, relaunch failed leads, live event log."""
import os
import tempfile

from flask import Flask, jsonify, redirect, render_template_string, request

from . import db as D
from .config import monthly_capacity
from .engine import relaunch_failed
from .importer import import_csv
from .sender import inbox_cap_today, sent_today

PAGE = r"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Lead Gen Engine</title>
<style>
:root{--bg:#0d1117;--card:#161b22;--line:#30363d;--txt:#e6edf3;--mut:#8b949e;
--ok:#3fb950;--warn:#d29922;--bad:#f85149;--acc:#58a6ff}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--txt);
font:14px/1.45 -apple-system,Segoe UI,Roboto,sans-serif}
header{display:flex;align-items:center;gap:14px;padding:14px 22px;border-bottom:1px solid var(--line)}
h1{font-size:17px;margin:0;font-weight:600}.pill{padding:3px 10px;border-radius:99px;font-size:12px;font-weight:600}
.on{background:#1f3d2a;color:var(--ok)}.off{background:#3d1f1f;color:var(--bad)}.dry{background:#3d321f;color:var(--warn)}
main{padding:20px 22px;display:grid;gap:18px;max-width:1300px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:12px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px}
.k{color:var(--mut);font-size:12px;text-transform:uppercase;letter-spacing:.04em}.v{font-size:24px;font-weight:650;margin-top:4px}
table{width:100%;border-collapse:collapse}th,td{text-align:left;padding:7px 8px;border-bottom:1px solid var(--line);font-size:13px}
th{color:var(--mut);font-weight:500}.bar{height:6px;background:#21262d;border-radius:4px;overflow:hidden;min-width:90px}
.bar i{display:block;height:100%;background:var(--acc)}
button,.btn{background:#21262d;color:var(--txt);border:1px solid var(--line);border-radius:7px;padding:7px 13px;cursor:pointer;font-size:13px}
button.go{background:#238636;border-color:#2ea043}button.stop{background:#da3633;border-color:#f85149}
.row{display:flex;gap:10px;align-items:center;flex-wrap:wrap}.mut{color:var(--mut)}
.log{font:12px/1.5 ui-monospace,Menlo,monospace;max-height:320px;overflow:auto}
.error{color:var(--bad)}.warn{color:var(--warn)}h2{font-size:14px;margin:0 0 10px}
</style></head><body>
<header><h1>Lead Gen Engine</h1>
<span class="pill {{ 'on' if running else 'off' }}">{{ 'RUNNING' if running else 'STOPPED' }}</span>
{% if dry %}<span class="pill dry">DRY RUN - nothing is really sent</span>{% endif %}
<div style="flex:1"></div>
<form method="post" action="/toggle">{% if running %}<button class="stop">Stop</button>{% else %}<button class="go">Start</button>{% endif %}</form>
</header><main>
<div class="grid">
{% for k,v in tiles %}<div class="card"><div class="k">{{k}}</div><div class="v">{{v}}</div></div>{% endfor %}
</div>
<div class="card"><h2>Pipeline</h2><div class="grid">
{% for s,c in counts.items() %}<div><div class="k">{{s}}</div><div class="v" style="font-size:19px">{{c}}</div></div>{% endfor %}
</div></div>
<div class="card"><h2>Inboxes <span class="mut">- capacity {{cap_day}}/day, ~{{cap_month}}/month at full warmup</span></h2>
<table><tr><th>Inbox</th><th>Today</th><th>Cap today (warmup)</th><th>Max cap</th><th>Usage</th><th>State</th></tr>
{% for ib in inboxes %}<tr><td>{{ib.email}}</td><td>{{ib.sent}}</td><td>{{ib.cap}}</td><td>{{ib.max}}</td>
<td><div class="bar"><i style="width:{{ib.pct}}%"></i></div></td>
<td>{% if ib.paused %}<span class="error">paused: {{ib.paused}}</span>
<form method="post" action="/resume-inbox" style="display:inline"><input type="hidden" name="inbox" value="{{ib.email}}"><button>Resume</button></form>
{% elif not ib.enabled %}<span class="mut">disabled</span>{% else %}<span style="color:var(--ok)">ok</span>{% endif %}</td></tr>{% endfor %}
{% if not inboxes %}<tr><td colspan="6" class="mut">No inboxes configured - add them in config.yaml</td></tr>{% endif %}
</table></div>
<div class="card row">
<form method="post" action="/upload" enctype="multipart/form-data" class="row">
<input type="file" name="csv" accept=".csv" required><button>Import leads CSV</button></form>
<form method="post" action="/relaunch"><button>Relaunch failed leads ({{counts['failed']}})</button></form>
</div>
<div class="card"><h2>Recent sends</h2><table><tr><th>When (UTC)</th><th>To</th><th>Company</th><th>Step</th><th>Inbox</th><th>Subject</th></tr>
{% for s in sends %}<tr><td class="mut">{{s.sent_at[5:16].replace('T',' ')}}</td><td>{{s.email}}</td><td>{{s.company}}</td><td>{{s.step+1}}</td><td class="mut">{{s.inbox}}</td><td>{{s.subject}}</td></tr>{% endfor %}
</table></div>
<div class="card"><h2>Event log</h2><div class="log">
{% for e in events %}<div class="{{e.level}}"><span class="mut">{{e.at[5:19].replace('T',' ')}}</span> {{e.message}}</div>{% endfor %}
</div></div>
</main><script>setTimeout(()=>location.reload(),15000)</script></body></html>"""


def create_app(cfg, db):
    app = Flask(__name__)

    def inbox_rows():
        rows = []
        for ib in cfg["inboxes"]:
            cap = inbox_cap_today(db, cfg, ib)
            sent = sent_today(db, cfg, ib["email"])
            st = db.one("SELECT paused_reason FROM inbox_state WHERE inbox=?", (ib["email"],))
            rows.append(dict(email=ib["email"], sent=sent, cap=cap, max=ib["daily_cap"],
                             pct=min(100, int(100 * sent / cap)) if cap else 0,
                             enabled=ib.get("enabled", True),
                             paused=st["paused_reason"] if st else None))
        return rows

    def stats():
        c = db.counts()
        sent_total = db.one("SELECT COUNT(*) n FROM sends")["n"]
        contacted = db.one("SELECT COUNT(DISTINCT lead_id) n FROM sends")["n"]
        replied = c[D.REPLIED]
        bounced = c[D.BOUNCED]
        rate = lambda a, b: f"{100 * a / b:.1f}%" if b else "-"
        return c, [("Emails sent", sent_total), ("Leads contacted", contacted),
                   ("Replies", replied), ("Reply rate", rate(replied, contacted)),
                   ("Bounce rate", rate(bounced, contacted)),
                   ("Suppressed", db.one("SELECT COUNT(*) n FROM suppression")["n"])]

    @app.get("/")
    def index():
        counts, tiles = stats()
        per_day, per_month = monthly_capacity(cfg)
        sends = db.q("SELECT s.*, l.email, l.company FROM sends s JOIN leads l ON l.id=s.lead_id "
                     "ORDER BY s.id DESC LIMIT 15")
        events = db.q("SELECT * FROM events ORDER BY id DESC LIMIT 80")
        return render_template_string(PAGE, running=db.is_running(), dry=cfg["dry_run"],
                                      tiles=tiles, counts=counts, inboxes=inbox_rows(),
                                      cap_day=per_day, cap_month=f"{per_month:,}",
                                      sends=sends, events=events)

    @app.get("/api/status")
    def api_status():
        counts, tiles = stats()
        return jsonify(running=db.is_running(), dry_run=cfg["dry_run"], counts=counts,
                       tiles=dict(tiles), inboxes=inbox_rows())

    @app.post("/toggle")
    def toggle():
        new = "0" if db.is_running() else "1"
        db.set_setting("running", new)
        db.log("Turned ON from dashboard" if new == "1" else "Turned OFF from dashboard")
        return redirect("/")

    @app.post("/upload")
    def upload():
        f = request.files.get("csv")
        if f:
            fd, path = tempfile.mkstemp(suffix=".csv")
            os.close(fd)
            f.save(path)
            try:
                import_csv(db, path)
            except Exception as e:
                db.log(f"Import failed: {e}", "error")
            finally:
                os.remove(path)
        return redirect("/")

    @app.post("/relaunch")
    def relaunch():
        relaunch_failed(db)
        return redirect("/")

    @app.post("/resume-inbox")
    def resume_inbox():
        db.x("UPDATE inbox_state SET paused_reason=NULL WHERE inbox=?", (request.form["inbox"],))
        db.log(f"Inbox {request.form['inbox']} resumed")
        return redirect("/")

    return app
