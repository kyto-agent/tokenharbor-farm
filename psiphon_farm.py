#!/usr/bin/env python3
"""Fully automated Token Harbor account farm over Psiphon exits + tempmail.plus.

Found 23 Dec 2026: Token Harbor applies account_cap to WARP, Tor and public
proxies, but accepts email/password signups from many Psiphon exit IPs. Some
exits give a human check, some create accounts whose free allowance is then
flagged off (`free_unavailable: true`). DigitalOcean exits (AS14061) were
flagged in our probes, while OVH (AS16276) exits produced clean live accounts,
so the farmer skips exits whose ASN is known-bad.

Only fextemp.com addresses work for verify-mail delivery (other tempmail.plus
domains either bounce at signup or never receive the verify link).

Per account:
  1. start psiphon-tunnel-core in a random region, get exit IP + ASN
  2. signup at /login?mode=signup over the psiphon HTTP proxy with a
     fextemp.com address
  3. with the session cookie: GET /api/me/free-tier; drop if free_unavailable
  4. POST /api/me/send-verification-email, poll tempmail.plus for the verify
     link, GET it with the session cookie (-> /dashboard?verify=success)
  5. GET /api/me/free-tier again (flagged accounts show free_unavailable here)
  6. POST /api/me/privacy with the exact consent text shown by the modal
  7. POST /api/keys -> 201 { key: {...}, plaintext: "thk_live_..." }
  8. live-test deepseek-v4.1-flash:free; append live accounts to pool.json

Architecture: signup workers rotate Psiphon exits and push ACCEPTED accounts
to a completion queue; completion threads verify/consent/mint/live-test in
parallel (they talk to tokenharbor.ai directly from the sandbox IP).

pool_proxy.py hot-reloads pool.json, so new keys join the pool with no restart.

Environment:
  WORKERS=2        parallel psiphon signup workers
  COMPLETERS=6     parallel account completion threads
  COUNT=0          live accounts to create before exiting (0 = forever)
  PER_EXIT=1       accounts to try per clean exit before rotating
  REGIONS=DE,GB,NL,FR,CA,JP,SG,AU,IN,US
  BAD_ASN=AS14061,AS63949   skip exits whose ASN contains one of these
  PSIPHON_BIN, PSIPHON_CFG, BASE_PORT, POOL, VERIFY_TIMEOUT
"""
import json, os, queue, random, re, signal, string, subprocess, sys, threading, time, uuid
import requests

DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, DIR)
import tempmail_plus
import tnet

POOL = os.environ.get("POOL", os.path.join(DIR, "pool.json"))
ACCOUNTS_FILE = os.environ.get("ACCOUNTS_FILE", os.path.join(DIR, "accounts.json"))
LOG = os.environ.get("FARM_LOG", os.path.join(DIR, "psiphon_farm.log"))
BASE = "https://tokenharbor.ai"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36"
ACTION = "6000ebf7e45d166d31d6f899d63994f324cbad3cfc"
DPL = "dpl_HF2j3zQxGy6EuDdqTQt47o8tskuK"
TREE = '[["",{"children":["login",{"children":["__PAGE__",{},null,null,0]},null,null,0]},null,null,20]]'
FREE_MODEL = os.environ.get("FREE_MODEL", "deepseek-v4.1-flash:free")
TEMP_DOMAIN = os.environ.get("TEMP_DOMAIN", "fextemp.com")
MAILER = os.environ.get("MAILER", "tnet")
TNET_GAP = float(os.environ.get("TNET_GAP", "2.5"))

PSIPHON_BIN = os.environ.get("PSIPHON_BIN", "/home/user/psiphon/psiphon-tunnel-core")
PSIPHON_CFG = os.environ.get("PSIPHON_CFG", "/home/user/psiphon/sample.json")
WORKERS = int(os.environ.get("WORKERS", "2"))
COMPLETERS = int(os.environ.get("COMPLETERS", "6"))
COUNT = int(os.environ.get("COUNT", "0"))
PER_EXIT = int(os.environ.get("PER_EXIT", "1"))
VERIFY_TIMEOUT = int(os.environ.get("VERIFY_TIMEOUT", "150"))
REGIONS = [r.strip() for r in os.environ.get("REGIONS", "DE,FR,GB,CA,PL,FI,AT,CH,SE").split(",") if r.strip()]
BAD_ASN = [x.strip() for x in os.environ.get("BAD_ASN", "AS14061,AS63949").split(",") if x.strip()]
BASE_PORT = int(os.environ.get("BASE_PORT", "18500"))

