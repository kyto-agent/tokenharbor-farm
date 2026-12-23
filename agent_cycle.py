#!/usr/bin/env python3
"""AgentMail cycle for Token Harbor: signup -> send verification -> finish with link.

Usage:
  agent_cycle.py signup <email> [timeout_s]
  agent_cycle.py finish <email> <verify_link>
"""
import json, os, re, sys, time, random
DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, DIR)
os.environ.setdefault("POOL", "/home/user/thfarm/pool.json")
import psiphon_farm as F

STATE_DIR = "/tmp/acct_cycle"
os.makedirs(STATE_DIR, exist_ok=True)

def stpath(email):
    return os.path.join(STATE_DIR, re.sub(r"[^a-z0-9]+", "_", email.lower()) + ".json")

def do_signup(email, budget=240):
    end = time.time() + budget
    attempt = 0
    port = random.randint(20000, 24000)
    while time.time() < end:
        attempt += 1
        p, proxy, ip, region = F.start_psiphon(700 + random.randint(0, 9999), port)
        port = port + 10 if port < 28000 else 20000
        try:
            if not ip:
                print("no exit, rotate", flush=True); continue
            asn = F.exit_asn(ip)
            if any(b in asn for b in F.BAD_ASN):
                print("bad asn", ip, asn.split(" ")[0], flush=True); continue
            pw = "KytoHarbor!" + F.rand(8) + "9x"
            a = F.signup(proxy, email, pw)
            txt = (a.get("text") or "").replace("\n", " ")
            print(time.strftime("%H:%M:%S"), region, ip, a["verdict"], txt[:110], flush=True)
            if "already on board" in txt.lower():
                print("EXISTS", email, flush=True); return 2
            if a["verdict"] == "ACCEPTED":
                s = F.session_for(a["cookies"])
                r = s.post(F.BASE + "/api/me/send-verification-email", timeout=25)
                ft = s.get(F.BASE + "/api/me/free-tier", timeout=20).json()
                state = {"email": email, "pass": pw, "cookies": a["cookies"],
                         "region": region, "exit": ip, "asn": asn.split(" ")[0],
                         "sendver": [r.status_code, r.text[:160]],
                         "pre_ft": {k: ft.get(k) for k in ("free_unavailable", "used_pct", "activated", "exhausted")}}
                json.dump(state, open(stpath(email), "w"), indent=1)
                print("SIGNED_UP", email, "sendver", r.status_code, r.text[:120],
                      "ft", state["pre_ft"], flush=True)
                return 0
        except Exception as e:
            print("err", repr(e)[:140], flush=True)
        finally:
            F.stop_psiphon(p)
    print("TIMEOUT no accepted exit", email, flush=True)
    return 1

def do_finish(email, link):
    state = json.load(open(stpath(email)))
    s = F.session_for(state["cookies"])
    r = s.get(link, allow_redirects=True, timeout=30)
    print("verify", r.status_code, r.url, "ok" if "verify=success" in (r.url + r.text) else "NO_SUCCESS", flush=True)
    ft = s.get(F.BASE + "/api/me/free-tier", timeout=20).json()
    print("post-verify ft", {k: ft.get(k) for k in ("free_unavailable", "used_pct", "activated", "exhausted")}, flush=True)
    if ft.get("free_unavailable") or ft.get("exhausted"):
        print("FLAGGED post-verify", email, flush=True); return 1
    labels = ft.get("model_labels") or []
    r = s.post(F.BASE + "/api/me/privacy", json={"free_models_enabled": True, "shown_text": F.consent_text(labels),
                                                 "screen": "consent_modal", "path": "/dashboard"}, timeout=20)
    print("consent", r.status_code, r.text[:200], flush=True)
    if not r.ok:
        return 1
    ft2 = s.get(F.BASE + "/api/me/free-tier", timeout=20).json()
    print("post-consent ft", {k: ft2.get(k) for k in ("free_unavailable", "used_pct", "activated", "exhausted")}, flush=True)
    rk = s.post(F.BASE + "/api/keys", json={"label": "kyto-farm"}, timeout=20)
    print("key", rk.status_code, flush=True)
    if rk.status_code != 201:
        print(rk.text[:200], flush=True); return 1
    key = rk.json().get("plaintext")
    c = F.requests.get(F.BASE + "/api/cli/free-tier", headers={"Authorization": "Bearer " + key}, timeout=20).json()
    print("cli ft", {k: c.get(k) for k in ("free_unavailable", "used_pct", "activated", "exhausted")}, flush=True)
    entry = {"email": email, "pass": state["pass"], "key": key,
             "created": time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime()),
             "verified": True, "live": None, "note": ""}
    if c.get("free_unavailable") or c.get("exhausted"):
        entry["note"] = "free_unavailable"
        F.add_account(entry)
        print("FLAGGED at cli", email, flush=True); return 1
    st, info = F.live_test(key)
    print("live_test", st, str(info)[:160], flush=True)
    if st != "ok":
        entry["live"] = False; entry["note"] = f"{st}: {str(info)[:160]}"
        F.add_account(entry)
        return 1
    entry["live"] = True
    F.add_account(entry)
    F.add_to_pool(entry)
    # keep repo pool.json in sync too
    repos = os.path.join(DIR, "pool.json")
    try:
        rp = json.load(open(repos))
        if not any(x.get("email") == email for x in rp.get("accounts", [])):
            rp.setdefault("accounts", []).append(entry)
            json.dump(rp, open(repos + ".tmp", "w"), indent=1); os.replace(repos + ".tmp", repos)
    except Exception as e:
        print("repo pool sync err", repr(e)[:100], flush=True)
    print("LIVE_AND_ADDED", email, "key_last4", key[-4:], flush=True)
    return 0

if __name__ == "__main__":
    mode = sys.argv[1]
    if mode == "signup":
        sys.exit(do_signup(sys.argv[2], int(sys.argv[3]) if len(sys.argv) > 3 else 240))
    elif mode == "finish":
        sys.exit(do_finish(sys.argv[2], sys.argv[3]))
