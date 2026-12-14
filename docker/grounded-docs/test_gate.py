"""Run inside a fresh disposable root container with the fleet's gate mounted."""
import fcntl
import os
from pathlib import Path
import signal
import subprocess
import time
import unittest


class GateTests(unittest.TestCase):
    def test_admission(self):
        base = Path("/var/lib/mrmap-grounded")
        base.mkdir(mode=0o755)
        state = base / "state"
        state.mkdir(mode=0o755)
        gate = base / "gate"
        identity = base / "identity"
        wrapper = ["/bin/bash", "/gate", "worker"]
        self.assertNotEqual(subprocess.run(wrapper).returncode, 0)
        gate.touch(mode=0o444)
        stat = gate.stat()
        identity.write_text(f"{stat.st_dev}:{stat.st_ino}\n")
        identity.chmod(0o444)
        executable = Path("/home/runner/bin/Runner.Worker.real")
        executable.parent.mkdir(parents=True)
        executable.write_text("#!/bin/sh\necho admitted\nexec /bin/cat\n")
        executable.chmod(0o755)

        def start():
            child = subprocess.Popen(wrapper, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
            self.addCleanup(child.stdout.close)
            self.addCleanup(child.stdin.close)
            self.addCleanup(child.wait)
            self.addCleanup(child.kill)
            return child

        readers = [start() for _ in range(8)]
        for child in readers:
            self.assertEqual(child.stdout.readline(), b"admitted\n")
        with gate.open() as first, gate.open() as other:
            for child in readers:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(first, fcntl.LOCK_EX | fcntl.LOCK_NB)
                child.send_signal(signal.SIGKILL)
                child.wait()
            fcntl.flock(first, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(BlockingIOError):
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            waiting = start()
            deadline = time.monotonic() + 10
            while not any("->" in line and f":{stat.st_ino} " in line
                          for line in Path("/proc/locks").read_text().splitlines()):
                self.assertLess(time.monotonic(), deadline, "shared waiter never reached kernel lock")
            fcntl.flock(first, fcntl.LOCK_UN)
            self.assertEqual(waiting.stdout.readline(), b"admitted\n")
            waiting.stdin.close()
            self.assertEqual(waiting.wait(), 0)
        (state / "pending.json").touch()
        self.assertEqual(subprocess.run(wrapper).returncode, 75)
        gate.rename(base / "retired")
        gate.touch(mode=0o444)
        self.assertNotEqual(subprocess.run(wrapper).returncode, 0)
        gate.chmod(0o666)
        self.assertNotEqual(subprocess.run(wrapper).returncode, 0)


if __name__ == "__main__":
    unittest.main()
