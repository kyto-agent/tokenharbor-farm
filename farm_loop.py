#!/usr/bin/env python3
"""Continuous Token Harbor account farm with proxy + email rotation.

Per account:
  1. mint a mail address (tempmail.plus keyless API, or AgentMail API)
  2. signup over HTTP (th_http) on the worker's current proxy; if the network
     needs a CAPTCHA (or SIGNUP_MODE=browser), fall back to farm.mjs
  3. poll the inbox for the verify link
  4. farm.mjs SKIP_SIGNUP=1 VERIFY_URL=... -> verify, login, enable free models,
     create API key, live-test deepseek-v4.1-flash:free, append pool.json

pool_proxy.py hot-reloads pool.json, so new keys join the round-robin keyless
endpoint with no restart.

Environment:
  WORKERS=2                 parallel workers (each its own browser/proxy)
  COUNT=0                   accounts to try before exiting (0 = forever)
  EMAIL_PROVIDER=tempmail_plus   or agentmail (needs AGENTMAIL_API_KEY)
  SIGNUP_MODE=auto          auto | http | browser
  PROXY_MODE=none|file|warp|env
  PROXY_FILE=proxies.txt    lines: host:port  or  http://host:port
  PROXY=                    single proxy when PROXY_MODE=env
  FREE_MODEL=deepseek-v4.1-flash:free
  AGENTMAIL_API_KEY=        for EMAIL_PROVIDER=agentmail
  WARP_DIR=/home/user/warp  for PROXY_MODE=warp

Findings 23 Dec 2026 (see README): Token Harbor returns account_cap for WARP,
Tor and public-proxy exits, and TEMP_LIMIT ("Too many sign-ups with temporary
email addresses from this network") for repeated temp-mail domains on one IP.
A pool of clean residential proxies is what the account_cap error asks for.
"""
import json, os, random, string, subprocess, sys, threading, time
import requests
import tempmail_plus, th_http

DIR = os.path.dirname(os.path.abspath(__file__))
POOL = os.path.join(DIR, "pool.json")
LOG = os.path.join(DIR, "loop.log")
WORKERS = int(os.environ.get("WORKERS", "2"))
COUNT = int(os.environ.get("COUNT", "0"))
EMAIL_PROVIDER = os.environ.get("EMAIL_PROVIDER", "tempmail_plus")
SIGNUP_MODE = os.environ.get("SIGNUP_MODE", "auto")
PROXY_MODE = os.environ.get("PROXY_MODE", "file" if os.environ.get("PROXY_FILE") else "none")
PROXY_FILE = os.environ.get("PROXY_FILE", "")
FREE_MODEL = os.environ.get("FREE_MODEL", "deepseek-v4.1-flash:free")
WARP_DIR = os.environ.get("WARP_DIR", "/home/user/warp")
AGENTMAIL_KEY = os.environ.get("AGENTMAIL_API_KEY", "")

_lock = threading.Lock()
_tried = 0
_created = 0
_proxy_rr = 0
_proxies = []
_wm = None
_base_env = dict(os.environ, FARM_DIR=DIR, FREE_MODEL=FREE_MODEL)


def log(*a):
    line = time.strftime("%H:%M:%S ") + " ".join(str(x) for x in a)
    with _lock:
        with open(LOG, "a") as f:
            f.write(line + "\n")
        print(line, flush=True)


def load_proxies():
    global _proxies
    if PROXY_MODE == "file" and PROXY_FILE:
        lines = []
        with open(PROXY_FILE) as f:
            for l in f:
                l = l.strip()
                if not l or l.startswith("#"):
                    continue
                if "://" not in l:
                    l = "http://" + l.split()[0]
                lines.append(l)
        _proxies = lines
    elif PROXY_MODE == "env":
        _proxies = [os.environ["PROXY"]] if os.environ.get("PROXY") else []


