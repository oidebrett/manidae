"""Claim gate for an open-source app hosted by manidae-cloud.

Many self-hosted apps make whoever opens them first the administrator. Until the
customer who paid for this server has claimed it, nobody else may reach the app.

Traefik asks this service about every request (forwardAuth on /auth) and sends
/.hma/* here directly. Only the SHA-256 of the claim token is on the server; the
token itself is in the customer's claim link.

  /.hma/claim?t=<token>  sets the claim cookie in the customer's browser
  /.hma/                 status page: open the app to everyone, or make it private again
  /.hma/open, /.hma/close  POST, need the claim cookie
  /.hma/health           200 when the app answers (and its set-up steps are done), for the
                         platform's readiness probe
  /auth                  forwardAuth: 200 when open or claimed, else a redirect to /.hma/

Standard library only, so it runs on a stock python image.
"""
import hashlib
import hmac
import html
import os
import urllib.error
import urllib.request
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

CLAIM_HASH = os.environ.get("CLAIM_HASH", "").strip().lower()
UPSTREAM = os.environ.get("UPSTREAM", "").rstrip("/")
HEALTH_PATH = os.environ.get("HEALTH_PATH", "/") or "/"
# The app's own health check may be on another port than the routed one (DeepTutor checks its
# API on 8001; customers use its web UI on 3782, which answered 404 while the API was dead), and
# may fail on 4xx like curl -f does. Unset: the routed port, any answer below 500.
HEALTH_UPSTREAM = (os.environ.get("HEALTH_UPSTREAM", "") or UPSTREAM).rstrip("/")
HEALTH_BELOW = int(os.environ.get("HEALTH_BELOW", "") or 500)
APP_NAME = os.environ.get("APP_NAME", "your app")
STATE_DIR = os.environ.get("STATE_DIR", "/state")
OPEN_FLAG = os.path.join(STATE_DIR, "open")
# Apps with set-up steps (setup.py) stay closed to everyone, the customer included, until
# the steps have finished: e.g. the shipped admin password hasn't been changed yet.
SETUP_REQUIRED = os.environ.get("SETUP_REQUIRED", "0") == "1"
SETUP_DONE = os.path.join(STATE_DIR, "setup-done")
COOKIE = "hma_claim"
PORT = int(os.environ.get("GATE_PORT", "8099"))
# The app's public host. Needed because Traefik's forwardAuth resolves a relative Location
# against the auth server's own address, so "/.hma/" reached browsers as
# http://gate:8099/.hma/ (first real run, 2026-12-11).
PUBLIC_HOST = os.environ.get("PUBLIC_HOST", "").strip()


def token_ok(token: str) -> bool:
    if not token or not CLAIM_HASH:
        return False
    digest = hashlib.sha256(token.encode()).hexdigest()
    return hmac.compare_digest(digest, CLAIM_HASH)


def is_open() -> bool:
    return os.path.exists(OPEN_FLAG)


def setup_done() -> bool:
    return not SETUP_REQUIRED or os.path.exists(SETUP_DONE)


PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{title}</title>
<style>body{{font:16px/1.5 system-ui,sans-serif;max-width:34rem;margin:12vh auto;padding:0 1.25rem;color:#1d2330}}
h1{{font-size:1.4rem}}button,a.btn{{font:inherit;padding:.55rem 1rem;border-radius:.4rem;border:1px solid #1d2330;background:#1d2330;color:#fff;cursor:pointer;text-decoration:none;display:inline-block}}
button.ghost{{background:#fff;color:#1d2330}}form{{display:inline}}p.small{{color:#5b6474;font-size:.9rem}}</style></head>
<body><h1>{title}</h1>{body}<p class="small">Hosted by HostMyAgents</p></body></html>"""


class Gate(BaseHTTPRequestHandler):
    server_version = "hma-gate"

    def log_message(self, fmt, *args):  # no request logs: query strings carry the token
        pass

    def _claimed(self) -> bool:
        raw = self.headers.get("Cookie", "")
        try:
            jar = SimpleCookie(raw)
        except Exception:
            return False
        return COOKIE in jar and token_ok(jar[COOKIE].value)

    def _send(self, code, body="", headers=None, ctype="text/html; charset=utf-8"):
        data = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _page(self, code, title, body, headers=None):
        self._send(code, PAGE.format(title=html.escape(title), body=body), headers)

    def _same_origin(self) -> bool:
        origin = self.headers.get("Origin")
        if not origin:
            return True  # SameSite=Lax already keeps the cookie off cross-site POSTs
        host = self.headers.get("X-Forwarded-Host") or self.headers.get("Host", "")
        return urlsplit(origin).netloc == host

    # forwardAuth and the /.hma/ pages share one handler
    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/auth":
            return self._auth()
        if path == "/.hma/health":
            return self._health()
        if path == "/.hma/claim":
            return self._claim()
        if path in ("/.hma", "/.hma/"):
            return self._status()
        self._send(404, "not found", ctype="text/plain")

    do_HEAD = do_GET

    def do_POST(self):
        path = urlsplit(self.path).path
        if path not in ("/.hma/open", "/.hma/close"):
            return self._send(404, "not found", ctype="text/plain")
        if not (self._claimed() and self._same_origin()):
            return self._page(403, "Not allowed", "<p>Only the owner of this server can change this.</p>")
        if path == "/.hma/open":
            os.makedirs(STATE_DIR, exist_ok=True)
            open(OPEN_FLAG, "w").close()
            return self._send(303, "", {"Location": "/"})
        if is_open():
            os.remove(OPEN_FLAG)
        self._send(303, "", {"Location": "/.hma/"})

    def _auth(self):
        if setup_done() and (is_open() or self._claimed()):
            return self._send(200, "", ctype="text/plain")
        method = self.headers.get("X-Forwarded-Method", "GET")
        accept = self.headers.get("Accept", "")
        if method == "GET" and "text/html" in accept:
            where = f"https://{PUBLIC_HOST}/.hma/" if PUBLIC_HOST else "/.hma/"
            return self._send(302, "", {"Location": where})
        self._send(401, "This app is private until its owner finishes setting it up.", ctype="text/plain")

    def _claim(self):
        token = parse_qs(urlsplit(self.path).query).get("t", [""])[0]
        if not token_ok(token):
            return self._page(403, "This link isn't valid",
                              "<p>Use the setup link from your HostMyAgents dashboard.</p>")
        cookie = (f"{COOKIE}={token}; Path=/; Max-Age=31536000; HttpOnly; Secure; SameSite=Lax")
        self._send(303, "", {"Location": "/.hma/", "Set-Cookie": cookie})

    def _status(self):
        name = html.escape(APP_NAME)
        if not setup_done():
            return self._page(503, f"{name} is being set up",
                              "<p>We're finishing setting it up. This takes a minute or two: reload this page shortly.</p>",
                              {"Retry-After": "30"})
        if self._claimed():
            if is_open():
                body = (f"<p>{name} is open to everyone.</p><p><a class='btn' href='/'>Go to {name}</a> "
                        "<form method='post' action='/.hma/close'><button class='ghost'>Make it private again</button></form></p>")
            else:
                body = (f"<p>Only you can reach {name} while you set it up. Sign in with the details from your "
                        "HostMyAgents dashboard, or create your admin account if it asks you to.</p>"
                        f"<p><a class='btn' href='/'>Set up {name}</a></p>"
                        "<p>When you have finished, let everyone else in:</p>"
                        "<form method='post' action='/.hma/open'><button class='ghost'>Open it to everyone</button></form>")
            return self._page(200, name, body)
        if is_open():
            return self._send(302, "", {"Location": "/"})
        self._page(401, f"{name} is being set up",
                   "<p>Its owner hasn't opened it yet. If this is your server, use the setup link "
                   "from your HostMyAgents dashboard.</p>")

    def _health(self):
        if not setup_done():
            return self._send(503, "setting up", ctype="text/plain")
        if not HEALTH_UPSTREAM:
            return self._send(503, "no upstream", ctype="text/plain")
        try:
            req = urllib.request.Request(HEALTH_UPSTREAM + HEALTH_PATH, method="GET")
            with urllib.request.urlopen(req, timeout=5) as r:
                code = r.status
        except urllib.error.HTTPError as e:
            code = e.code
        except Exception:
            code = 599
        ok = code < HEALTH_BELOW
        self._send(200 if ok else 503, "ok" if ok else "app not answering", ctype="text/plain")


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", PORT), Gate).serve_forever()
