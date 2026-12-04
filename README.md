# cold email engine

i built this to run b2b cold email from my own laptop. no instantly, no smartlead, no monthly fees for the software.

you give it a csv of leads. it checks the emails, writes a first line for each person using an ai model running on your own pc, sends from a bunch of inboxes, follows up, and stops when someone replies.

it can handle around 10k emails a month, but only if you connect enough inboxes (more on that below).

> heads up: it starts in **dry run** mode. nothing actually gets sent. emails just get saved as `.eml` files in `data/outbox/` so you can see exactly what would go out. flip `dry_run: false` in the config when you're ready.

---

## what it does

- **imports leads** from any csv with an email column. apollo exports and deepline output work as they are. duplicates and bad emails get skipped
- **checks emails** before sending. it skips stuff like info@ and sales@, and domains that can't receive mail. if your lead source already verified an email, it uses that
- **writes a first line** for each person. it reads their website and asks a local ai model (ollama or lm studio) for one specific line. it throws out lines like "loved your website". if the ai is off, it uses a backup line
- **sends from multiple inboxes**. new inboxes start slow (5 a day) and go up by 2 a day until they hit 25. it waits 1.5 to 4 min between emails and only sends during the hours you pick
- **follows up** in the same email thread, from the same inbox
- **watches your inbox** every 10 min. a reply stops the follow-ups. "unsubscribe" blocks that person forever. bounces get blocked. out-of-office replies get ignored
- **stops itself** if more than 4% of emails bounce in a week, so your domains don't get wrecked
- **picks up where it left off** if it crashes or you close your laptop. everything gets saved as it goes. it also saves each email *before* sending it, so if it crashes mid-send it won't email the same person twice on restart
- **dry runs don't count.** when you switch to live, anything that only "sent" in dry run gets reset, so nobody skips email 1
- **has a dashboard** at http://127.0.0.1:5050 with an on/off button, stats, and a button to retry leads that failed

---

## setup

you need python 3.10 or newer.

```bash
python -m venv .venv
# windows: .venv\Scripts\activate
# mac/linux: source .venv/bin/activate
pip install -r requirements.txt
```

for the ai first lines, install [ollama](https://ollama.com) and run `ollama pull llama3.1:8b`. lm studio works too, just set `base_url: http://localhost:1234/v1` in the config. if you skip this, it uses the backup line from the config.

## try the demo first

this uses 300 fake leads and 20 fake inboxes. nothing gets sent anywhere.

```bash
python run.py demo
python run.py --config config.demo.yaml start --on
```

open http://127.0.0.1:5050 and watch it go.

## using it for real

1. copy `config.example.yaml` to `config.yaml`. put in your name, address, email sequence and inboxes
2. copy `.env.example` to `.env` and put your inbox passwords in it. for google workspace, use an **app password**, not your normal one
3. make sure your inboxes can log in:
   ```bash
   python run.py check-inboxes
   ```
4. add leads:
   ```bash
   python run.py import leads.csv
   ```
   (you can also upload a csv from the dashboard)
5. start it:
   ```bash
   python run.py start
   ```
   then hit start on the dashboard

other commands:

```bash
python run.py start --on     # start already switched on
python run.py status         # quick counts in the terminal
python run.py relaunch       # retry everything that failed
```

---

## getting to 10k a month

the code isn't what limits you. inboxes are.

| inboxes x 25 a day | per day | per month (22 working days) |
|---|---|---|
| 5 | 125 | ~2,750 |
| 10 | 250 | ~5,500 |
| 20 | 500 | ~11,000 |

some things i learned:

- **don't use your main domain.** buy a few lookalike domains and put 2 or 3 inboxes on each
- set up **spf, dkim and dmarc** on every domain
- give new inboxes about 2 weeks before you push volume. heads up: this only ramps up how much it sends. it's **not** a warmup network that sends emails between inboxes
- keep spam complaints way under 0.3% (that's gmail's limit) and bounces under 2%
- domains and inboxes cost money. that's the real cost of sending 10k a month, not the software

## start it when you log in

- **windows:** task scheduler → create task → trigger "at log on" → run `.venv\Scripts\python.exe` with `run.py start --on`, and set "start in" to this folder
- **mac:** system settings → general → login items → add a small script that runs `cd ~/cold-email-engine && .venv/bin/python run.py start --on`
- **linux:** a `systemd --user` service or an `@reboot` crontab line with the same command

## legal stuff (not legal advice)

every email includes your name, address and a way to unsubscribe, and unsubscribes are honored forever. you're still responsible for following the rules where you and the people you email are: can-spam (us), gdpr (eu/uk), india's dpdp act, etc. only email relevant business stuff to business contacts.

## tests

```bash
python tests/test_e2e.py   # runs against a local fake mail server, no real email
python tests/test_llm.py   # runs against a fake ai server
python tests/test_fixes.py # dry run reset, temporary rejections, crash recovery
```

one thing i haven't tested yet: reply tracking against a real gmail or outlook inbox. it's only been tested with sample emails. if you try it, let me know how it goes.

## files

```
run.py                  commands
config.example.yaml     all the settings
leadgen/engine.py       the main loop, retries, auto-stop
leadgen/sender.py       inbox rotation, slow start, daily limits, threads
leadgen/replies.py      catches replies, bounces, unsubscribes
leadgen/personalize.py  the ai first lines
leadgen/verify.py       email checks
leadgen/web.py          the dashboard
tests/                  tests
```

## thanks

- [@pranavgawai_](https://x.com/pranavgawai_) for catching three real bugs before anyone tried real inboxes: dry runs moving leads ahead, temporary smtp rejections being treated as permanent, and possible double sends after a crash

built with claude. mit license, do whatever you want with it.
