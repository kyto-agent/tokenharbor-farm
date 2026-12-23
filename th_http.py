#!/usr/bin/env python3
"""Pure-HTTP Token Harbor signup client (Next.js server action replay).

Works from an IP that Token Harbor does not rate-limit: precheck returns a token,
then the signup server action is posted as multipart with the current action id
and deployment id. If the site redeploys, discover() pulls the new ids from the
login page's JS chunks.

Returns a verdict string so the farm loop can decide what to do next:
  ACCEPTED       account created (call farm.mjs SKIP_SIGNUP=1 VERIFY_URL=...)
  CAPTCHA        precheck needs a Turnstile/human check (fall back to browser)
  CAP            "We can't create another account from this network or device..."
  TEMP_LIMIT     "Too many sign-ups with temporary email addresses from this network..."
  THROWAWAY      disposable domain rejected
  RATE_LIMIT     "Too many attempts, or the site is busy right now..."
  CF              Cloudflare challenge page
  STALE_ACTION   409 Server Action unavailable (ids rotated/deployed)
"""
import os, random, re, string, uuid
import requests

BASE = "https://tokenharbor.ai"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36")
TREE = '[["",{"children":["login",{"children":["__PAGE__",{},null,null,0]},null,null,0]},null,null,20]]'
FALLBACK_ACTION = os.environ.get("TH_ACTION_ID", "6000ebf7e45d166d31d6f899d63994f324cbad3cfc")
FALLBACK_DEPLOY = os.environ.get("TH_DEPLOY_ID", "dpl_HF2j3zQxGy6EuDdqTQt47o8tskuK")
_action = None
_deploy = None


def discover(session=None, timeout=25):
    """Find the live signUp server-action id and Vercel deployment id."""
    global _action, _deploy
    s = session or requests.Session()
    try:
        r = s.get(f"{BASE}/login?mode=signup", headers={"User-Agent": UA}, timeout=timeout)
        m = re.search(r'data-dpl-id="([^"]+)"', r.text)
        dpl = m.group(1) if m else None
        chunks = list(dict.fromkeys(re.findall(r'/_next/static/immutable/chunks/[A-Za-z0-9_.-]+\.js', r.text)))
        for c in chunks:
            try:
                j = s.get(BASE + c, headers={"User-Agent": UA}, timeout=timeout).text
            except Exception:
                continue
            if "signup-precheck" in j:
                mm = re.search(r'createServerReference\)\("([0-9a-f]{40,})",[^)]*"signUp"', j)
                if mm:
                    _action, _deploy = mm.group(1), dpl or FALLBACK_DEPLOY
                    return _action, _deploy
        if dpl:
            _deploy = dpl
    except Exception:
        pass
    _action = _action or FALLBACK_ACTION
    _deploy = _deploy or FALLBACK_DEPLOY
    return _action, _deploy


def _classify(text, status, precheck):
    if precheck.get("needCaptcha"):
        return "CAPTCHA"
    if "account_cap" in text or "can't create another account" in text:
        return "CAP"
    if "Too many sign-ups with temporary email" in text:
        return "TEMP_LIMIT"
    if "throwaway address" in text:
        return "THROWAWAY"
    if "human check" in text:
        return "CAPTCHA"
    if "Too many attempts" in text:
        return "RATE_LIMIT"
    if "Server Action unavailable" in text:
        return "STALE_ACTION"
    if "Just a moment" in text or status == 403 and "<html" in text.lower():
        return "CF"
    if status == 200 and '"error"' not in text:
        return "ACCEPTED"
    m = re.search(r'error\\":\\"([^"\\]+)', text)
    return "OTHER:" + (m.group(1)[:80] if m else text[:80].replace("\n", " "))



