"""Integration with real Docker containers, networks, volumes and crash persistence."""
import fcntl
import contextlib
import io
import os
from pathlib import Path
import signal
import tarfile
import tempfile
import unittest
from unittest.mock import patch
import uuid

import candidate
import lifecycle as host


class ProvenanceTests(unittest.TestCase):
    def test_identity(self):
        valid = dict(id=17, repository=dict(full_name=candidate.REPO),
                     head_repository=dict(full_name=candidate.REPO), workflow_id=88,
                     path=candidate.WORKFLOW, event="schedule", status="completed",
                     conclusion="success", head_branch="main")
        candidate.provenance(valid, "17", 88)
        for key, value in dict(id=18, repository=dict(full_name="fork"),
                               head_repository=dict(full_name="fork"), workflow_id=99,
                               path="other", event="pull_request", status="in_progress",
                               conclusion="failure", head_branch="patch").items():
            with self.subTest(key=key), self.assertRaises(ValueError):
                candidate.provenance(dict(valid, **{key: value}), "17", 88)

    def test_artifact_checks(self):
        run = dict(id=17, repository=dict(full_name=candidate.REPO),
                   head_repository=dict(full_name=candidate.REPO), workflow_id=88,
                   path=candidate.WORKFLOW, event="schedule", status="completed",
                   conclusion="success", head_branch="main", head_sha="source")
        valid = dict(id=23, name="grounded-index-17", expired=False,
                     expires_at="2099-01-01T00:00:00Z", digest="sha256:" + "a" * 64,
                     workflow_run=dict(id=17, head_sha="source"))
        for records in ([valid], [valid, valid], [dict(valid, expired=True)],
                        [dict(valid, expires_at="2020-01-01T00:00:00Z")],
                        [dict(valid, workflow_run=dict(id=18, head_sha="other"))],
                        [dict(valid, digest=None)]):
            responses = [dict(default_branch="main"), dict(path=candidate.WORKFLOW, id=88),
                         run, [dict(artifacts=records)]]
            with patch.object(candidate, "api", side_effect=responses):
                if records == [valid]:
                    self.assertEqual(candidate.artifact("17"), valid)
                else:
                    with self.assertRaises((ValueError, TypeError)):
                        candidate.artifact("17")


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        base = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.state = base / "state"
        self.state.mkdir(mode=0o755)
        self.server = "grounded-test-" + uuid.uuid4().hex
        for key, value in [("BASE", base), ("STATE", self.state), ("SERVER", self.server), ("HERE", base)]:
            self.stack.enter_context(patch.object(host, key, value))
        for name, value in [("baseline", "empty"), ("gate", ""), ("accepted", "test"), ("identity", "test")]:
            (base / name).write_text(value)
        # Admission itself is exercised with eight real processes in test_gate.py.
        (base / "gate").write_text("exit 0")
        (base / "import-probe.sh").write_text('docker inspect -f "{{.State.Running}}" "$2" | grep -Fx true')
        self.docker_network()
        self.verify_fleet = host.verify_fleet
        self.stack.enter_context(patch.object(host, "verify_fleet"))
        self.image = "ghcr.io/arabold/docs-mcp-server@sha256:" + "a" * 64
        self.ids = [str(uuid.uuid4().int) for _ in range(4)]
        self.fail_import = False
        self.fail_probe = False
        self.crash = None
        self.docker = host.docker
        self.stack.enter_context(patch.object(host, "artifact", lambda run: {"digest": run}))
        self.stack.enter_context(patch.object(host, "download", self.download))
        self.stack.enter_context(patch.object(host, "docker", self.command))
        self.stack.enter_context(patch.object(host, "smoke", self.smoke))
        self.stack.enter_context(patch.object(host, "service_args", lambda volume, image:
                                              ["--init", "-v", volume + ":/data:ro", "alpine:3.22", "sleep", "600"]))
        self.addCleanup(self.clean_resources)

    def docker_network(self):
        host.docker("network", "create", "--internal", self.server)

    def download(self, item, path, files):
        with tarfile.open(path / "index.tar.gz", "w:gz") as archive:
            member = tarfile.TarInfo("index")
            data = item["digest"].encode()
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
        for name in files - {"SHA256SUMS", "index.tar.gz"}:
            (path / name).write_text(self.image if name == "image.txt" else ("mrmap-publication-v2-license" if name == "publication-policy.txt" else "test"))
        (path / "SHA256SUMS").write_text("".join(
            f"{candidate.digest(path / name)}  {name}\n" for name in candidate.FILES))
        if self.fail_import:
            (path / "index.tar.gz").write_bytes(b"corrupt")

    def command(self, *args, **kwargs):
        if args[0] == "pull":
            return ""  # CI pre-pulls both fixture images.
        result = self.docker(*args, **kwargs)
        if self.crash and self.crash(args):
            os.kill(os.getpid(), signal.SIGKILL)
        return result

    def smoke(self):
        active = host.inspect("container", self.server)
        self.assertTrue(active["State"]["Running"])
        self.assertIn("grounded-docs", active["NetworkSettings"]["Networks"][self.server]["Aliases"])
        volume = next(m for m in active["Mounts"] if m["Destination"] == "/data")
        self.assertFalse(volume["RW"])
        self.assertEqual(self.docker("exec", active["Id"], "cat", "/data/index"),
                         volume["Name"].removeprefix("grounded-index-"))
        if self.fail_probe and volume["Name"].endswith(self.ids[1]):
            raise RuntimeError("Injected smoke failure")

    def clean_resources(self):
        # Only resources in this test's randomly generated namespace.
        for run in self.ids:
            volume = "grounded-index-" + run
            for cid in self.docker("ps", "-aq", "--filter", "volume=" + volume).splitlines():
                self.docker("rm", "-f", cid)
            rec = host.read("import-" + run + ".json")
            if rec:
                host.clear_scratch(rec)
                host.discard_volume(rec)
            if host.inspect("volume", volume):
                self.docker("volume", "rm", volume)
        if host.inspect("network", self.server):
            self.docker("network", "rm", self.server)

    def active(self):
        obj = host.inspect("container", self.server)
        self.assertTrue(obj["State"]["Running"])
        return obj["Id"]

    def interrupted(self, params, boundary):
        child = os.fork()
        if child == 0:
            try:
                self.crash = boundary
                host.main(params)
            finally:
                os._exit(1)
        self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]), -signal.SIGKILL)

    def test_fleet_verification(self):
        base = host.BASE
        script = base / "identity-check"
        script.write_text(f"#!/bin/sh\nstat -Lc '%d:%i' {base}/gate {base}/state\n")
        script.chmod(0o755)
        base.chmod(0o755)
        (base / "fleet").write_text("8")
        (base / "images").write_text(self.docker("image", "inspect", "-f", "{{.Id}}", "alpine:3.22"))
        with host.lock(self.state), host.lock(base / "gate"):
            with self.assertRaisesRegex(ValueError, "Expected 8 verified coding clients, found 0"):
                self.verify_fleet()
            for _ in range(8):
                client = self.docker("run", "-d", "--network", self.server, "-v", f"{base}:{base}:ro",
                                     "-v", f"{script}:/opt/mrmap-runner/gate:ro", "alpine:3.22", "sleep", "600")
                self.addCleanup(self.docker, "rm", "-f", client)
            self.verify_fleet()
            script.write_text("#!/bin/sh\necho stale-bind-mount\n")
            with self.assertRaisesRegex(ValueError, "different lock namespace"):
                self.verify_fleet()

    def test_fleet_size_is_accepted_operator_value(self):
        base = host.BASE
        script = base / "identity-check"
        script.write_text(f"#!/bin/sh\nstat -Lc '%d:%i' {base}/gate {base}/state\n")
        script.chmod(0o755)
        base.chmod(0o755)
        (base / "images").write_text(self.docker("image", "inspect", "-f", "{{.Id}}", "alpine:3.22"))
        with host.lock(self.state), host.lock(base / "gate"):
            with self.assertRaisesRegex(ValueError, "Missing accepted fleet size"):
                self.verify_fleet()
            (base / "fleet").write_text("07\n")
            with self.assertRaisesRegex(ValueError, "Expected 7 verified coding clients, found 0"):
                self.verify_fleet()
            (base / "fleet").write_text("seven")
            with self.assertRaisesRegex(ValueError, "Invalid accepted fleet size"):
                self.verify_fleet()

    def test_busy_and_unaccepted(self):
        with contextlib.ExitStack() as stack:
            fd = os.open(self.state, os.O_RDONLY)
            stack.callback(os.close, fd)
            fcntl.flock(fd, fcntl.LOCK_EX)
            with self.assertRaises(SystemExit) as busy:
                host.main(["recover"])
            self.assertEqual(busy.exception.code, 75)
        with (host.BASE / "gate").open() as job:
            fcntl.flock(job, fcntl.LOCK_SH)
            host.main(["import", self.ids[0]])
            with self.assertRaises(SystemExit) as busy:
                host.main([self.ids[0]])
            self.assertEqual(busy.exception.code, 75)
            self.assertIsNone(host.inspect("container", self.server))
        (host.BASE / "accepted").unlink()
        with self.assertRaises(FileNotFoundError):
            host.main([self.ids[0]])

    def test_snapshot_reuse(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            self.download({"digest": "1"}, path, candidate.FILES | {"SHA256SUMS"})
            snapshot = path / "current"
            snapshot.write_text("test")
            self.assertTrue(candidate.matches_snapshot(path, snapshot))
            snapshot.write_text("changed")
            self.assertFalse(candidate.matches_snapshot(path, snapshot))
            (path / "index.tar.gz").write_bytes(b"damaged")
            with self.assertRaises(ValueError):
                candidate.matches_snapshot(path, snapshot)

    def test_transactions(self):
        a, b, c, other = self.ids
        host.main([a])
        first = self.active()
        with patch.object(host, "prepare", side_effect=AssertionError("reimport")):
            host.main([a])
        self.assertEqual(self.active(), first)
        self.fail_import = True
        with self.assertRaises(ValueError):
            host.main([b])
        self.assertEqual(self.active(), first)
        self.fail_import = False
        self.interrupted(["import", b], lambda args: args[:2] == ("volume", "create"))
        host.main(["import", b])
        self.fail_probe = True
        with self.assertRaises(RuntimeError):
            host.main([b])
        self.assertEqual(self.active(), first)
        self.interrupted([b], lambda args: args[0] == "rm" and args[1] == "-f")
        self.assertTrue((self.state / "pending.json").exists())
        host.main(["recover"])
        self.assertEqual(self.active(), first)
        self.fail_probe = False
        for action in ("create", "stop", "rename", "start"):
            with self.subTest(action=action):
                self.interrupted([b], lambda args: args[0] == action)
                host.main(["recover"])
                self.assertEqual(self.active(), first)
        host.main([b])
        second = self.active()
        self.assertNotEqual(second, first)
        host.main(["rollback", first])
        host.main(["rollback", first])
        self.assertEqual(self.active(), first)
        host.main(["rollback", second])
        # A separate stopped container keeps the oldest volume referenced.
        ref = self.docker("create", "-v", "grounded-index-" + a + ":/data:ro", "alpine:3.22")
        host.main([c])
        self.assertTrue(host.inspect("volume", "grounded-index-" + a))
        self.assertIsNone(host.inspect("container", first))
        self.assertTrue(host.inspect("container", second))
        self.docker("rm", ref)
        host.main(["recover"])
        self.assertIsNone(host.inspect("volume", "grounded-index-" + a))
        self.assertTrue(host.inspect("volume", "grounded-index-" + b))
        self.assertTrue(host.inspect("volume", "grounded-index-" + c))
        self.docker("volume", "create", "grounded-index-" + other)
        host.main(["import", other])
        self.assertNotEqual(host.read("import-" + other + ".json")["volume"], "grounded-index-" + other)
        host.main(["recover"])
        self.assertTrue(host.inspect("volume", "grounded-index-" + other))


if __name__ == "__main__":
    unittest.main()
