#!/usr/bin/env python3
"""Hold one psiphon exit open for a browser run; writes /tmp/acct_cycle/psi_hold.json."""
import json, os, sys, time
sys.path.insert(0, "/home/user/tokenharbor-farm")
import psiphon_farm as F
out = "/tmp/acct_cycle/psi_hold.json"
stop = "/tmp/acct_cycle/psi_hold.stop"
try: os.remove(stop)
except Exception: pass
for attempt in range(8):
    p, proxy, ip, region = F.start_psiphon(5000 + attempt, 19500 + attempt * 10)
    if not ip:
        F.stop_psiphon(p); continue
    asn = F.exit_asn(ip)
    if any(b in asn for b in F.BAD_ASN):
        print("skip", ip, asn[:20], flush=True); F.stop_psiphon(p); continue
    json.dump({"proxy": proxy, "ip": ip, "region": region, "asn": asn.split(" ")[0], "pid": p.pid}, open(out, "w"))
    print("HOLD", proxy, ip, region, asn.split(" ")[0], flush=True)
    end = time.time() + 180
    while time.time() < end and not os.path.exists(stop):
        time.sleep(2)
    F.stop_psiphon(p)
    break
