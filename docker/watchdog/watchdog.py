"""Host-side liveness fallback; GitHub remains the sole work scheduler."""
import base64
import datetime
import json
import os
from pathlib import Path
import re
import subprocess
import time
import urllib.error
import urllib.request

REPO = "mrmap-community/mrmap-agent"
BASE = f"/repos/{REPO}"
WORKFLOW = BASE + "/actions/workflows/agent.yml"
VARIABLE = BASE + "/actions/variables/AGENT_ENABLED"
KEY = "/run/secrets/watchdog_key"
STATE = Path("/var/lib/mrmap-watchdog/last-attempt")
POLL = 300
STALE = 1200
ACTIVE = ("queued", "in_progress", "requested", "waiting", "pending")


def b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=")


def jwt(client_id, now):
    header = b64(b'{"alg":"RS256","typ":"JWT"}')
    payload = b64(json.dumps({"iat": now - 60, "exp": now + 540, "iss": client_id}).encode())
    data = header + b"." + payload
    signature = subprocess.run(
        ["/usr/bin/openssl", "dgst", "-sha256", "-sign", KEY],
        input=data, capture_output=True, check=True, timeout=10,
    ).stdout
    return (data + b"." + b64(signature)).decode()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class GitHub:
    def __init__(self, client_id, installation_id):
        if not re.fullmatch(r"[A-Za-z0-9.]+", client_id) or not re.fullmatch(r"[0-9]+", installation_id):
            raise ValueError("Invalid watchdog GitHub App identity")
        self.client_id = client_id
        self.installation_id = installation_id
        self.token = None
        self.refresh_at = 0

    @staticmethod
    def request(method, path, token, body=None):
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(
            "https://api.github.com" + path, data=data, method=method,
            headers={"Authorization": "Bearer " + token,
                     "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28",
                     "Content-Type": "application/json",
                     "User-Agent": "mrmap-dispatch-watchdog"},
        )
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=20) as response:
            raw = response.read(1048577)
            if len(raw) > 1048576:
                raise ValueError("Oversized API response")
            return json.loads(raw) if raw else {}

    def installation_token(self):
        if not self.token or time.monotonic() >= self.refresh_at:
            result = self.request(
                "POST", "/app/installations/" + self.installation_id + "/access_tokens",
                jwt(self.client_id, int(time.time())),
                {"repositories": ["mrmap-agent"],
                 "permissions": {"actions": "write", "actions_variables": "read"}},
            )
            self.token = result["token"]
            self.refresh_at = time.monotonic() + 2700
        return self.token

    def call(self, method, path, body=None):
        try:
            return self.request(method, path, self.installation_token(), body)
        except urllib.error.HTTPError as error:
            if error.code == 401:
                self.token = None
            raise


def enabled(api):
    return api("GET", VARIABLE)["value"] == "true"


def runs(api, query):
    result = api("GET", WORKFLOW + "/runs?" + query)
    items = result["workflow_runs"]
    if not isinstance(items, list):
        raise ValueError("Invalid run list")
    return items


def last_attempt(state):
    try:
        # Corrupt/unreadable state is an error, not permission to dispatch.
        return int(state.read_text())
    except FileNotFoundError:
        return None


def record_attempt(state, now):
    # Write before the POST (also when the server response may be lost).
    temporary = state.with_suffix(".tmp")
    with temporary.open("w") as stream:
        stream.write(str(int(now)))
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, state)
    directory = os.open(state.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def tick(api, state, now, mode):
    if mode not in {"observe", "dispatch"}:
        raise ValueError("Invalid watchdog mode")
    if not enabled(api):
        return "paused"
    if api("GET", WORKFLOW)["state"] != "active":
        return "workflow disabled"
    recent = runs(api, "branch=main&per_page=1")
    if recent:
        created = datetime.datetime.strptime(recent[0]["created_at"], "%Y-%m-%dT%H:%M:%SZ")
        if now - created.replace(tzinfo=datetime.timezone.utc).timestamp() < STALE:
            return "recent dispatcher"
    # Check every active status independently: an older waiting run can be
    # hidden by recent completed runs in an unfiltered history.
    for status in ACTIVE:
        if runs(api, "status=" + status + "&per_page=1"):
            return "dispatcher active"
    previous = last_attempt(state)
    if previous is not None and now - previous < STALE:
        return "dispatch cooldown"
    # Recheck the kill switch just before the only mutation. The dispatcher
    # itself also checks AGENT_ENABLED for requests without explicit inputs.
    if not enabled(api):
        return "paused"
    if mode == "observe":
        return "would dispatch (observe only)"
    record_attempt(state, now)
    api("POST", WORKFLOW + "/dispatches", {"ref": "main"})
    return "dispatch requested; awaiting GitHub run visibility"


def error_delay(error, now):
    if not isinstance(error, urllib.error.HTTPError) or error.code not in {403, 429}:
        return POLL
    headers = error.headers or {}
    delay = STALE
    retry = headers.get("Retry-After", "")
    if retry.isdecimal():
        delay = max(delay, int(retry))
    reset = headers.get("X-RateLimit-Reset", "")
    if headers.get("X-RateLimit-Remaining") == "0" and reset.isdecimal():
        delay = max(delay, int(reset) - int(now) + 1)
    return delay


def main():
    mode = os.environ.get("WATCHDOG_MODE", "observe")
    if mode not in {"observe", "dispatch"}:
        raise ValueError("Invalid watchdog mode")
    github = GitHub(os.environ["WATCHDOG_APP_CLIENT_ID"], os.environ["WATCHDOG_INSTALLATION_ID"])
    print("Watchdog started in", mode, "mode", flush=True)
    while True:
        try:
            print(tick(github.call, STATE, time.time(), mode), flush=True)
            delay = POLL
        except Exception as error:
            # Never log credentials, request/response data or exception strings.
            code = error.code if isinstance(error, urllib.error.HTTPError) else ""
            delay = error_delay(error, time.time())
            print("Watchdog deferred:", type(error).__name__, code, "retry in", delay, "seconds", flush=True)
        time.sleep(delay)


if __name__ == "__main__":
    main()
