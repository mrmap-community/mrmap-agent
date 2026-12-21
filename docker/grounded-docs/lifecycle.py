"""Serialized host maintenance; pending.json is also the coding admission barrier."""
import contextlib
import fcntl
import json
import os
from pathlib import Path
import re
import signal
import shutil
import subprocess
import sys
import tempfile
import uuid

from candidate import FILES, artifact, download, require, validate

BASE = Path("/var/lib/mrmap-grounded")
STATE = BASE / "state"
HERE = Path(__file__).resolve().parent
SERVER = "mrmap-grounded-production"
LABEL = "org.mrmap.grounded.transaction"
PYTHON = "python:3.13-alpine"
# Keep locks across a parent SIGKILL until an in-flight child exits.
LOCKS = []


def call(*args, **kwargs):
    return subprocess.run(args, check=True, pass_fds=LOCKS, **kwargs)


def docker(*args, **kwargs):
    return call("docker", *args, stdout=subprocess.PIPE, **kwargs).stdout.decode().strip()


def inspect(kind, identifier):
    result = subprocess.run(["docker", kind, "inspect", identifier], capture_output=True, text=True)
    if result.returncode:
        missing = {f"Error response from daemon: No such {kind}: {identifier}",
                   f"Error: No such {kind}: {identifier}", f"Error: No such object: {identifier}"}
        if kind == "volume":
            missing.add(f"Error response from daemon: get {identifier}: no such volume")
        if kind == "network":
            missing.add(f"Error response from daemon: network {identifier} not found")
        if result.stderr.strip() in missing:
            return None
        raise RuntimeError(result.stderr)
    return json.loads(result.stdout)[0]


def sync():
    os.fsync(LOCKS[0])  # open state directory


def save(name, value):
    temporary = STATE / (name + ".new")
    with temporary.open("w") as stream:
        json.dump(value, stream)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(STATE / name)
    sync()


def read(name, default=None):
    try:
        return json.loads((STATE / name).read_text())
    except FileNotFoundError:
        return default


def remove(name):
    (STATE / name).unlink(missing_ok=True)
    sync()


