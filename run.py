#!/usr/bin/env python3
"""Lead Gen Engine - command line.

  python run.py start              engine + dashboard (http://127.0.0.1:5050)
  python run.py import leads.csv   add leads from a CSV
  python run.py status             print pipeline counts
  python run.py check-inboxes      test SMTP login for every inbox
  python run.py relaunch           retry all failed leads
  python run.py demo               safe demo with fake leads (dry run)
"""
import argparse
import csv
import os
import random
import smtplib
import sys

from leadgen import config as C
from leadgen.db import DB
from leadgen.engine import Engine, relaunch_failed
from leadgen.importer import import_csv

HERE = os.path.dirname(os.path.abspath(__file__))


def open_all(cfg_path):
    cfg = C.load(cfg_path)
    return cfg, DB(cfg["database"])


def cmd_start(args):
    cfg, db = open_all(args.config)
    if args.on:
        db.set_setting("running", "1")
    from leadgen.web import create_app
    Engine(cfg, db).start_thread()
    per_day, per_month = C.monthly_capacity(cfg)
    print(f"Capacity at full warmup: {per_day}/day, ~{per_month:,}/month")
    print(f"Dashboard: http://{cfg['web']['host']}:{cfg['web']['port']}")
    create_app(cfg, db).run(host=cfg["web"]["host"], port=cfg["web"]["port"],
                            debug=False, use_reloader=False)


def cmd_import(args):
    cfg, db = open_all(args.config)
    import_csv(db, args.csv)


def cmd_status(args):
    cfg, db = open_all(args.config)
    for k, v in db.counts().items():
        print(f"{k:>13}: {v}")
    print(f"{'running':>13}: {db.is_running()}   dry_run: {cfg['dry_run']}")


def cmd_check(args):
    cfg, _ = open_all(args.config)
    ok = True
    for ib in cfg["inboxes"]:
        try:
            if ib["smtp_port"] == 465:
                s = smtplib.SMTP_SSL(ib["smtp_host"], 465, timeout=20)
            else:
                s = smtplib.SMTP(ib["smtp_host"], ib["smtp_port"], timeout=20)
                s.starttls()
            with s:
                s.login(ib.get("username", ib["email"]), ib["password"])
            print(f"OK    {ib['email']}")
        except Exception as e:
            ok = False
            print(f"FAIL  {ib['email']}: {e}")
    sys.exit(0 if ok else 1)


def cmd_relaunch(args):
    _, db = open_all(args.config)
    relaunch_failed(db)


DEMO_CFG = """dry_run: true
database: "data/demo.db"
outbox_dir: "data/demo_outbox"
sender:
  from_name: "Demo Sender"
  company_name: "Demo Co"
  postal_address: "123 Demo Street, Bengaluru, India"
  send_days: [0,1,2,3,4,5,6]
  window_start: "00:00"
  window_end: "23:59"
  min_gap_seconds: 2
  max_gap_seconds: 6
warmup: {start_per_day: 5, increase_per_day: 2}
inboxes:
%s
sequence:
  - subject: "quick question, {first_name}"
    body: |
      Hi {first_name},

      {icebreaker}

      We help {industry} teams like {company} book more meetings without hiring SDRs.

      Worth a 15-minute call next week?
  - wait_days: 3
    body: "Hi {first_name}, bumping this in case it got buried."
verification: {mode: "trust", accept: ["valid"]}
personalization:
  enabled: false
  fallback: "Saw that {company} is growing its {industry} team in {city} - congrats on the momentum."
reply_tracking: {enabled: false}
engine: {tick_seconds: 3, max_retries: 2, batch_size: 50}
web: {host: "127.0.0.1", port: 5050}
"""


def cmd_demo(args):
    random.seed(7)
    inboxes = "\n".join(
        f'  - {{email: "alex{i}@outreach-demo{(i - 1) // 2 + 1}.test", smtp_host: "localhost", daily_cap: 25}}'
        for i in range(1, 21))
    cfg_path = os.path.join(HERE, "config.demo.yaml")
    with open(cfg_path, "w") as f:
        f.write(DEMO_CFG % inboxes)
    first = ["Aarav", "Priya", "Rohan", "Sneha", "Vikram", "Ananya", "Karan", "Meera", "Arjun",
             "Isha", "Dev", "Nisha", "Rahul", "Tanvi", "Aditya", "Kavya"]
    cos = ["Northwind", "Bluepeak", "Ledgerly", "Cartwise", "Finch Labs", "Orbit HR", "Stackmint",
           "Brightpath", "Kitepay", "Hivecraft", "Nimbus Ops", "Fernway"]
    inds = ["SaaS", "fintech", "e-commerce", "logistics", "HR tech", "edtech"]
    cities = ["Bengaluru", "Mumbai", "Pune", "Delhi", "Hyderabad", "Chennai"]
    csv_path = os.path.join(HERE, "data", "demo_leads.csv")
    os.makedirs(os.path.dirname(csv_path), exist_ok=True)
    with open(csv_path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["First Name", "Last Name", "Title", "Company", "Email", "Website",
                    "City", "Industry", "Email Status"])
        for i in range(args.n):
            fn = random.choice(first)
            co = random.choice(cos) + f" {i}"
            dom = co.lower().replace(" ", "") + ".test"
            status = "verified" if random.random() > 0.08 else "invalid"
            w.writerow([fn, "Demo", random.choice(["Founder", "CEO", "Head of Sales"]), co,
                        f"{fn.lower()}@{dom}", dom, random.choice(cities),
                        random.choice(inds), status])
    cfg, db = open_all(cfg_path)
    import_csv(db, csv_path)
    print(f"\nDemo ready. Run:  python run.py --config config.demo.yaml start --on")


def main():
    p = argparse.ArgumentParser(description="Lead Gen Engine")
    p.add_argument("--config", default=os.path.join(HERE, "config.yaml"))
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("start"); s.add_argument("--on", action="store_true",
                                                help="switch the engine on at launch")
    s.set_defaults(fn=cmd_start)
    s = sub.add_parser("import"); s.add_argument("csv"); s.set_defaults(fn=cmd_import)
    sub.add_parser("status").set_defaults(fn=cmd_status)
    sub.add_parser("check-inboxes").set_defaults(fn=cmd_check)
    sub.add_parser("relaunch").set_defaults(fn=cmd_relaunch)
    s = sub.add_parser("demo"); s.add_argument("-n", type=int, default=300)
    s.set_defaults(fn=cmd_demo)
    args = p.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