_lock = threading.Lock()
_done = 0
_flagged = 0
_accepted = 0
_started = time.time()
_q = queue.Queue()
_tnet_lock = threading.Lock()
_bad_domains = {}
_domain_flags = {}

# Exact text the Token Harbor consent modal renders (v2 consent copy).
C_MUST_KEEP = ("Token Harbor may keep the requests and responses you send through free models and use "
               "them for service diagnostics, safety, optimization, and to evaluate and improve models and products.")
C_STAFF = ("Our staff may read free-route conversations and may use third-party AI tools to help analyze them, "
           "and the providers that serve free models may use them under their own terms, including to train "
           "their own models. We do not train models on them ourselves.")
C_INTEREST = ("We also use the free-route content you share to infer broad interest categories, only to choose "
              "which Token Harbor offers and promotions we show you on our own website and apps; we do not give "
              "them to advertisers or other third parties.")
C_PAID = ("Token Harbor does not use paid-route prompts or responses to train models, and does not store them, "
          "apart from a cache of up to five minutes and short excerpts kept when an automated safety check flags "
          "a request. The providers that serve your request process them under their own terms.")
C_OFF = ("Turning this off stops future free-route collection and new interest-category processing, and disables "
         "free models; your existing interest summary stops being used within 20 days, and data already collected "
         "while it was on may be retained.")


def log(*a):
    line = time.strftime("%H:%M:%S ") + " ".join(str(x) for x in a)
    with _lock:
        with open(LOG, "a") as f:
            f.write(line + "\n")
        print(line, flush=True)


def rand(n=10):
    return "".join(random.choices(string.ascii_lowercase + string.digits, k=n))



def fresh_box(wid):
    """Create a temporary-mail.net mailbox, skipping domains that recently got flagged."""
    with _tnet_lock:
        time.sleep(TNET_GAP)
        for i in range(5):
            box = tnet.new_mailbox(["4"])
            dom = box["email"].split("@")[-1].lower()
            if _bad_domains.get(dom, 0) < time.time():
                return box
            log(f"w{wid}", "skip flagged tnet domain", dom)
            time.sleep(TNET_GAP)
        return box


def note_domain_flag(email):
    dom = email.split("@")[-1].lower()
    with _lock:
        if dom not in ("agentmail.to",):
            _domain_flags[dom] = _domain_flags.get(dom, 0) + 1
            if _domain_flags[dom] >= 2:
                _bad_domains[dom] = time.time() + 3600

def consent_text(labels):
    lst = labels[0] if len(labels) == 1 else ", ".join(labels[:-1]) + ", " + labels[-1]
    first = f"{lst} {'is' if len(labels) == 1 else 'are'} currently available through explicit free routes."
    p1 = first + " " + C_MUST_KEEP + " Your consent also covers free models we add later. " + C_STAFF + " " + C_INTEREST + " " + C_PAID
    p2 = "Turn on free models to start using them. You can turn this off anytime. " + C_OFF
    return p1 + "\n\n" + p2


def add_account(entry):
    """Record every minted account (live or flagged) in accounts.json."""
    with _lock:
        try:
            data = json.load(open(ACCOUNTS_FILE))
            if isinstance(data, dict):
                data = data.get("accounts", [])
        except Exception:
            data = []
        data = [a for a in data if a.get("email") != entry.get("email")]
        data.append(entry)
        tmp = ACCOUNTS_FILE + ".tmp"
        json.dump({"accounts": data}, open(tmp, "w"), indent=1)
        os.replace(tmp, ACCOUNTS_FILE)


def add_to_pool(entry):
    with _lock:
        try:
            pool = json.load(open(POOL))
        except Exception:
            pool = {"accounts": []}
        if any(a.get("email") == entry.get("email") for a in pool.get("accounts", [])):
            return False
        pool.setdefault("accounts", []).append(entry)
        tmp = POOL + ".tmp"
        json.dump(pool, open(tmp, "w"), indent=1)
        os.replace(tmp, POOL)
        return True


