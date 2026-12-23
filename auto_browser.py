#!/usr/bin/env python3
"""Fully automated browser-flow Token Harbor account maker.

temporary-mail.net mailbox (via tor) -> psiphon exit -> cloakbrowser farm.mjs
signup -> read verify mail via tor -> farm.mjs verify+consent+key -> live check.

Usage: auto_browser.py [count] [email]
"""
import json, os, re, subprocess, sys, time, random, uuid
DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, DIR)
os.environ.setdefault("POOL", "/home/user/thfarm/pool.json")
import requests
import psiphon_farm as F
import tnet

SD = "/tmp/acct_cycle"
os.makedirs(SD, exist_ok=True)
FARM_DIR = os.path.join(SD, "farmbrowser")
os.makedirs(FARM_DIR, exist_ok=True)
FARM_LOCK = os.path.join(SD, "farmbrowser.lock")

def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)

def tor_box():
    for i in range(5):
        try:
            box = tnet.new_mailbox(["4"], proxies=tnet.TOR, timeout=30)
            box["session"].proxies = {"http": tnet.TOR, "https": tnet.TOR}
            return box
        except Exception as e:
            log("tnet err", repr(e)[:100]); time.sleep(4)
    return None

def wait_link(box, timeout=180):
    end = time.time() + timeout
    while time.time() < end:
        try:
            d = tnet.get_emails(box, timeout=30)
        except Exception as e:
            log("get_emails err", repr(e)[:80]); time.sleep(5); continue
        if d.get("error") == 429:
            time.sleep(12); continue
        for m in (d.get("emails") or []):
            code = m.get("Code")
            if not code:
                continue
            try:
                link = tnet.verify_link_for(box, code)
            except Exception:
                continue
            if link:
                return link
        time.sleep(5)
    return None

def safe_email(e):
    return re.sub(r"[^a-zA-Z0-9._-]", "_", e)

def run_farm(email, pw, proxy, verify_url=""):
    env = dict(os.environ)
    env.update({"DISPLAY": ":99", "EMAIL": email, "PASS": pw, "PROXY": proxy,
                "FARM_DIR": FARM_DIR, "SKIP_SIGNUP": "1" if verify_url else "",
                "VERIFY_URL": verify_url})
    if not verify_url:
        env.pop("SKIP_SIGNUP", None)
    with open(FARM_LOCK, "w") as lk:
        import fcntl
        fcntl.flock(lk, fcntl.LOCK_EX)
        r = subprocess.run(["node", "farm.mjs"], cwd=DIR, env=env, capture_output=True, text=True, timeout=220)
    out = (r.stdout or "").strip().splitlines()
    js = None
    for line in reversed(out):
        try:
            js = json.loads(line); break
        except Exception:
            continue
    if js is None:
        js = {"ok": False, "error": "no_json", "stderr": (r.stderr or "")[-300:]}
    return js

def add_live(entry):
    F.add_account(entry)
    F.add_to_pool(entry)
    repos = os.path.join(DIR, "pool.json")
    try:
        rp = json.load(open(repos))
        if not any(x.get("email") == entry["email"] for x in rp.get("accounts", [])):
            rp.setdefault("accounts", []).append(entry)
            json.dump(rp, open(repos + ".tmp", "w"), indent=1); os.replace(repos + ".tmp", repos)
    except Exception as e:
        log("repo pool sync err", repr(e)[:80])


def exit_precheck_ok(proxy):
    """Cheap HTTP precheck: True if this exit does not demand a Turnstile human check."""
    s = requests.Session()
    s.proxies = {"http": proxy, "https": proxy}
    s.headers.update({"User-Agent": F.UA})
    try:
        fp = str(uuid.uuid4())
        r = s.get(F.BASE + "/api/auth/signup-precheck?fp=" + fp,
                  headers={"Accept": "application/json", "Referer": F.BASE + "/login?mode=signup"}, timeout=18)
        j = r.json()
        return (not j.get("needCaptcha")), j
    except Exception as e:
        return False, repr(e)[:80]

def one(email=None):
    box = None
    if email is None:
        box = tor_box()
        if not box:
            log("no tnet mailbox"); return False
        email = box["email"]
        log("mailbox", email)
    pw = "KytoHarbor!" + F.rand(8) + "9x"
    t0 = time.time()
    # psiphon exit: retry until farm signup succeeds
    port = random.randint(22000, 27000)
    for attempt in range(45):
        if box is not None and time.time() - t0 > 150:
            box = tor_box()
            if not box:
                log("no fresh tnet mailbox"); return False
            email = box["email"]; t0 = time.time()
            log("refreshed mailbox", email)
        p, proxy, ip, region = F.start_psiphon(9100 + random.randint(0, 9999), port)
        port = port + 10 if port < 27500 else 22000
        try:
            if not ip:
                log("no exit"); continue
            asn = F.exit_asn(ip)
            if any(b in asn for b in F.BAD_ASN):
                log("bad asn", asn.split(" ")[0]); continue
            okp, info = exit_precheck_ok(proxy)
            if not okp:
                log("exit", region, ip, asn.split(" ")[0], "needs captcha, rotate", str(info)[:60])
                continue
            log("exit", region, ip, asn.split(" ")[0], "precheck clean")
            js = run_farm(email, pw, proxy)
            log("signup", email, js.get("ok"), js.get("note") or js.get("error"), "status", js.get("live_status"))
            note = (js.get("note") or "") + " " + json.dumps(js)
            if "existing account" in (js.get("note") or ""):
                log("existing account", email); return False
            # must have actually signed up before waiting for the verify mail
            if not js.get("ok") and "signed up" not in (js.get("note") or ""):
                if js.get("error") in ("disposable_email_blocked", "temp_email_rate_limit"):
                    log("email rejected", email, js.get("error")); return False
                log("signup failed on this exit, rotate")
                continue
            # wait for verify mail
            if box is None:
                log("need mailbox for non-tnet email"); return False
            link = wait_link(box, timeout=200)
            if not link:
                log("NO_LINK", email); return False
            log("got link", link[:60])
            js2 = run_farm(email, pw, proxy, verify_url=link)
            log("finish", email, js2.get("ok"), js2.get("note") or js2.get("error"), "status", js2.get("live_status"))
            key = js2.get("key") or js.get("key")
            if not key:
                log("NO_KEY", email); return False
            c = requests.get(F.BASE + "/api/cli/free-tier", headers={"Authorization": "Bearer " + key}, timeout=25).json()
            log("cli ft", {k: c.get(k) for k in ("free_unavailable", "used_pct", "activated", "exhausted")})
            entry = {"email": email, "pass": pw, "key": key,
                     "created": time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime()),
                     "verified": True, "live": None, "note": "browser flow via " + ip}
            if c.get("free_unavailable") or c.get("exhausted") or js2.get("live_status") != 200:
                entry["live"] = False; entry["note"] += " flagged"
                F.add_account(entry); log("FLAGGED", email); return False
            entry["live"] = True
            add_live(entry)
            log("LIVE_AND_ADDED", email, "key_last4", key[-4:])
            return True
        except Exception as e:
            log("err", repr(e)[:140])
        finally:
            F.stop_psiphon(p)
    return False

if __name__ == "__main__":
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 1
    em = sys.argv[2] if len(sys.argv) > 2 else None
    ok = 0
    for i in range(n):
        if one(em): ok += 1
        if em: break
    log("DONE ok", ok)