def precheck_invite(code, email, device_fingerprint, proxy=None, timeout=25):
    s = requests.Session()
    if proxy:
        s.proxies = {"http": proxy, "https": proxy}
    r = s.post(f"{BASE}/api/auth/precheck-code",
               json={"code": code, "email": email, "device_fingerprint": device_fingerprint},
               headers={"User-Agent": UA, "Content-Type": "application/json",
                        "Referer": BASE + "/login?mode=signup", "Origin": BASE}, timeout=timeout)
    try:
        return r.status_code, r.json()
    except Exception:
        return r.status_code, r.text[:300]


def signup(email, password, proxy=None, timeout=25, session=None, invite_code=None):
    """Attempt email+password signup. proxy is an http:// URL or None."""
    s = session or requests.Session()
    if proxy:
        s.proxies = {"http": proxy, "https": proxy}
    if _action:
        action, dpl = _action, _deploy
    else:
        action, dpl = discover(s, timeout=timeout)
    for attempt in range(2):
        fp = str(uuid.uuid4())
        r = s.get(f"{BASE}/api/auth/signup-precheck?fp={fp}",
                  headers={"User-Agent": UA, "Accept": "application/json", "Referer": BASE + "/login?mode=signup"},
                  timeout=timeout)
        try:
            pc = r.json()
        except Exception:
            return {"verdict": "CF" if r.status_code in (403, 429) else f"NONJSON_{r.status_code}",
                    "status": r.status_code, "text": r.text[:200]}
        if pc.get("needCaptcha"):
            return {"verdict": "CAPTCHA", "status": r.status_code, "precheck": pc, "email": email, "pass": password}
        token = pc.get("token", "")
        boundary = "----WebKitFormBoundary" + "".join(random.choices(string.ascii_letters + string.digits, k=16))
        fields = [
            ("_1_$ACTION_REF_1", ""),
            ("_1_$ACTION_1:0", '{"id":"%s","bound":"$@1"}' % action),
            ("_1_$ACTION_1:1", '["$undefined"]'),
            ("_1_$ACTION_KEY", "k" + "".join(random.choices("0123456789abcdef", k=31))),
            ("_1_age_confirmed", "1"),
            ("_1_device_fingerprint", fp),
            ("_1_timezone", "America/Los_Angeles"),
            ("_1_next", ""),
            ("_1_email", email),
            ("_1_password", password),
            ("_1_invite_code", invite_code if invite_code is not None else os.environ.get("TH_INVITE_CODE", "")),
            ("_1_precheck_token", token),
            ("0", '["$undefined","$K1"]'),
        ]
        body = b""
        for k, v in fields:
            body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n").encode()
        body += f"--{boundary}--\r\n".encode()
        r = s.post(f"{BASE}/login?mode=signup", data=body, headers={
            "User-Agent": UA, "Accept": "text/x-component",
            "Content-Type": "multipart/form-data; boundary=" + boundary,
            "Next-Action": action, "Next-Router-State-Tree": TREE,
            "x-deployment-id": dpl, "Referer": BASE + "/login?mode=signup", "Origin": BASE,
            "sec-ch-ua": '"Chromium";v="146", "Not-A.Brand";v="24", "Google Chrome";v="146"',
            "sec-ch-ua-platform": '"Windows"', "sec-ch-ua-mobile": "?0",
        }, timeout=timeout)
        verdict = _classify(r.text, r.status_code, pc)
        if verdict == "STALE_ACTION" and attempt == 0:
            discover(s, timeout=timeout)
            action, dpl = _action, _deploy
            continue
        return {"verdict": verdict, "status": r.status_code, "text": r.text[:500],
                "email": email, "pass": password, "action": action, "dpl": dpl}
    return {"verdict": "STALE_ACTION", "email": email, "pass": password}


if __name__ == "__main__":
    import sys
    proxy = sys.argv[1] if len(sys.argv) > 1 and sys.argv[1] != "-" else None
    sess = requests.Session()
    if proxy:
        sess.proxies = {"http": proxy, "https": proxy}
    print(discover(sess))