def pick_proxy(idx):
    global _proxy_rr, _wm
    if PROXY_MODE == "warp":
        if _wm is None:
            from warp_pool import WarpManager
            _wm = WarpManager(warp_dir=WARP_DIR, count=WORKERS)
            for i, port, ip in _wm.start_all():
                log("warp", i, "http://127.0.0.1:%d" % port, "->", ip)
        return _wm.proxy(idx % WORKERS)
    if _proxies:
        with _lock:
            p = _proxies[_proxy_rr % len(_proxies)]
            _proxy_rr += 1
        return p
    return None


def rotate_proxy(idx):
    global _wm
    if PROXY_MODE == "warp" and _wm is not None:
        port, ip = _wm.rotate(idx % WORKERS)
        log("warp-rotate", idx, port, "->", ip)
        return _wm.proxy(idx % WORKERS)
    return pick_proxy(idx)


def new_email():
    if EMAIL_PROVIDER == "agentmail":
        if not AGENTMAIL_KEY:
            raise RuntimeError("AGENTMAIL_API_KEY missing")
        name = "kyto-farm-" + "".join(random.choices(string.ascii_lowercase + string.digits, k=8))
        r = requests.post("https://api.agentmail.to/v0/inboxes",
                          json={"username": name, "display_name": "kyto"},
                          headers={"Authorization": "Bearer " + AGENTMAIL_KEY}, timeout=30)
        if r.status_code == 403 and "limit" in r.text.lower():
            # recycle oldest farm inbox
            lst = requests.get("https://api.agentmail.to/v0/inboxes?limit=100",
                               headers={"Authorization": "Bearer " + AGENTMAIL_KEY}, timeout=30).json()
            farms = [i for i in lst.get("inboxes", []) if i.get("inbox_id", "").startswith("kyto-farm-")]
            farms.sort(key=lambda i: i.get("created_at", ""))
            if farms:
                requests.delete("https://api.agentmail.to/v0/inboxes/" + farms[0]["inbox_id"],
                                headers={"Authorization": "Bearer " + AGENTMAIL_KEY}, timeout=30)
                r = requests.post("https://api.agentmail.to/v0/inboxes",
                                  json={"username": name, "display_name": "kyto"},
                                  headers={"Authorization": "Bearer " + AGENTMAIL_KEY}, timeout=30)
        r.raise_for_status()
        return r.json()["inbox_id"]
    return tempmail_plus.new_address()


def wait_verify_link(email, timeout=200):
    if EMAIL_PROVIDER == "agentmail":
        end = time.time() + timeout
        while time.time() < end:
            r = requests.get(f"https://api.agentmail.to/v0/inboxes/{email}/messages?limit=5",
                             headers={"Authorization": "Bearer " + AGENTMAIL_KEY}, timeout=30)
            for m in (r.json().get("messages") or []):
                mid = m.get("message_id")
                if not mid:
                    continue
                mr = requests.get(f"https://api.agentmail.to/v0/inboxes/{email}/messages/{mid}",
                                  headers={"Authorization": "Bearer " + AGENTMAIL_KEY}, timeout=30).json()
                txt = (mr.get("text") or "") + (mr.get("extractedText") or "") + (mr.get("preview") or "")
                import re
                mm = re.search(r"https://tokenharbor\.ai/verify-email\?token=[A-Za-z0-9_\-]+", txt)
                if mm:
                    return mm.group(0)
            time.sleep(4)
        return None
    return tempmail_plus.wait_verify_link(email, timeout=timeout)


def run_farm(env):
    e = dict(_base_env)
    e.pop("SKIP_SIGNUP", None)
    for k, v in env.items():
        if v is None or v == "":
            e.pop(k, None)
        else:
            e[k] = v
    e["DISPLAY"] = e.get("DISPLAY", ":99")
    try:
        p = subprocess.run(["node", os.path.join(DIR, "farm.mjs")], env=e,
                           capture_output=True, text=True, timeout=260)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "farm_timeout"}
    lines = [l for l in (p.stdout or "").strip().splitlines() if l.startswith("{")]
    if lines:
        try:
            return json.loads(lines[-1])
        except Exception:
            pass
    return {"ok": False, "error": ((p.stdout or "") + (p.stderr or ""))[-300:]}


