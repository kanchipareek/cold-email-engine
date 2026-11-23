"""Loads config.yaml and fills in defaults. Inbox passwords are read from
environment variables (or a .env file) so they never sit in the config."""
import os
import yaml

DEFAULTS = {
    "dry_run": True,
    "database": "data/leadgen.db",
    "outbox_dir": "data/outbox",
    "sender": {
        "from_name": "Your Name",
        "company_name": "Your Company",
        "postal_address": "Your business address, City, Country",
        "timezone": "Asia/Kolkata",
        "send_days": [0, 1, 2, 3, 4],          # Mon-Fri
        "window_start": "10:00",
        "window_end": "18:00",
        "min_gap_seconds": 90,                # per inbox
        "max_gap_seconds": 240,
    },
    "warmup": {"start_per_day": 5, "increase_per_day": 2},
    "inboxes": [],
    "sequence": [],
    "verification": {"mode": "mx", "accept": ["valid", "unknown"]},
    "personalization": {
        "enabled": True,
        "base_url": "http://localhost:11434/v1",   # Ollama; LM Studio = http://localhost:1234/v1
        "model": "llama3.1:8b",
        "api_key": "local",
        "timeout_seconds": 90,
        "on_llm_down": "retry",   # or "fallback" to use the fallback line immediately
        "fallback": "I came across {company} and wanted to reach out.",
        "prompt": (
            "You write the first line of a cold email. Using the website text below, "
            "write ONE specific, factual sentence (max 25 words) about {company} that "
            "shows you looked at their business. No flattery words like 'impressive' "
            "or 'amazing'. No greeting. No questions. Output only the sentence.\n\n"
            "Website text:\n{website_text}"),
    },
    "reply_tracking": {"enabled": True, "poll_minutes": 10},
    "engine": {"tick_seconds": 20, "max_retries": 4, "batch_size": 25},
    "web": {"host": "127.0.0.1", "port": 5050},
}


def _merge(base, over):
    out = dict(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def load_dotenv(path=".env"):
    if not os.path.exists(path):
        return
    for line in open(path, encoding="utf-8"):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def load(path="config.yaml"):
    load_dotenv(os.path.join(os.path.dirname(os.path.abspath(path)), ".env"))
    with open(path, encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}
    cfg = _merge(DEFAULTS, raw)
    for ib in cfg["inboxes"]:
        ib.setdefault("daily_cap", 25)
        ib.setdefault("smtp_port", 587)
        ib.setdefault("imap_port", 993)
        ib.setdefault("enabled", True)
        ib["password"] = os.environ.get(ib.get("password_env", ""), "")
    if not cfg["sequence"]:
        raise ValueError("config.yaml needs at least one step under 'sequence'")
    base = os.path.dirname(os.path.abspath(path))
    for key in ("database", "outbox_dir"):
        if not os.path.isabs(cfg[key]):
            cfg[key] = os.path.join(base, cfg[key])
    os.makedirs(os.path.dirname(cfg["database"]), exist_ok=True)
    os.makedirs(cfg["outbox_dir"], exist_ok=True)
    return cfg


def monthly_capacity(cfg, working_days=22):
    """Steady-state capacity once every inbox is past warmup."""
    total = sum(ib["daily_cap"] for ib in cfg["inboxes"] if ib.get("enabled", True))
    return total, total * working_days