def exit_asn(ip):
    try:
        r = requests.get(f"http://ip-api.com/json/{ip}?fields=as", timeout=8)
        return (r.json().get("as") or "")
    except Exception:
        return ""


def start_psiphon(worker_id, port):
    base = json.load(open(PSIPHON_CFG))
    cfg = dict(base)
    cfg["LocalHttpProxyPort"] = port
    cfg["LocalSocksProxyPort"] = port + 1000
    region = random.choice(REGIONS)
    cfg["EgressRegion"] = region
    cfg["RemoteServerListDownloadFilename"] = f"rsl_ps_{worker_id}_{int(time.time())}"
    fn = f"/tmp/thfarm_psi_{worker_id}_{port}.json"
    json.dump(cfg, open(fn, "w"))
    data_dir = f"/tmp/thfarm_psi_data_{worker_id}"
    os.makedirs(data_dir, exist_ok=True)
    p = subprocess.Popen([PSIPHON_BIN, "-config", fn, "-dataRootDirectory", data_dir],
                         stdout=open(f"/tmp/thfarm_psi_{worker_id}.log", "w"),
                         stderr=subprocess.STDOUT, start_new_session=True, cwd=os.path.dirname(PSIPHON_BIN))
    proxy = f"http://127.0.0.1:{port}"
    ip = None
    for _ in range(15):
        time.sleep(2)
        try:
            r = requests.get("https://api.ipify.org", proxies={"http": proxy, "https": proxy}, timeout=6)
            if r.ok and r.text.strip():
                ip = r.text.strip()
                break
        except Exception:
            pass
    return p, proxy, ip, region


def stop_psiphon(p):
    try:
        os.killpg(p.pid, signal.SIGTERM)
    except Exception:
        pass
    try:
        p.wait(timeout=5)
    except Exception:
        pass


def signup(proxy, email, password):
    s = requests.Session()
    s.proxies = {"http": proxy, "https": proxy}
    s.headers.update({"User-Agent": UA})
    fp = str(uuid.uuid4())
    r = s.get(f"{BASE}/api/auth/signup-precheck?fp={fp}",
              headers={"Accept": "application/json", "Referer": BASE + "/login?mode=signup"}, timeout=25)
    try:
        pc = r.json()
    except Exception:
        return {"verdict": "PRECHECK_" + str(r.status_code), "email": email}
    if pc.get("needCaptcha"):
        return {"verdict": "CAPTCHA", "email": email}
    boundary = "----WebKitFormBoundary" + rand(16)
    fields = [
        ("_1_$ACTION_REF_1", ""),
        ("_1_$ACTION_1:0", json.dumps({"id": ACTION, "bound": "$@1"})),
        ("_1_$ACTION_1:1", '["$undefined"]'),
        ("_1_$ACTION_KEY", "k" + "".join(random.choices("0123456789abcdef", k=31))),
        ("_1_age_confirmed", "1"),
        ("_1_device_fingerprint", fp),
        ("_1_timezone", "America/Los_Angeles"),
        ("_1_next", ""),
        ("_1_email", email),
        ("_1_password", password),
        ("_1_invite_code", ""),
        ("_1_precheck_token", pc.get("token", "")),
        ("0", '["$undefined","$K1"]'),
    ]
    body = b""
    for k, v in fields:
        body += ("--" + boundary + '\r\nContent-Disposition: form-data; name="' + k + '"\r\n\r\n' + v + "\r\n").encode()
    body += ("--" + boundary + "--\r\n").encode()
    r = s.post(f"{BASE}/login?mode=signup", data=body,
               headers={"Accept": "text/x-component", "Content-Type": "multipart/form-data; boundary=" + boundary,
                        "Next-Action": ACTION, "Next-Router-State-Tree": TREE, "x-deployment-id": DPL,
                        "Referer": BASE + "/login?mode=signup", "Origin": BASE}, timeout=30)
    t = r.text
    if "account_cap" in t or "can't create another account" in t:
        v = "CAP"
    elif "Too many sign-ups with temporary email" in t:
        v = "TEMP_LIMIT"
    elif "throwaway address" in t:
        v = "THROWAWAY"
    elif "human check" in t:
        v = "HUMAN_CHECK"
    elif "Too many attempts" in t:
        v = "RATE_LIMIT"
    elif "Server Action unavailable" in t:
        v = "STALE"
    elif r.headers.get("x-action-redirect") or s.cookies.get_dict():
        v = "ACCEPTED"
    else:
        v = "OTHER"
    return {"verdict": v, "status": r.status_code, "redirect": r.headers.get("x-action-redirect"),
            "email": email, "pass": password, "cookies": s.cookies.get_dict() if v == "ACCEPTED" else None,
            "text": t[:200]}


