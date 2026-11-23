"""Email verification stage.

mode "mx"    : free, built in. Checks syntax, role addresses and that the
               domain accepts mail (MX record). It does NOT prove the mailbox
               exists, so pair it with a verified source (Deepline, Apollo
               'verified' status, Reoon, etc.) for best results.
mode "trust" : only use the status that came with the CSV.
"""
import dns.exception
import dns.resolver

ROLE_PREFIXES = {"info", "admin", "support", "sales", "contact", "hello", "office",
                 "billing", "noreply", "no-reply", "hr", "jobs", "careers", "team",
                 "marketing", "help", "webmaster", "postmaster", "abuse"}

_mx_cache = {}


class TransientError(Exception):
    pass


def mx_status(domain):
    if domain in _mx_cache:
        return _mx_cache[domain]
    try:
        answers = dns.resolver.resolve(domain, "MX", lifetime=8)
        hosts = [str(a.exchange).rstrip(".") for a in answers]
        # RFC 7505 "null MX" (MX 0 .) means the domain accepts no mail
        status = "valid" if any(hosts) else "invalid"
    except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer, dns.resolver.NoNameservers):
        status = "invalid"
    except (dns.exception.Timeout, dns.resolver.LifetimeTimeout) as e:
        raise TransientError(f"DNS timeout for {domain}") from e
    _mx_cache[domain] = status
    return status


def verify_email(email, upstream_status, mode="mx"):
    local, domain = email.split("@", 1)
    if upstream_status in ("invalid", "undeliverable"):
        return "invalid"
    if local.lower() in ROLE_PREFIXES:
        return "role"
    if mode == "trust":
        return upstream_status or "unknown"
    status = mx_status(domain.lower())
    if status == "valid" and upstream_status in ("catch_all", "catch-all", "risky"):
        return "risky"
    return status
