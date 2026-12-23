#!/usr/bin/env python3
"""Probe Token Harbor signup from whatever IP runs this script."""
import json, random, string, sys
import tempmail_plus, th_http

def main():
    email = tempmail_plus.new_address()
    password = "KytoHarbor!" + "".join(random.choices(string.ascii_lowercase + string.digits, k=8)) + "9x"
    r = th_http.signup(email, password, proxy=None, timeout=30)
    print("EMAIL", email, "PASS", password)
    print("VERDICT", r.get("verdict"), "STATUS", r.get("status"))
    print("TEXT", (r.get("text") or "")[:300].replace("\n", " "))
    if r.get("verdict") == "ACCEPTED":
        link = tempmail_plus.wait_verify_link(email, timeout=180)
        print("VERIFY_LINK", link)
        out = {"email": email, "pass": password, "verify_link": link}
        json.dump(out, open("probe_account.json", "w"), indent=1)
    return 0

if __name__ == "__main__":
    sys.exit(main())
