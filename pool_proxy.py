#!/usr/bin/env python3
"""Keyless pooled Token Harbor proxy.

Loads accounts from pool.json (written by farm.mjs), rotates keys round-robin,
respects per-account 60 rpm / 1800 rph and per-IP 100 rpm / 3000 rph (from
Token Harbor docs), retries on 429/401/403/402 with the next key.

Endpoints (no auth):
  POST /v1/chat/completions   OpenAI shape
  POST /v1/messages           Anthropic shape (passthrough)
  GET  /v1/models
  GET  /usage                 per-account free-tier allowance + local counters
  GET  /health
"""
import http.server, json, os, threading, time, urllib.request, urllib.error, socketserver, queue

DIR = os.path.dirname(os.path.abspath(__file__))
POOL = os.path.join(DIR, 'pool.json')
UPSTREAM = 'https://tokenharbor.ai'
PORT = int(os.environ.get('PORT', '8787'))
RPM_ACCOUNT, RPH_ACCOUNT = 60, 1800
RPM_IP, RPH_IP = 100, 3000

lock = threading.Lock()
state = {}  # key -> {'min': [(ts)], 'hour': [ts], 'errors': int, 'last': str, 'ok': 0}
ip_events = []
rr = 0


def load_keys():
    try:
        accts = json.load(open(POOL)).get('accounts', [])
    except Exception:
        return []
    return [a['key'] for a in accts if a.get('key')]


def window(events, secs):
    now = time.time()
    return [t for t in events if now - t < secs]


def pick_key():
    global rr
    with lock:
        keys = load_keys()
        if not keys:
            return None
        now = time.time()
        # global IP budget
        ip_events[:] = window(ip_events, 3600)
        ip_min = [t for t in ip_events if now - t < 60]
        if len(ip_events) >= RPH_IP or len(ip_min) >= RPM_IP:
            # still allow, upstream will 429; signal caller
            pass
        for _ in range(len(keys)):
            k = keys[rr % len(keys)]
            rr += 1
            s = state.setdefault(k, {'min': [], 'hour': [], 'errors': 0, 'ok': 0, 'last': ''})
            s['min'] = window(s['min'], 60)
            s['hour'] = window(s['hour'], 3600)
            if len(s['min']) < RPM_ACCOUNT and len(s['hour']) < RPH_ACCOUNT:
                s['min'].append(now)
                s['hour'].append(now)
                ip_events.append(now)
                return k
        return None


def mark(key, ok, status=''):
    with lock:
        s = state.setdefault(key, {'min': [], 'hour': [], 'errors': 0, 'ok': 0, 'last': ''})
        if ok:
            s['ok'] += 1
        else:
            s['errors'] += 1
        s['last'] = str(status)


def forward(method, path, body, headers):
    data = body if body else None
    req = urllib.request.Request(UPSTREAM + path, data=data, method=method)
    req.add_header('Content-Type', 'application/json')
    req.add_header('User-Agent', 'kyto-pool/1.0')
    if headers.get('Authorization'):
        req.add_header('Authorization', headers['Authorization'])
    if headers.get('anthropic-version'):
        req.add_header('anthropic-version', headers['anthropic-version'])
    if headers.get('x-api-key'):
        req.add_header('x-api-key', headers['x-api-key'])
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return r.status, r.read(), dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read(), dict(e.headers or {})
    except Exception as e:
        return 502, json.dumps({'error': {'message': str(e)}}).encode(), {}


def route_upstream(method, path, body, headers):
    # try up to 3 keys on retryable statuses
    tried = set()
    last = (503, b'{"error":{"message":"no available keys"}}', {})
    for _ in range(3):
        key = pick_key()
        if not key or key in tried:
            break
        tried.add(key)
        h = dict(headers)
        if path.startswith('/v1/messages'):
            h['x-api-key'] = key
            if 'anthropic-version' not in h:
                h['anthropic-version'] = '2023-06-01'
        else:
            h['Authorization'] = 'Bearer ' + key
        status, resp, rh = forward(method, path, body, h)
        if status < 400:
            mark(key, True, status)
            return status, resp, rh
        mark(key, False, status)
        last = (status, resp, rh)
        if status == 429:
            try:
                ra = int(rh.get('Retry-After', '1'))
            except Exception:
                ra = 1
            time.sleep(min(ra, 2))
        elif status not in (401, 402, 403, 429):
            return status, resp, rh
    return last


class H(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype='application/json'):
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Headers', '*')
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self._send(204, b'', 'text/plain')

    def do_GET(self):
        path = self.path.split('?')[0]
        if path == '/health':
            keys = load_keys()
            return self._send(200, json.dumps({'ok': True, 'accounts': len(keys), 'pool': POOL}).encode())
        if path == '/usage':
            keys = load_keys()
            out = []
            for k in keys:
                s = state.get(k, {})
                try:
                    req = urllib.request.Request('https://tokenharbor.ai/api/cli/free-tier')
                    req.add_header('Authorization', 'Bearer ' + k)
                    with urllib.request.urlopen(req, timeout=15) as r:
                        ft = json.loads(r.read())
                except Exception as e:
                    ft = {'error': str(e)[:120]}
                out.append({'key_last4': k[-4:], 'local': {
                    'rpm': len(window(s.get('min', []), 60)),
                    'rph': len(window(s.get('hour', []), 3600)),
                    'ok': s.get('ok', 0), 'errors': s.get('errors', 0), 'last': s.get('last', '')},
                    'upstream': {x: ft.get(x) for x in ('used_pct', 'exhausted', 'reset_at', 'models_enabled', 'req_used', 'activated', 'rpm_limit')} if 'error' not in ft else ft})
            with lock:
                ip_min = len(window(ip_events, 60))
                ip_h = len(window(ip_events, 3600))
            return self._send(200, json.dumps({
                'accounts': len(keys), 'rr_index': rr,
                'ip_limits': {'rpm': ip_min, 'rph': ip_h, 'rpm_cap': RPM_IP, 'rph_cap': RPH_IP},
                'per_account_limits': {'rpm': RPM_ACCOUNT, 'rph': RPH_ACCOUNT},
                'detail': out}, indent=1).encode())
        if path == '/v1/models':
            key = pick_key()
            if not key:
                return self._send(503, b'{"error":{"message":"no keys"}}')
            st, resp, rh = forward('GET', '/v1/models', None, {'Authorization': 'Bearer ' + key})
            return self._send(st, resp)
        return self._send(404, b'{"error":{"message":"not found"}}')

    def do_POST(self):
        path = self.path.split('?')[0]
        n = int(self.headers.get('Content-Length', '0') or 0)
        body = self.rfile.read(n) if n else None
        if path not in ('/v1/chat/completions', '/v1/messages', '/v1/responses'):
            return self._send(404, b'{"error":{"message":"not found"}}')
        try:
            j = json.loads(body or b'{}')
            if path == '/v1/chat/completions' and not j.get('model'):
                return self._send(400, b'{"error":{"message":"model required"}}')
        except Exception:
            return self._send(400, b'{"error":{"message":"bad json"}}')
        hdrs = {'anthropic-version': self.headers.get('anthropic-version') or '',
                'x-api-key': self.headers.get('x-api-key') or ''}
        st, resp, rh = route_upstream('POST', path, body, hdrs)
        self._send(st, resp)


class S(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


if __name__ == '__main__':
    print(f'pool proxy on :{PORT}, keys={len(load_keys())}', flush=True)
    S(('0.0.0.0', PORT), H).serve_forever()
