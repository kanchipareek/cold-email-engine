"""Imports leads from CSV. Works with Apollo exports, Deepline output, or any
CSV whose headers resemble the names below. Duplicates and suppressed
addresses are skipped automatically."""
import csv
import re
from urllib.parse import urlparse

from .db import now_iso

SYNONYMS = {
    "email": ["email", "emailaddress", "workemail", "businessemail", "email1"],
    "first_name": ["firstname", "first", "givenname"],
    "last_name": ["lastname", "last", "surname", "familyname"],
    "title": ["title", "jobtitle", "position", "role"],
    "company": ["company", "companyname", "organization", "organisation", "account"],
    "website": ["website", "companywebsite", "url", "companyurl", "domain", "companydomain"],
    "city": ["city", "location"],
    "industry": ["industry"],
    "verify_status": ["emailstatus", "verificationstatus", "emailverification", "status"],
}

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[a-z]{2,}$", re.I)


def _norm(h):
    return re.sub(r"[^a-z0-9]", "", (h or "").lower())


def _map_headers(headers):
    normed = {_norm(h): h for h in headers}
    mapping = {}
    for field, names in SYNONYMS.items():
        for n in names:
            if n in normed:
                mapping[field] = normed[n]
                break
    return mapping


def _domain(email, website):
    if website:
        w = website if "://" in website else "http://" + website
        host = urlparse(w).netloc.lower()
        if host:
            return host.removeprefix("www.")
    return email.split("@", 1)[1].lower()


def import_csv(db, path):
    added = skipped_dupe = skipped_bad = skipped_suppressed = 0
    with open(path, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        m = _map_headers(reader.fieldnames or [])
        if "email" not in m:
            raise ValueError(f"No email column found. Headers: {reader.fieldnames}")
        for row in reader:
            get = lambda k: (row.get(m[k]) or "").strip() if k in m else ""
            email = get("email").lower()
            if not EMAIL_RE.match(email):
                skipped_bad += 1
                continue
            if db.suppressed(email):
                skipped_suppressed += 1
                continue
            website = get("website")
            vs = get("verify_status").lower() or None
            # Upstream tools (Apollo/Deepline) may already have verified it.
            if vs in ("verified", "valid", "deliverable"):
                vs = "valid"
            elif vs not in ("invalid", "undeliverable", "catch_all", "catch-all", "risky"):
                vs = None
            cur = db.x(
                "INSERT OR IGNORE INTO leads(email,first_name,last_name,title,company,"
                "domain,website,city,industry,verify_status,status,created_at,updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,'new',?,?)",
                (email, get("first_name"), get("last_name"), get("title"),
                 get("company"), _domain(email, website), website, get("city"),
                 get("industry"), vs, now_iso(), now_iso()))
            if cur.rowcount:
                added += 1
            else:
                skipped_dupe += 1
    msg = (f"Imported {added} leads from {path} "
           f"(duplicates {skipped_dupe}, bad emails {skipped_bad}, "
           f"suppressed {skipped_suppressed})")
    db.log(msg)
    return added