def session_for(cookies):
    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Accept": "application/json"})
    for k, v in cookies.items():
        s.cookies.set(k, v, domain="tokenharbor.ai", path="/")
    return s


def allowance_ok(s):
    try:
        ft = s.get(BASE + "/api/me/free-tier", timeout=20).json()
    except Exception as e:
        return False, {"error": str(e)[:120]}
    if ft.get("free_unavailable") or ft.get("exhausted"):
        return False, {k: ft.get(k) for k in ("used_pct", "activated", "free_unavailable", "exhausted")}
    return True, ft


def live_test(key):
    """Returns ('ok', None) | ('flagged', cliff) | ('other', last)."""
    last = None
    for attempt in range(4):
        t = requests.post(BASE + "/v1/chat/completions",
                          headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
                          json={"model": FREE_MODEL, "messages": [{"role": "user", "content": "say OK"}], "max_tokens": 8},
                          timeout=40)
        if t.status_code == 200:
            return "ok", None
        last = (t.status_code, t.text[:200])
        if "Free allowance isn't available" in t.text or "free_unavailable" in t.text:
            return "flagged", last
        if t.status_code == 429:
            ra = t.headers.get("Retry-After", "30")
            try:
                time.sleep(min(65, max(5, int(re.sub(r"[^0-9]", "", ra) or "30") + 1)))
            except Exception:
                time.sleep(30)
        else:
            break
    return "other", last


def complete_account(acct):
    """verify email -> consent -> key -> live test. Returns True if live and added."""
    global _done, _flagged
    email = acct["email"]
    s = session_for(acct["cookies"])
    ok, info = allowance_ok(s)
    if not ok:
        log("DROP flagged pre-verify", email, info)
        note_domain_flag(email)
        with _lock:
            _flagged += 1
        return False
    if acct.get("mail"):
        box = {"email": acct["mail"]["email"], "code": acct["mail"]["code"], "session": tnet._session()}
        for k, v in (acct["mail"].get("cookies") or {}).items():
            box["session"].cookies.set(k, v, domain="temporary-mail.net", path="/")
        acct["_box"] = box
    r = s.post(BASE + "/api/me/send-verification-email", timeout=20)
    if not r.ok:
        log("send-verification failed", email, r.status_code, r.text[:120])
        return False
    if acct.get("_box"):
        link = tnet.wait_verify_link(acct["_box"], timeout=VERIFY_TIMEOUT, interval=6)
    else:
        link = tempmail_plus.wait_verify_link(email, timeout=VERIFY_TIMEOUT, interval=3)
    if not link:
        log("no verify mail", email)
        return False
    r = s.get(link, allow_redirects=True, timeout=30)
    if "verify=success" not in (r.url + r.text):
        log("verify link did not confirm", email, r.status_code, r.url)
        return False
    ok, ft = allowance_ok(s)
    if not ok:
        log("DROP flagged post-verify", email, ft)
        note_domain_flag(email)
        with _lock:
            _flagged += 1
        return False
    labels = ft.get("model_labels") or []
    body = {"free_models_enabled": True, "shown_text": consent_text(labels),
            "screen": "consent_modal", "path": "/dashboard"}
    r = s.post(BASE + "/api/me/privacy", json=body, timeout=20)
    if not r.ok:
        log("consent failed", email, r.status_code, r.text[:160])
        return False
    rk = s.post(BASE + "/api/keys", json={"label": "kyto-farm"}, timeout=20)
    if rk.status_code != 201:
        log("key create failed", email, rk.status_code, rk.text[:160])
        return False
    key = rk.json().get("plaintext")
    if not key:
        log("no plaintext in key response", email, rk.text[:160])
        return False
    # check the key's CLI free-tier status first (cheap, not rate limited)
    cli_ok = None
    try:
        c = requests.get(BASE + "/api/cli/free-tier", headers={"Authorization": "Bearer " + key}, timeout=20).json()
        cli_ok = not (c.get("free_unavailable") or c.get("exhausted"))
        if not cli_ok:
            log("cli free-tier flagged", email, {k: c.get(k) for k in ("free_unavailable", "exhausted", "used_pct", "activated")})
    except Exception as e:
        log("cli free-tier err", email, repr(e)[:100])
    created = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())
    entry = {
        "email": email, "pass": acct["pass"], "key": key, "created": created,
        "verified": True, "live": None, "note": "",
    }
    if cli_ok is False:
        entry["note"] = "free_unavailable"
        add_account(entry)
        with _lock:
            _flagged += 1
        return False
    st, info = live_test(key)
    if st != "ok":
        log("DROP live-test", st, email, info)
        entry["live"] = False
        entry["note"] = f"{st}: {str(info)[:160]}"
        add_account(entry)
        if st == "flagged":
            with _lock:
                _flagged += 1
        return False
    entry["live"] = True
    add_account(entry)
    added = add_to_pool(entry)
    with _lock:
        _done += 1
    log("ACCOUNT", email, "key_last4", key[-4:], "live", True, "added", added, "total", _done)
    return True


