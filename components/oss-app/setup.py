"""One-off set-up steps for an open-source app hosted by manidae-cloud.

Some apps need a step after they first start before a customer may see them: change the
fixed admin password the image ships with (an HTTP call to the app's own API), or create
the first admin with the app's own command (`python manage.py createsuperuser`, run inside
the app container). The steps are data from the catalogue (secrets/oss-app/setup.json),
never per-app code; this script is the same for every app.

It runs once, as a short-lived container in the app's compose project:
  1. stops at once if /state/setup-done exists (a redeploy runs it again);
  2. waits until the app answers its health check;
  3. runs each step in order, retrying while the app finishes starting (migrations);
  4. writes /state/setup-done. Until then the claim gate keeps everyone out, the
     customer included, and /.hma/health answers 503, so the platform doesn't call the
     server ready.

Steps (JSON list; values may use {{env.NAME}} from the app's env file and
{{captured.NAME}} from an earlier HTTP step's JSON reply):
  {"method": "POST", "path": "/api/...", "json_body": {...}, "headers": {...},
   "capture": {"NAME": "json.key"}, "expect_status_below": 300, "expect_status_in": [401]}
  {"exec": ["python", "manage.py", "createsuperuser", "--noinput"],
   "ok_exit_codes": [0], "ok_if_output": "already exists"}

Exec steps talk to Docker through its socket, so this container has the socket mounted.
It has no route from the internet (Traefik never sends traffic to it) and exits when done.
Output is printed with the app's secrets masked. Standard library only.
"""
import http.client
import json
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

STEPS_FILE = os.environ.get("STEPS_FILE", "/setup/steps.json")
APP_ENV_FILE = os.environ.get("APP_ENV_FILE", "/setup/app.env")
UPSTREAM = os.environ.get("UPSTREAM", "").rstrip("/")
HEALTH_PATH = os.environ.get("HEALTH_PATH", "/") or "/"
# The app's own health check may be on another port than the routed one (DeepTutor: API on
# 8001, UI on 3782), and may fail on 4xx like curl -f does. Unset: the routed port, below 500.
HEALTH_UPSTREAM = (os.environ.get("HEALTH_UPSTREAM", "") or UPSTREAM).rstrip("/")
HEALTH_BELOW = int(os.environ.get("HEALTH_BELOW", "") or 500)
PUBLIC_HOST = os.environ.get("PUBLIC_HOST", "").strip()
STATE_DIR = os.environ.get("STATE_DIR", "/state")
DONE = os.path.join(STATE_DIR, "setup-done")
DOCKER_SOCK = os.environ.get("DOCKER_SOCK", "/var/run/docker.sock")
APP_SERVICE = os.environ.get("APP_SERVICE", "app")
WAIT_S = int(os.environ.get("WAIT_S", "900"))
RETRY_PAUSE_S = float(os.environ.get("RETRY_PAUSE_S", "6"))


def read_env(path: str) -> dict:
    env = {}
    try:
        with open(path) as f:
            for line in f:
                line = line.rstrip("\n")
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    env[k] = v
    except FileNotFoundError:
        pass
    return env


ENV = read_env(APP_ENV_FILE)
CAPTURED: dict = {}


def mask(text: str) -> str:
    """Hide the app's secrets and every captured value (session tokens) in printed text."""
    for v in sorted({*ENV.values(), *map(str, CAPTURED.values())}, key=len, reverse=True):
        if len(v) >= 6:
            text = text.replace(v, "***")
    return text


def log(msg: str) -> None:
    print(mask(msg), flush=True)


def template(val):
    if isinstance(val, str):
        return re.sub(r"\{\{\s*(env|captured)\.([A-Za-z0-9_]+)\s*\}\}",
                      lambda m: str((ENV if m.group(1) == "env" else CAPTURED).get(m.group(2), "")), val)
    if isinstance(val, dict):
        return {k: template(v) for k, v in val.items()}
    if isinstance(val, list):
        return [template(v) for v in val]
    return val


# --- HTTP to the app -------------------------------------------------------------------

