"""Personalization stage: scrape the prospect's website, ask a LOCAL LLM
(Ollama or LM Studio, both free) for one specific first line."""
import re

import requests
from bs4 import BeautifulSoup

from .verify import TransientError

UA = {"User-Agent": "Mozilla/5.0 (compatible; LeadgenResearch/1.0)"}
BANNED = re.compile(r"\b(impressive|amazing|incredible|i hope|hope this|stumbled)\b", re.I)


def website_text(url, limit=2500):
    if not url:
        return ""
    if "://" not in url:
        url = "https://" + url
    try:
        r = requests.get(url, headers=UA, timeout=12)
        r.raise_for_status()
    except requests.RequestException:
        return ""
    soup = BeautifulSoup(r.text, "html.parser")
    for tag in soup(["script", "style", "noscript", "svg", "nav", "footer"]):
        tag.decompose()
    parts = []
    if soup.title and soup.title.string:
        parts.append(soup.title.string.strip())
    meta = soup.find("meta", attrs={"name": "description"})
    if meta and meta.get("content"):
        parts.append(meta["content"].strip())
    parts.append(" ".join(soup.get_text(" ").split()))
    return " ".join(parts)[:limit]


def _clean(line):
    line = line.strip().strip('"').strip("'").strip()
    line = line.split("\n")[0].strip()
    return line


def _valid(line):
    words = len(line.split())
    return 6 <= words <= 40 and not BANNED.search(line) and not line.endswith("?")


def llm_line(pcfg, company, text):
    prompt = pcfg["prompt"].format(company=company or "the company", website_text=text)
    try:
        r = requests.post(
            pcfg["base_url"].rstrip("/") + "/chat/completions",
            headers={"Authorization": f"Bearer {pcfg.get('api_key', 'local')}"},
            json={"model": pcfg["model"], "temperature": 0.4, "max_tokens": 80,
                  "messages": [{"role": "user", "content": prompt}]},
            timeout=pcfg["timeout_seconds"])
        r.raise_for_status()
        return _clean(r.json()["choices"][0]["message"]["content"])
    except (requests.RequestException, KeyError, IndexError, ValueError) as e:
        raise TransientError(f"Local LLM not reachable at {pcfg['base_url']}: {e}") from e


class _Safe(dict):
    def __missing__(self, key):
        return ""


def fallback(pcfg, lead):
    data = _Safe({k: (lead[k] or "") for k in lead.keys()})
    data["company"] = lead["company"] or "your company"
    data["first_name"] = (lead["first_name"] or "there").title()
    return " ".join(pcfg["fallback"].format_map(data).split())


def personalize(pcfg, lead):
    """Returns (line, source). Raises TransientError if the LLM is down."""
    if not pcfg.get("enabled", True):
        return fallback(pcfg, lead), "fallback"
    text = website_text(lead["website"] or lead["domain"])
    if len(text) < 150:
        return fallback(pcfg, lead), "fallback-no-website"
    line = llm_line(pcfg, lead["company"], text)
    if not _valid(line):
        line = _clean(llm_line(pcfg, lead["company"], text))  # one retry
    if not _valid(line):
        return fallback(pcfg, lead), "fallback-bad-output"
    return line, "llm"
