"""Root-only local registrar and unprivileged GitHub runner lifecycle.

Only the registrar gets the dedicated GitHub App key. The runner bootstrap
can reach the root-only Unix socket; jobs run with a different UID and no
supplementary groups/capabilities. Never expose the registrar over TCP.
"""
import base64
import collections
import json
import os
import pwd
import re
import signal
import socket
import socketserver
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.request

REPO = "mrmap-community/mrmap-agent"
ORG = "mrmap-community"
GROUP = "mrmap-production"
GROUP_ID = 4


def registration_scope():
    scope = os.environ.get("RUNNER_REGISTRATION_SCOPE", "repository")
    if scope not in {"repository", "organization"}:
        raise ValueError("Invalid registration scope")
    return scope

SOCKET = "/run/mrmap-registrar/registrar.sock"
HOME = "/home/runner"
NAME = re.compile(r"mrmap-runner-docker-[0-9a-f]{12}")
POOLS = {"mrmap-agent", "mrmap-agent-pilot"}
KEY = "/run/secrets/registrar_key"


def b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=")


def jwt(client_id, now, sign):
    header = b64(b'{"alg":"RS256","typ":"JWT"}')
    payload = b64(json.dumps({"iat": now - 60, "exp": now + 540, "iss": client_id}).encode())
    data = header + b"." + payload
    return (data + b"." + b64(sign(data))).decode()


def sign(data):
    return subprocess.run(
        ["/usr/bin/openssl", "dgst", "-sha256", "-sign", KEY],
        input=data, capture_output=True, check=True, timeout=10,
    ).stdout


class GitHub:
    def __init__(self, client_id, installation_id):
        if not re.fullmatch(r"[A-Za-z0-9]+(?:\.[A-Za-z0-9]+)*", client_id):
            raise ValueError("Invalid App client ID")
        if not installation_id.isdecimal():
            raise ValueError("Invalid App installation ID")
        self.client_id = client_id
        self.installation_id = installation_id
        self.scope = registration_scope()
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
                     "User-Agent": "mrmap-runner-registrar"},
        )
        with urllib.request.urlopen(request, timeout=20) as response:
            raw = response.read()
            return json.loads(raw) if raw else {}

    def installation_token(self):
        if not self.token or time.monotonic() >= self.refresh_at:
            token = jwt(self.client_id, int(time.time()), sign)
            data = self.request(
                "POST", "/app/installations/" + self.installation_id + "/access_tokens", token,
                ({"permissions": {"organization_self_hosted_runners": "write"}}
                 if self.scope == "organization" else
                 {"repositories": ["mrmap-agent"], "permissions": {"administration": "write"}}),
            )
            self.token = data["token"]
            self.refresh_at = time.monotonic() + 2700
        return self.token

    def registration(self):
        return self.request(
            "POST", (f"/orgs/{ORG}" if self.scope == "organization" else f"/repos/{REPO}")
            + "/actions/runners/registration-token",
            self.installation_token(),
        )["token"]

    def remove(self, name):
        if not isinstance(name, str) or not NAME.fullmatch(name):
            raise ValueError("Invalid runner name")
        # Names are unique to containers. Do not remove busy runners.
        token = self.installation_token()
        base = f"/orgs/{ORG}" if self.scope == "organization" else f"/repos/{REPO}"
        listing = (f"{base}/actions/runner-groups/{GROUP_ID}/runners"
                   if self.scope == "organization" else f"{base}/actions/runners")
        page = 1
        while True:
            data = self.request(
                "GET", f"{listing}?per_page=100&page={page}", token,
            )
            runners = data["runners"]
            for runner in runners:
                if runner["name"] == name:
                    if runner["busy"] or runner.get("status") != "offline":
                        raise RuntimeError("Runner is busy or online; refusing deletion")
                    try:
                        self.request("DELETE", f"{base}/actions/runners/{int(runner['id'])}", token)
                    except urllib.error.HTTPError as error:
                        if error.code != 404:
                            raise
                    return
            if len(runners) < 100:
                return
            page += 1


