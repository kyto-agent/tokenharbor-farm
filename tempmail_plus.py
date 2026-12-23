#!/usr/bin/env python3
"""Keyless client for tempmail.plus inboxes.

The service serves several domains and has no auth on its web API:
  GET https://tempmail.plus/api/mails?email=<addr>
  GET https://tempmail.plus/api/mails/<mail_id>?email=<addr>

Verified 23 Dec 2026: all domains below answered with result:true.
Tokenharbor accepted tempmail.plus/febail.com addresses past its throwaway
check, then applied a per-network temporary-email signup limit.
"""
import json, random, string, time, urllib.parse
import requests

DOMAINS = [
    "tempmail.plus", "mailto.plus", "fexpost.com", "febail.com",
    "fexbox.org", "fronterror.net", "rover.info", "merepost.com", "fextemp.com",
]
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36"
BASE = "https://tempmail.plus"


def new_address(domain=None, length=12):
    domain = domain or random.choice(DOMAINS)
    local = "".join(random.choices(string.ascii_lowercase + string.digits, k=length))
    return f"{local}@{domain}"


def _headers():
    return {"User-Agent": UA, "Accept": "application/json", "X-Requested-With": "XMLHttpRequest", "Referer": BASE + "/"}


def inbox(email, epin=None, limit=20):
    params = {"email": email, "limit": limit}
    if epin:
        params["epin"] = epin
    r = requests.get(f"{BASE}/api/mails", params=params, headers=_headers(), timeout=25)
    r.raise_for_status()
    return r.json()


def get_mail(email, mail_id, epin=None):
    params = {"email": email}
    if epin:
        params["epin"] = epin
    r = requests.get(f"{BASE}/api/mails/{mail_id}", params=params, headers=_headers(), timeout=25)
    r.raise_for_status()
    return r.json()


def mail_text(email, mail_id, epin=None):
    m = get_mail(email, mail_id, epin)
    parts = []
    for k in ("subject", "text", "html", "body"):
        v = m.get(k)
        if isinstance(v, str):
            parts.append(v)
    return "\n".join(parts)


def wait_verify_link(email, timeout=180, interval=4, epin=None):
    """Poll inbox for a Token Harbor verification link. Returns URL or None."""
    end = time.time() + timeout
    seen = set()
    while time.time() < end:
        try:
            data = inbox(email, epin)
        except Exception:
            time.sleep(interval)
            continue
        for m in data.get("mail_list") or []:
            mid = m.get("mail_id")
            if mid in seen:
                continue
            seen.add(mid)
            try:
                txt = mail_text(email, mid, epin)
            except Exception:
                continue
            if "tokenharbor.ai" in txt and "verify-email" in txt:
                import re
                mm = re.search(r"https://tokenharbor\.ai/verify-email\?token=[A-Za-z0-9_\-]+", txt)
                if mm:
                    return mm.group(0)
        time.sleep(interval)
    return None


if __name__ == "__main__":
    addr = new_address()
    print("new:", addr)
    print(json.dumps(inbox(addr), indent=1)[:400])