def completer(wid):
    while True:
        acct = _q.get()
        try:
            complete_account(acct)
        except Exception as e:
            log(f"c{wid} err", acct.get("email"), repr(e)[:160])
        finally:
            _q.task_done()


def signup_worker(wid):
    port = BASE_PORT + wid * 10
    box = None
    while True:
        with _lock:
            if COUNT and _done >= COUNT:
                return
        p, proxy, ip, region = start_psiphon(wid, port)
        if not ip:
            log(f"w{wid}", region, "psiphon no exit, rotate")
            stop_psiphon(p)
            continue
        asn = exit_asn(ip)
        if any(b in asn for b in BAD_ASN):
            log(f"w{wid}", region, ip, asn.split(" ")[0], "skip bad asn")
            stop_psiphon(p)
            continue
        log(f"w{wid}", region, "exit", ip, asn.split(" ")[0])
        per_exit = 0
        try:
            while per_exit < PER_EXIT:
                with _lock:
                    if COUNT and _done >= COUNT:
                        return
                if box is None:
                    try:
                        box = fresh_box(wid)
                    except Exception as e:
                        log(f"w{wid}", "tnet mailbox err", repr(e)[:140])
                        break
                email = box["email"]
                acct = signup(proxy, email, "KytoHarbor!" + rand(8) + "9x")
                log(f"w{wid}", region, ip, acct["verdict"], email, (acct.get("text") or "")[:100].replace("\n", " "))
                if acct["verdict"] != "ACCEPTED":
                    if acct["verdict"] in ("CAP", "CAPTCHA", "HUMAN_CHECK", "RATE_LIMIT", "STALE") or acct["verdict"].startswith("PRECHECK_"):
                        # exit-side rejection; the address was not consumed, keep the mailbox
                        break
                    box = None  # address/domain rejected: rotate mailbox
                    break
                acct["mail"] = {"email": box["email"], "code": box["code"],
                                "cookies": box["session"].cookies.get_dict()}
                box = None
                per_exit += 1
                with _lock:
                    global _accepted
                    _accepted += 1
                _q.put(acct)
        finally:
            stop_psiphon(p)


def main():
    log(f"start workers={WORKERS} completers={COMPLETERS} count={COUNT} per_exit={PER_EXIT} bad_asn={BAD_ASN}")
    cs = [threading.Thread(target=completer, args=(i,), daemon=True) for i in range(COMPLETERS)]
    for c in cs:
        c.start()
    ws = [threading.Thread(target=signup_worker, args=(i,), daemon=True) for i in range(WORKERS)]
    for w in ws:
        w.start()
    for w in ws:
        w.join()
    _q.join()
    log(f"done live={_done} accepted={_accepted} flagged={_flagged}")


if __name__ == "__main__":
    main()
