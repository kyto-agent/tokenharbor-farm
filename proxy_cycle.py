#!/usr/bin/env python3
"""Token Harbor signup + full completion on ONE psiphon exit.

Usage: proxy_cycle.py <email> [budget_s]
Writes state to /tmp/acct_cycle/proxy_<email>.json and waits for the verify link
at /tmp/acct_cycle/proxy_<email>.link (poll up to 240s).
"""
import json, os, re, sys, time, random, requests
DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, DIR)
os.environ.setdefault("POOL", "/home/user/thfarm/pool.json")
os.environ.setdefault("ACCOUNTS_FILE", os.path.join(DIR, "accounts.json"))
import psiphon_farm as F

SD = "/tmp/acct_cycle"
os.makedirs(SD, exist_ok=True)
def slug(e): return re.sub(r"[^a-z0-9]+", "_", e.lower())
def lpath(e): return os.path.join(SD, "proxy_" + slug(e) + ".link")

def log(*a): print(time.strftime("%H:%M:%S"), *a, flush=True)

def ft_of(s, label):
    try:
        ft = s.get(F.BASE + "/api/me/free-tier", timeout=25).json()
    except Exception as e:
        log(label, "err", repr(e)[:120]); return None
    log(label, {k: ft.get(k) for k in ("free_unavailable", "used_pct", "activated", "exhausted")})
    return ft

def main(email, budget=270):
    lp = lpath(email)
    try: os.remove(lp)
    except Exception: pass
    end = time.time() + budget
    port = random.randint(21000, 28000)
    while time.time() < end:
        p, proxy, ip, region = F.start_psiphon(9000 + random.randint(0, 9999), port)
        port = port + 10 if port < 28500 else 21000
        try:
            if not ip:
                log("no exit"); continue
            asn = F.exit_asn(ip)
            if any(b in asn for b in F.BAD_ASN):
                log("bad asn", ip, asn.split(" ")[0]); continue
            pw = "KytoHarbor!" + F.rand(8) + "9x"
            a = F.signup(proxy, email, pw)
            txt = (a.get("text") or "").replace("\n", " ")
            log(region, ip, asn.split(" ")[0], a["verdict"], txt[:100])
            if "already on board" in txt.lower():
                log("EXISTS"); return 2
            if a["verdict"] != "ACCEPTED":
                F.stop_psiphon(p); p = None
                continue
            # everything below stays on this exit
            s = F.session_for(a["cookies"])
            s.proxies = {"http": proxy, "https": proxy}
            r = s.post(F.BASE + "/api/me/send-verification-email", timeout=30)
            log("sendver", r.status_code, r.text[:100])
            st = {"email": email, "pass": pw, "cookies": a["cookies"], "region": region,
                  "exit": ip, "asn": asn.split(" ")[0], "proxy_port": port - 0,
                  "proxy": proxy, "t": time.time()}
            json.dump(st, open(os.path.join(SD, "proxy_" + slug(email) + ".json"), "w"), indent=1)
            log("WAITING_LINK", email)
            lk_end = min(end, time.time() + 240)
            link = None
            while time.time() < lk_end:
                if os.path.exists(lp):
                    link = open(lp).read().strip()
                    if link:
                        break
                time.sleep(3)
            if not link:
                log("NO_LINK"); return 1
            r = s.get(link, allow_redirects=True, timeout=30)
            ok = "verify=success" in (r.url + r.text)
            log("verify", r.status_code, r.url[:90], "ok" if ok else "NO_SUCCESS")
            if not ok:
                return 1
            ft = ft_of(s, "post-verify ft")
            if not ft or ft.get("free_unavailable") or ft.get("exhausted"):
                log("FLAGGED post-verify"); return 1
            labels = ft.get("model_labels") or []
            r = s.post(F.BASE + "/api/me/privacy", json={"free_models_enabled": True, "shown_text": F.consent_text(labels),
                                                         "screen": "consent_modal", "path": "/dashboard"}, timeout=30)
            log("consent", r.status_code, r.text[:140])
            if not r.ok:
                return 1
            rk = s.post(F.BASE + "/api/keys", json={"label": "kyto-farm"}, timeout=30)
            log("key", rk.status_code)
            if rk.status_code != 201:
                log(rk.text[:200]); return 1
            key = rk.json().get("plaintext")
            c = s.get(F.BASE + "/api/cli/free-tier", headers={"Authorization": "Bearer " + key}, timeout=25).json()
            log("cli ft", {k: c.get(k) for k in ("free_unavailable", "used_pct", "activated", "exhausted")})
            entry = {"email": email, "pass": pw, "key": key,
                     "created": time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime()),
                     "verified": True, "live": None, "note": "via " + ip}
            if c.get("free_unavailable") or c.get("exhausted"):
                entry["note"] = "free_unavailable via-exit"
                F.add_account(entry); log("FLAGGED at cli"); return 1
            t = requests.post(F.BASE + "/v1/chat/completions", proxies={"http": proxy, "https": proxy},
                              headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
                              json={"model": F.FREE_MODEL, "messages": [{"role": "user", "content": "say OK"}], "max_tokens": 8},
                              timeout=45)
            log("LIVE test", t.status_code, t.text[:160])
            if t.status_code != 200:
                entry["live"] = False; entry["note"] += " live:" + t.text[:120]
                F.add_account(entry); return 1
            entry["live"] = True
            F.add_account(entry); F.add_to_pool(entry)
            repos = os.path.join(DIR, "pool.json")
            try:
                rp = json.load(open(repos))
                if not any(x.get("email") == email for x in rp.get("accounts", [])):
                    rp.setdefault("accounts", []).append(entry)
                    json.dump(rp, open(repos + ".tmp", "w"), indent=1); os.replace(repos + ".tmp", repos)
            except Exception as e:
                log("repo pool sync err", repr(e)[:80])
            log("LIVE_AND_ADDED", email, "key_last4", key[-4:])
            return 0
        except Exception as e:
            log("err", repr(e)[:140])
        finally:
            try:
                if p is not None: F.stop_psiphon(p)
            except Exception: pass
    log("TIMEOUT", email)
    return 1

if __name__ == "__main__":
    sys.exit(main(sys.argv[1], int(sys.argv[2]) if len(sys.argv) > 2 else 270))