def call_app(method: str, path: str, body=None, headers=None, timeout=20, base=None):
    data = None
    hdrs = {"Accept": "application/json"}
    if PUBLIC_HOST:
        # Apps that check the Host header (Django's ALLOWED_HOSTS) expect their public name.
        hdrs.update({"Host": PUBLIC_HOST, "X-Forwarded-Host": PUBLIC_HOST, "X-Forwarded-Proto": "https"})
    if body is not None:
        data = json.dumps(body).encode()
        hdrs["Content-Type"] = "application/json"
    hdrs.update(headers or {})
    req = urllib.request.Request((base or UPSTREAM) + path, data=data, method=method, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode(errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(errors="replace")


def wait_for_app() -> bool:
    deadline = time.time() + WAIT_S
    while time.time() < deadline:
        try:
            code, _ = call_app("GET", HEALTH_PATH, timeout=5, base=HEALTH_UPSTREAM)
            if code < HEALTH_BELOW:
                return True
        except Exception:
            pass
        time.sleep(2)
    return False


def run_http(step: dict) -> tuple[bool, str]:
    code, text = call_app(step.get("method", "POST"), template(step["path"]),
                      template(step["json_body"]) if step.get("json_body") is not None else None,
                      template(step.get("headers") or {}))
    want = step.get("expect_status_in")
    ok = code in want if want else code < int(step.get("expect_status_below", 300))
    if ok and step.get("capture"):
        data = json.loads(text)
        for name, dotted in step["capture"].items():
            cur = data
            for part in dotted.split("."):
                cur = cur[int(part)] if isinstance(cur, list) else cur[part]
            CAPTURED[name] = cur
    # A reply can hold a session token: print it only when the step failed, masked first.
    return ok, f"HTTP {code}" if ok else f"HTTP {code} {mask(text)[:200]}"


# --- Commands inside the app container (Docker Engine API over the socket) --------------

class UnixConnection(http.client.HTTPConnection):
    def __init__(self, path: str, timeout: float = 300):
        super().__init__("localhost", timeout=timeout)
        self._path = path

    def connect(self):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(self.timeout)
        s.connect(self._path)
        self.sock = s


def docker(method: str, path: str, body=None):
    c = UnixConnection(DOCKER_SOCK)
    c.request(method, path, body=json.dumps(body) if body is not None else None,
              headers={"Content-Type": "application/json", "Host": "docker"})
    r = c.getresponse()
    data = r.read()
    c.close()
    if r.status >= 400:
        raise RuntimeError(f"docker {method} {path}: {r.status} {data[:200]!r}")
    return json.loads(data) if data and r.getheader("Content-Type", "").startswith("application/json") else data


def app_container() -> str:
    """The app container of this compose project (found from this container's own labels)."""
    me = docker("GET", f"/containers/{socket.gethostname()}/json")
    project = me["Config"]["Labels"]["com.docker.compose.project"]
    filters = json.dumps({"label": [f"com.docker.compose.project={project}",
                                    f"com.docker.compose.service={APP_SERVICE}"]})
    found = docker("GET", "/containers/json?filters=" + urllib.parse.quote(filters))
    if not found:
        raise RuntimeError(f"no running '{APP_SERVICE}' container in project {project}")
    return found[0]["Id"]


def run_exec(step: dict) -> tuple[bool, str]:
    cid = app_container()
    ex = docker("POST", f"/containers/{cid}/exec",
                {"Cmd": template(step["exec"]), "AttachStdout": True, "AttachStderr": True, "Tty": True})
    out = docker("POST", f"/exec/{ex['Id']}/start", {"Detach": False, "Tty": True})
    out = out.decode(errors="replace") if isinstance(out, bytes) else json.dumps(out)
    code = docker("GET", f"/exec/{ex['Id']}/json")["ExitCode"]
    ok = code in step.get("ok_exit_codes", [0])
    if not ok and step.get("ok_if_output") and re.search(step["ok_if_output"], out, re.I):
        ok = True   # e.g. "already exists" when a half-finished earlier run made the admin
    return ok, f"exit {code}" if ok else f"exit {code} {mask(out.strip())[-300:]}"


def main() -> int:
    if os.path.exists(DONE):
        log("set-up already done")
        return 0
    with open(STEPS_FILE) as f:
        steps = json.load(f)
    if not steps:
        os.makedirs(STATE_DIR, exist_ok=True)
        open(DONE, "w").close()
        return 0
    log(f"waiting for the app at {HEALTH_UPSTREAM}{HEALTH_PATH}")
    if not wait_for_app():
        log(f"the app didn't answer within {WAIT_S}s")
        return 1
    for i, step in enumerate(steps):
        kind = "exec" if "exec" in step else "http"
        tries = int(step.get("retries", 10))
        for attempt in range(1, tries + 1):
            try:
                ok, detail = run_exec(step) if kind == "exec" else run_http(step)
            except Exception as e:   # the app may still be migrating: try again
                ok, detail = False, f"{type(e).__name__}: {e}"
            log(f"step {i + 1}/{len(steps)} ({kind}) attempt {attempt}: {'ok' if ok else 'failed'} - {detail}")
            if ok:
                break
            if attempt == tries:
                return 1
            time.sleep(RETRY_PAUSE_S)
    os.makedirs(STATE_DIR, exist_ok=True)
    tmp = DONE + ".tmp"
    open(tmp, "w").close()
    os.replace(tmp, DONE)
    log("set-up done")
    return 0


if __name__ == "__main__":
    sys.exit(main())
