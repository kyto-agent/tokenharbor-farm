#!/usr/bin/env python3
"""Cloudflare WARP proxy pool built on wgcf + wireproxy (no root).

Prereqs (binaries not committed):
  wgcf       https://github.com/ViRb3/wgcf/releases  (v2.3.1 tested)
  wireproxy  https://github.com/pufferffish/wireproxy/releases (v1.1.3 tested)
Set WARP_DIR (default /home/user/warp) with the two binaries on PATH or in that dir.

Note: Token Harbor answers signups from Cloudflare WARP IPs with account_cap
("We can't create another account from this network or device..."), so WARP
alone does not beat its cap. It is kept here as a generic proxy rotator and for
the pool proxy's own egress if needed.

CLI:
  python3 warp_pool.py start [N]   start N wireproxy instances, print proxies + exit IP
  python3 warp_pool.py stop        stop them
  python3 warp_pool.py status      show ports and current exit IPs
"""
import os, re, signal, subprocess, sys, time, urllib.request

DEFAULT_DIR = os.environ.get("WARP_DIR", "/home/user/warp")
ENDPOINTS = [
    "162.159.192.1:2408", "162.159.195.1:2408",
    "188.114.96.1:2408", "188.114.97.1:2408",
    "188.114.98.1:2408", "188.114.99.1:2408",
]


class WarpManager:
    def __init__(self, warp_dir=DEFAULT_DIR, count=2, base_port=25410):
        self.dir = warp_dir
        self.count = count
        self.base_port = base_port
        self.procs = {}

    def _bin(self, name):
        cand = os.path.join(self.dir, name)
        if os.path.exists(cand):
            return cand
        return name

    def ensure_profile(self):
        prof = os.path.join(self.dir, "wgcf-profile.conf")
        if os.path.exists(prof):
            return prof
        wgcf = self._bin("wgcf")
        subprocess.run([wgcf, "register", "--accept-tos"], cwd=self.dir,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
        subprocess.run([wgcf, "generate"], cwd=self.dir,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
        if not os.path.exists(prof):
            raise RuntimeError("wgcf-profile.conf missing; install wgcf in " + self.dir)
        return prof

    def _profile_fields(self):
        s = open(self.ensure_profile()).read()
        return (re.search(r"PrivateKey = (.+)", s).group(1),
                re.search(r"Address = ([^,]+)", s).group(1),
                re.search(r"PublicKey = (.+)", s).group(1))

    def _write_conf(self, idx, endpoint):
        priv, addr, pub = self._profile_fields()
        port = self.base_port + idx
        conf = f"""[Interface]
PrivateKey = {priv}
Address = {addr}
DNS = 1.1.1.1
MTU = 1280

[Peer]
PublicKey = {pub}
Endpoint = {endpoint}
AllowedIPs = 0.0.0.0/0

[http]
BindAddress = 127.0.0.1:{port}
"""
        fn = os.path.join(self.dir, f"warp_pool_{idx}.conf")
        open(fn, "w").write(conf)
        return fn, port

    def _kill_idx(self, idx):
        p = self.procs.pop(idx, None)
        if p is not None:
            try:
                os.killpg(p.pid, signal.SIGTERM)
            except Exception:
                pass
        pidf = os.path.join(self.dir, f"warp_pool_{idx}.pid")
        if os.path.exists(pidf):
            try:
                old = int(open(pidf).read().strip())
                os.killpg(old, signal.SIGTERM)
            except Exception:
                pass
            try:
                os.remove(pidf)
            except Exception:
                pass
        time.sleep(0.3)

    def check_ip(self, idx, timeout=7):
        port = self.base_port + idx
        op = urllib.request.build_opener(urllib.request.ProxyHandler(
            {"http": f"http://127.0.0.1:{port}", "https": f"http://127.0.0.1:{port}"}))
        return op.open("https://api.ipify.org", timeout=timeout).read().decode().strip()

    def start(self, idx, attempts=3):
        self._kill_idx(idx)
        wp = self._bin("wireproxy")
        for a in range(attempts):
            ep = ENDPOINTS[(idx + a) % len(ENDPOINTS)]
            fn, port = self._write_conf(idx, ep)
            p = subprocess.Popen([wp, "-c", fn], cwd=self.dir,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 start_new_session=True)
            self.procs[idx] = p
            open(os.path.join(self.dir, f"warp_pool_{idx}.pid"), "w").write(str(p.pid))
            for _ in range(3):
                time.sleep(2.5)
                try:
                    ip = self.check_ip(idx)
                    return port, ip
                except Exception:
                    pass
            self._kill_idx(idx)
        return self.base_port + idx, None

    def start_all(self):
        out = []
        for i in range(self.count):
            out.append((i, *self.start(i)))
        return out

    def rotate(self, idx):
        return self.start(idx)

    def proxy(self, idx):
        return f"http://127.0.0.1:{self.base_port + idx}"

    def stop_all(self):
        for i in list(self.procs.keys()):
            self._kill_idx(i)
        # also kill any pidfiles from prior processes
        for fn in os.listdir(self.dir):
            m = re.match(r"warp_pool_(\d+)\.pid$", fn)
            if m:
                try:
                    os.killpg(int(open(os.path.join(self.dir, fn)).read().strip()), signal.SIGTERM)
                except Exception:
                    pass
                try: os.remove(os.path.join(self.dir, fn))
                except Exception: pass


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "start"
    n = int(sys.argv[2]) if len(sys.argv) > 2 else 2
    wm = WarpManager(count=n)
    if cmd == "start":
        for i, port, ip in wm.start_all():
            print(f"warp[{i}] http://127.0.0.1:{port} -> {ip}")
    elif cmd == "stop":
        wm.stop_all()
        print("stopped")
    elif cmd == "status":
        for i in range(n):
            try: print(f"warp[{i}] http://127.0.0.1:{wm.base_port+i} -> {wm.check_ip(i)}")
            except Exception as e: print(f"warp[{i}] down ({str(e)[:60]})")