@contextlib.contextmanager
def lock(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(f"Maintenance deferred: lock busy at {path}", file=sys.stderr)
            sys.exit(75)
        LOCKS.append(fd)
        try:
            yield
        finally:
            LOCKS.pop()
    finally:
        os.close(fd)


def owned(obj, token, kind):
    require(obj is not None, f"Missing managed {kind}")
    labels = obj["Config"]["Labels"] if kind == "container" else obj["Labels"]
    require((labels or {}).get(LABEL) == token, f"Unmanaged {kind}")


def workspace(record):
    require(re.fullmatch(r"[a-f0-9]{32}", record["token"]), "Invalid import identity")
    return STATE / ("download-" + record["token"])


def clear_scratch(record):
    token = record["token"]
    for suffix in ("probe", "server", "extract"):
        obj = inspect("container", f"grounded-{token}-{suffix}")
        if obj:
            owned(obj, token, "container")
            docker("rm", "-f", obj["Id"])
    network = inspect("network", f"grounded-{token}")
    if network:
        owned(network, token, "network")
        require(not network["Containers"], "Import network still referenced")
        docker("network", "rm", network["Id"])
    directory = workspace(record)
    if directory.exists():
        require(directory.is_dir() and not directory.is_symlink() and directory.stat().st_uid == os.geteuid(),
                "Invalid import workspace")
        shutil.rmtree(directory)


def discard_volume(record):
    volume = record["volume"]
    obj = inspect("volume", volume)
    if obj:
        owned(obj, record["token"], "volume")
        require(not docker("ps", "-aq", "--filter", "volume=" + volume), "Index still referenced")
        docker("volume", "rm", volume)


def service_args(volume, image):
    return ["--memory", "2g", "--cpus", "2", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges", "-e", "DOCS_MCP_TELEMETRY=false",
            "-e", "DOCS_MCP_APP_TELEMETRY_ENABLED=false", "-v", volume + ":/data:ro",
            "-v", str(HERE / "hardened.json") + ":/hardened.json:ro", image, "mcp",
            "--config", "/hardened.json", "--protocol", "http", "--host", "0.0.0.0",
            "--port", "6280", "--read-only"]


def prepare(run_id):
    item = artifact(run_id)
    require(item, "Missing candidate")
    filename = f"import-{run_id}.json"
    record = read(filename)
    if record:
        require(record["digest"] == item["digest"], "Run artifact changed")
        if record.get("image"):
            owned(inspect("volume", record["volume"]), record["token"], "volume")
            return record
        clear_scratch(record)
        discard_volume(record)
    else:
        record = dict(volume="grounded-index-" + run_id, token=uuid.uuid4().hex, digest=item["digest"])
        if inspect("volume", record["volume"]):
            # Preserve the pre-migration volume, including one mounted by the baseline.
            record["volume"] += "-" + record["token"]
            require(not inspect("volume", record["volume"]), "Staging volume collision")
        save(filename, record)
    token, volume = record["token"], record["volume"]
    network = "grounded-" + token
    label = LABEL + "=" + token
    server = network + "-server"
    path = workspace(record)
    path.mkdir(mode=0o700)
    try:
        download(item, path, FILES | {"SHA256SUMS"})
        image = validate(path)
        # Bind-mounted case data must be readable by the host maintenance UID.
        try:
            docker("pull", image)
        except subprocess.CalledProcessError:
            with tempfile.TemporaryDirectory() as config:
                docker("--config", config, "pull", image)
        docker("pull", PYTHON)
        docker("volume", "create", "--label", label, volume)
        owned(inspect("volume", volume), token, "volume")
        docker("network", "create", "--internal", "--label", label, network)
        with (path / "index.tar.gz").open("rb") as stream:
            docker("run", "--rm", "-i", "--name", network + "-extract", "--label", label,
                   "--network", "none", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                   "-v", volume + ":/data", PYTHON, "tar", "-xzf", "-", "-C", "/data", stdin=stream)
        docker("run", "-d", "--name", server, "--label", label, "--network", network,
               *service_args(volume, image))
        call("bash", HERE / "import-probe.sh", network, server, path, network + "-probe", label)
    finally:
        clear_scratch(record)
    record["image"] = image
    save(filename, record)
    return record


def dormant(identifier):
    return "grounded-retained-" + identifier


def position(identifier, name, running):
    obj = inspect("container", identifier)
    require(obj and obj["Id"] == identifier, "Recorded service missing")
    if obj["State"]["Running"] and not running:
        docker("stop", identifier)
    if obj["Name"] != "/" + name:
        docker("rename", identifier, name)
    if running and not obj["State"]["Running"]:
        docker("start", identifier)


def smoke():
    call("bash", HERE / "smoke.sh", SERVER)


def recover():
    txn = read("pending.json")
    if txn is None:
        return
    history = read("history.json", {})
    if history.get("commit") != txn["token"]:
        # Initial create can succeed before its returned ID is recorded.
        if txn["reuse"]:
            position(txn["reuse"], dormant(txn["reuse"]), False)
        else:
            obj = inspect("container", txn.get("new") or ("grounded-new-" + txn["token"]))
            if obj:
                owned(obj, txn["token"], "container")
                docker("rm", "-f", obj["Id"])
        if txn["old"]:
            position(txn["old"], SERVER, True)
            smoke()
    remove("pending.json")


def switch(history, run_id, record, reuse=None):
    old = history.get("active")
    txn = dict(token=uuid.uuid4().hex, old=old, reuse=reuse)
    save("pending.json", txn)
    try:
        new = reuse
        if new is None:
            new = docker("create", "--name", "grounded-new-" + txn["token"], "--network", SERVER,
                         "--network-alias", "grounded-docs", "--restart", "unless-stopped",
                         "--label", LABEL + "=" + txn["token"], *service_args(record["volume"], record["image"]))
            txn["new"] = new
            save("pending.json", txn)
        if old:
            position(old, dormant(old), False)
        position(new, SERVER, True)
        smoke()
        garbage = list(history.get("retired", []))
        previous = history.get("previous")
        if previous and previous != new:
            garbage.append(previous)
        save("history.json", dict(retired=garbage, active=new, previous=old, run=run_id, prior_run=history.get("run"),
                                  commit=txn["token"]))
    finally:
        recover()


def clean(history):
    keep = {history.get("active"), history.get("previous")}
    for identifier in list(history.get("retired", [])):
        require(identifier not in keep, "Invalid retention state")
        obj = inspect("container", identifier)
        if obj:
            require(obj["Id"] == identifier and obj["Name"] == "/" + dormant(identifier)
                    and not obj["State"]["Running"], "Retired container changed")
            if LABEL in (obj["Config"]["Labels"] or {}):
                docker("rm", identifier)
            # Adopted legacy resources remain operator-owned.
        history["retired"].remove(identifier)
        save("history.json", history)
    for path in STATE.glob("import-*.json"):
        record = read(path.name)
        clear_scratch(record)
        if docker("ps", "-aq", "--filter", "volume=" + record["volume"]):
            continue
        discard_volume(record)
        remove(path.name)


def verify_fleet():
    network = inspect("network", SERVER)
    require(network and network["Internal"], "Missing internal production network")
    images = (BASE / "images").read_text().splitlines()
    require(images and all(re.fullmatch(r"sha256:[a-f0-9]{64}", image) for image in images),
            "Missing accepted runner image IDs")
    fleet_file = BASE / "fleet"
    require(fleet_file.is_file() and not fleet_file.is_symlink(), "Missing accepted fleet size")
    match = re.fullmatch(r"([0-9]+)\s*", fleet_file.read_text())
    require(match and 1 <= int(match.group(1)) <= 64, "Invalid accepted fleet size")
    expected_clients = int(match.group(1))
    history = read("history.json", {})
    pending = read("pending.json", {})
    service_ids = {history.get("active"), history.get("previous"), pending.get("new"),
                   (BASE / "baseline").read_text().strip()}
    expected = []
    for fd in reversed(LOCKS):  # gate first, then state
        info = os.fstat(fd)
        expected.append(f"{info.st_dev}:{info.st_ino}")
    count = 0
    for identifier in network["Containers"]:
        obj = inspect("container", identifier)
        if identifier in service_ids or (pending and (obj["Config"]["Labels"] or {}).get(LABEL) == pending["token"]):
            require(set(obj["NetworkSettings"]["Networks"]) == {SERVER} and not obj["HostConfig"]["PortBindings"]
                    and any(m["Destination"] == "/data" and not m["RW"] for m in obj["Mounts"]),
                    "Service network or read-only index configuration changed")
            require(pending or identifier == history.get("active", (BASE / "baseline").read_text().strip()),
                    "Inactive service unexpectedly attached")
            continue
        require(obj["Image"] in images and obj["State"]["Running"], "Unexpected MCP network client")
        require(any(m["Type"] == "bind" and m["Source"] == str(BASE) and m["Destination"] == str(BASE)
                    and not m["RW"] for m in obj["Mounts"]), "Invalid coding runner lock mount")
        actual = docker("exec", "--user", "1001", identifier, "/opt/mrmap-runner/gate", "identity")
        require(actual.splitlines() == expected, "Coding client sees a different lock namespace")
        count += 1
    require(count == expected_clients, f"Expected {expected_clients} verified coding clients, found {count}")


def checked_history():
    history = read("history.json")
    active = inspect("container", SERVER)
    if history is None:
        require(not inspect("container", SERVER + "-rollback"), "Resolve legacy rollback first")
        expected = (BASE / "baseline").read_text().strip()
        require(expected == (active["Id"] if active else "empty"), "Legacy baseline mismatch")
        if active:
            require(active["State"]["Running"], "Legacy baseline stopped")
            smoke()
        history = {"active": active["Id"] if active else None}
        save("history.json", history)
    require(history.get("active") == (active["Id"] if active else None), "Production identity changed")
    if active:
        require(active["State"]["Running"], "Active container stopped")
    return history


def main(args):
    command, *params = args
    if re.fullmatch(r"[1-9][0-9]*", command) and not params:
        command, params = "activate", [command]
    require((command in ("activate", "import") and len(params) == 1 and re.fullmatch(r"[1-9][0-9]*", params[0]))
            or (command == "recover" and not params)
            or (command == "rollback" and len(params) == 1 and re.fullmatch(r"[a-f0-9]{64}", params[0])),
            "Expected RUN_ID, import RUN_ID, recover, or rollback PREVIOUS_CONTAINER_ID")
    call("bash", HERE / "gate", "check")
    require(STATE.is_dir() and not STATE.is_symlink() and STATE.stat().st_uid == os.geteuid()
            and STATE.stat().st_mode & 0o777 == 0o755, "Invalid maintenance state directory")
    with lock(STATE):
        if command != "import":
            require((BASE / "accepted").read_bytes() == (BASE / "identity").read_bytes(),
                    "Fleet acceptance required")
        if (STATE / "pending.json").exists():
            require(command != "import", "Recover pending activation first")
            with lock(BASE / "gate"):
                verify_fleet()
                recover()
        history = read("history.json", {})
        same = command == "activate" and history.get("run") == params[0]
        if same:
            item = artifact(params[0])
            require(item and item["digest"] == read(f"import-{params[0]}.json")["digest"],
                    "Active artifact identity changed")
        record = None
        if command == "import" or (command == "activate" and not same):
            record = prepare(params[0])
            if command == "import":
                print("GROUNDED_INDEX_VOLUME=" + record["volume"])
                print("GROUNDED_DOCS_IMAGE=" + record["image"])
                return
        with lock(BASE / "gate"):
            verify_fleet()
            history = checked_history()
            if command == "rollback" and history["active"] != params[0]:
                require(history.get("previous") == params[0], "Unknown rollback target")
                switch(history, history.get("prior_run"), None, params[0])
            elif command == "activate" and not same:
                switch(history, params[0], record)
        history = read("history.json")
        clean(history)
        print(f"Active container {history.get('active')}, previous {history.get('previous')}")


if __name__ == "__main__":
    os.umask(0o077)
    signal.signal(signal.SIGINT, lambda *_: sys.exit(130))
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    main(sys.argv[1:])