def validate(message):
    action = message.get("action")
    if action == "ping":
        return action, None
    name = message.get("name")
    if action not in {"register", "remove"} or not isinstance(name, str) or not NAME.fullmatch(name):
        raise ValueError("Invalid registrar request")
    return action, name


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        self.request.settimeout(10)
        try:
            # Linux kernel credential check, in addition to socket permissions.
            _, uid, _ = struct.unpack("3i", self.request.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            if uid != 0:
                raise PermissionError("Only root bootstrap may use registrar")
            action, name = validate(json.loads(self.rfile.readline(4096)))
            if action != "ping":
                now = time.monotonic()
                recent = self.server.recent
                while recent and recent[0] < now - 60:
                    recent.popleft()
                if len(recent) >= 120:
                    raise RuntimeError("Registration rate limited")
                recent.append(now)
            if action == "register":
                response = {"ok": True, "token": self.server.github.registration(),
                            "scope": self.server.github.scope}
            elif action == "remove":
                self.server.github.remove(name)
                response = {"ok": True}
            else:
                response = {"ok": True}
        except Exception as error:
            # Never log headers, bodies, key material, registration tokens or argv.
            print("Registrar request failed:", type(error).__name__, flush=True)
            response = {"ok": False}
        try:
            self.wfile.write(json.dumps(response).encode() + b"\n")
        except OSError:
            pass


def serve():
    if os.getuid() != 0:
        raise RuntimeError("Registrar requires root-only socket ownership")
    # Report the startup phase, but never credentials or request contents.
    print("Preparing registrar socket directory", flush=True)
    os.chmod(os.path.dirname(SOCKET), 0o700)
    try:
        os.unlink(SOCKET)
    except FileNotFoundError:
        pass
    with socketserver.UnixStreamServer(SOCKET, Handler) as server:
        print("Registrar socket bound", flush=True)
        os.chmod(SOCKET, 0o600)
        server.github = GitHub(os.environ["REGISTRAR_APP_CLIENT_ID"], os.environ["REGISTRAR_INSTALLATION_ID"])
        server.recent = collections.deque()
        print("Registrar ready", flush=True)
        server.serve_forever()


def call(action, name=None):
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(60)
        sock.connect(SOCKET)
        sock.sendall(json.dumps({"action": action, "name": name}).encode() + b"\n")
        with sock.makefile("rb") as stream:
            response = json.loads(stream.readline(65536))
    if not response.get("ok"):
        raise RuntimeError("Registrar rejected request")
    return response


def runner_name():
    name = "mrmap-runner-docker-" + socket.gethostname()
    if not NAME.fullmatch(name):
        raise RuntimeError("Expected Docker's unique default 12-hex hostname")
    return name


def runner_labels(pool, profile, name):
    if pool not in POOLS:
        raise ValueError("Invalid runner pool")
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", profile):
        raise ValueError("Invalid runner profile")
    if not NAME.fullmatch(name):
        raise ValueError("Invalid runner name")
    return (pool, "opencode", name, "mrmap-profile-" + profile)


def runner():
    pool = os.environ.get("RUNNER_POOL", "mrmap-agent-pilot")
    profile = os.environ.get("RUNNER_PROFILE", "default")
    subprocess.run(["/opt/mrmap-runner/gate", "check"], check=True)
    name = runner_name()
    labels = runner_labels(pool, profile, name)
    account = pwd.getpwnam("runner")
    child = None
    stopping = False
    registration_attempted = False
    env = dict(os.environ, HOME=HOME, USER="runner", LOGNAME="runner")
    # App credentials are never present in this service; fail closed if misconfigured.
    if any(key.startswith("REGISTRAR_") for key in env):
        raise RuntimeError("Registrar credentials must not be in the runner environment")

    def stop(signum, frame):
        nonlocal stopping
        stopping = True
        if child is not None and child.poll() is None:
            try:
                os.killpg(child.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass

    def run_as_runner(argv, child_env=env):
        nonlocal child
        if stopping:
            return 130
        child = subprocess.Popen(
            argv, cwd=HOME, env=child_env, user=account.pw_uid, group=account.pw_gid,
            extra_groups=[], start_new_session=True,
        )
        if stopping and child.poll() is None:
            stop(signal.SIGTERM, None)
        code = child.wait()
        child = None
        return code

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        # Root never follows or executes agent-owned cache/work files.
        # Remove stale local registration data as the unprivileged user.
        if run_as_runner(["/usr/bin/rm", "-f", ".runner", ".credentials", ".credentials_rsaparams",
                          ".env", ".path", ".service", "run-helper.sh"]) != 0:
            return 1
        token = None
        for attempt in range(5):
            if stopping:
                return 130
            try:
                registration = call("register", name)
                if registration.get("scope", "repository") != registration_scope():
                    raise RuntimeError("Registrar and runner scopes differ")
                token = registration["token"]
                break
            except (OSError, RuntimeError, ValueError):
                time.sleep(min(2 ** attempt, 15))
        if token is None:
            return 1
        if stopping:
            return 130
        registration_attempted = True
        # The short-lived token is used only before any GitHub job starts.
        config_env = dict(env, ACTIONS_RUNNER_INPUT_TOKEN=token)
        code = run_as_runner(
            [HOME + "/config.sh", "--url", "https://github.com/" +
             (ORG if registration_scope() == "organization" else REPO),
             *(["--runnergroup", GROUP] if registration_scope() == "organization" else []),
             "--unattended", "--disableupdate", "--name", name,
             "--labels", ",".join(labels), "--work", "_work"],
            config_env,
        )
        del config_env, token
        if code != 0 or stopping:
            return code
        print("Registered", name, "pool", pool, "profile", profile, flush=True)
        return run_as_runner([HOME + "/run.sh"])
    finally:
        if registration_attempted:
            # The registrar deletes the exact name; no removal token enters the job process.
            # GitHub may still report a just-stopped runner busy; leave it for operator cleanup.
            try:
                call("remove", name)
            except (OSError, RuntimeError, ValueError):
                print("Could not remove", name, "- inspect runner settings", flush=True)


if __name__ == "__main__":
    try:
        mode = sys.argv[1]
        if mode == "registrar":
            serve()
        elif mode == "ping":
            call("ping")
        elif mode == "runner":
            sys.exit(runner())
        else:
            raise ValueError("Unknown mode")
    except Exception as error:
        print("Fleet process failed:", type(error).__name__, flush=True)
        sys.exit(1)