def create_account(wid):
    email = new_email()
    password = "KytoHarbor!" + "".join(random.choices(string.ascii_lowercase + string.digits, k=8)) + "9x"
    proxy = pick_proxy(wid)
    log(wid, "try", email, "proxy", proxy or "direct")
    r = None

    if SIGNUP_MODE in ("auto", "http"):
        res = th_http.signup(email, password, proxy=proxy, timeout=25)
        log(wid, "http-signup", email, res.get("verdict"), res.get("status"))
        if res.get("verdict") == "ACCEPTED":
            r = {"ok": True, "mode": "http"}
        elif res.get("verdict") == "CAPTCHA" and SIGNUP_MODE == "auto":
            log(wid, "http needs captcha, trying browser", email)
        elif res.get("verdict") in ("CAP", "TEMP_LIMIT", "RATE_LIMIT", "CF"):
            rotate_proxy(wid)
            return {"ok": False, "error": res.get("verdict"), "email": email, "proxy": proxy}
        elif SIGNUP_MODE == "http":
            return {"ok": False, "error": res.get("verdict"), "email": email, "proxy": proxy}

    if r is None:
        br = run_farm({"EMAIL": email, "PASS": password, "PROXY": proxy})
        log(wid, "browser-signup", email, br.get("error") or br.get("note") or "ok")
        if br.get("error") in ("account_cap", "temp_email_rate_limit", "rate_limited", "disposable_email_blocked", "captcha_or_challenge"):
            rotate_proxy(wid)
            return {"ok": False, "error": br.get("error"), "email": email, "proxy": proxy}
        if br.get("error") == "login_failed":
            return {"ok": False, "error": "login_failed", "email": email, "proxy": proxy}
        r = br

    link = wait_verify_link(email, timeout=220)
    if not link:
        log(wid, "no verify link for", email)
        return {"ok": False, "error": "no_verify_link", "email": email, "proxy": proxy}
    log(wid, "verify link received", email)

    fin = run_farm({"EMAIL": email, "PASS": password, "VERIFY_URL": link, "SKIP_SIGNUP": "1", "PROXY": proxy})
    log(wid, "finish", email, "ok" if fin.get("ok") else fin.get("error") or fin.get("note"),
        "live_status", fin.get("live_status"))
    return {"ok": bool(fin.get("ok")), "email": email, "proxy": proxy, "key": fin.get("key"),
            "error": fin.get("error"), "note": fin.get("note")}


def worker(wid):
    global _tried, _created
    while True:
        with _lock:
            if COUNT and _tried >= COUNT:
                return
            _tried += 1
            n = _tried
        try:
            res = create_account(wid)
        except Exception as e:
            res = {"ok": False, "error": repr(e)[:200]}
        with _lock:
            if res.get("ok"):
                _created += 1
                log("SUCCESS", f"{_created} created", res.get("email"), res.get("key", "")[:14])
            else:
                log(wid, "fail", res.get("error"))
        time.sleep(2)


def main():
    if not os.path.exists(POOL):
        json.dump({"accounts": []}, open(POOL, "w"))
        os.chmod(POOL, 0o600)
    load_proxies()
    if PROXY_MODE == "file" and not _proxies:
        log("PROXY_MODE=file but PROXY_FILE empty; exiting")
        sys.exit(1)
    log(f"farm start workers={WORKERS} count={COUNT or 'forever'} email={EMAIL_PROVIDER} signup={SIGNUP_MODE} proxy={PROXY_MODE}")
    ts = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(1, WORKERS + 1)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    log(f"done tried={_tried} created={_created}")


if __name__ == "__main__":
    main()
