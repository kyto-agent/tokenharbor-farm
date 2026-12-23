#!/usr/bin/env python3
"""Keyless temporary-mail.net mailbox client + tokenharbor verify link reader."""
import re, time, requests, json
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36"
BASE = "https://temporary-mail.net"
TH = "https://tokenharbor.ai"

TOR = "socks5h://127.0.0.1:9050"

def _session(proxies=None):
    s = requests.Session()
    s.headers.update({"User-Agent": UA})
    if proxies:
        s.proxies = {"http": proxies, "https": proxies}
    return s

def new_mailbox(types=None, timeout=25, proxies=None):
    """Returns dict {email, code, session}."""
    s = _session(proxies)
    s.get(BASE + "/", timeout=timeout)
    s.headers.update({"Referer": BASE + "/"})
    r = s.post(BASE + "/get-mailbox", json={"types": types or ["4"]},
               headers={"Content-Type": "application/json"}, timeout=timeout)
    j = r.json()
    if not j.get("success"):
        raise RuntimeError("get-mailbox: " + r.text[:200])
    email = j["email"]; at = j.get("activate_token", "")
    if at:
        for _ in range(3):
            a = s.post(BASE + "/activate-email", json={"email": email, "source": "homepage", "activate_token": at},
                       headers={"Content-Type": "application/json"}, timeout=timeout)
            if a.status_code == 200:
                break
            time.sleep(2)
        else:
            raise RuntimeError("activate-email: " + a.text[:200])
    r = s.get(BASE + "/", timeout=timeout)
    tags = re.findall(r"<input[^>]*id=['\"]active-mail['\"][^>]*>", r.text)
    if not tags:
        raise RuntimeError("no active-mail input")
    v = re.search(r"value=['\"]([^'\"]*)['\"]", tags[0]); c = re.search(r"data-code=['\"]([^'\"]*)['\"]", tags[0])
    if not v or not c or v.group(1) != email:
        raise RuntimeError("mailbox not active: " + (tags[0][:160]))
    return {"email": email, "code": c.group(1), "session": s}

def get_emails(box, timeout=25):
    s = box.get("session") or _session()
    r = s.post(BASE + "/get-emails?lang=en", json={"email": box["email"], "code": box["code"]},
               headers={"Content-Type": "application/json"}, timeout=timeout)
    if r.status_code != 200:
        return {"error": r.status_code, "text": r.text[:160], "emails": None}
    return r.json()

def mail_html(box, msg_code, timeout=25):
    s = box.get("session") or _session()
    r = s.get(f"{BASE}/mail/view/{msg_code}/", headers={"Referer": BASE + "/"}, timeout=timeout)
    return r.text if r.status_code == 200 else ""

def extract_verify_token(html):
    if not html:
        return None
    h = html.replace("\\u0026", "&").replace("\\u002F", "/").replace("&amp;", "&")
    m = re.search(r"tokenharbor\.ai/verify-email\?token=([A-Za-z0-9_\-]+)", h)
    if m:
        return m.group(1)
    m = re.search(r"verify-email\?token=([A-Za-z0-9_\-]+)", h)
    return m.group(1) if m else None

def verify_link_for(box, msg_code, timeout=25):
    tok = extract_verify_token(mail_html(box, msg_code, timeout=timeout))
    return (f"{TH}/verify-email?token={tok}" if tok else None)

def wait_verify_link(box, timeout=180, interval=6, exclude_codes=()):
    """Poll list; for any Token Harbor message not in exclude_codes, open its view page and pull the token."""
    end = time.time() + timeout
    seen = set(exclude_codes)
    while time.time() < end:
        try:
            d = get_emails(box)
        except Exception:
            time.sleep(interval); continue
        if d.get("error") == 429:
            time.sleep(12); continue
        for m in (d.get("emails") or []):
            code = m.get("Code")
            if not code or code in seen:
                continue
            frm = (m.get("FromEmail") or "").lower()
            subj = (m.get("Subject") or "").lower()
            if not ("tokenharbor" in frm or "token harbor" in subj or "verify" in subj):
                seen.add(code)
                continue
            try:
                link = verify_link_for(box, code)
            except Exception:
                continue
            if link:
                return link
            seen.add(code)
        time.sleep(interval)
    return None
