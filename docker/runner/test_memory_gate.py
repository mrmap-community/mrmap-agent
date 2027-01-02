"""Tests for the opt-in OTA memory gate (docker/runner/memory_gate.py).

The gate must be inert by default, must never fail the caller and must never
leak the token value into the generated configuration or the log.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
GATE = HERE / "memory_gate.py"
RUNNER_A = "mrmap-runner-docker-a9a305f4b870"
RUNNER_B = "mrmap-runner-docker-0123456789ab"
TOKEN_VALUE = "SECRETTOKEN-WERT-darf-nirgends-erscheinen"


def system_config(with_denies=True):
    policies = [{"action": "mcp.use", "resource": "github", "effect": "deny"}]
    if with_denies:
        policies += [
            {"action": "tool.use", "resource": f"gedaechtnis_{tool}:*", "effect": "deny"}
            for tool in (
                "memory_save", "memory_update", "memory_forget",
                "document_list", "document_versions", "document_pages", "document_read",
            )
        ]
    return {"permissions": [], "policies": policies}


class GateTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.work = self.root / "work"
        self.work.mkdir()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.token = self.root / "gedaechtnis-token"
        self.token.write_text(TOKEN_VALUE + "\n")
        os.chmod(self.token, 0o440)
        self.plugin_dir = self.root / "plugins" / "ota-sitzung-fabrik"
        self.plugin_dir.mkdir(parents=True)
        (self.plugin_dir / "index.js").write_text("export default {}")
        self.system_config = self.root / "opencode.json"
        self.system_config.write_text(json.dumps(system_config()))
        self.base_env = {
            "PATH": os.environ.get("PATH", ""),
            "RUNNER_NAME": RUNNER_A,
            "MEMORY_RUNNERS": RUNNER_A,
        }

    def run_gate(self, env_extra=None, work=True, repo=True, prepared_config=None):
        env = dict(self.base_env)
        env.update(env_extra or {})
        if prepared_config is not None:
            (self.work / "opencode.json").write_text(json.dumps(prepared_config))
        cmd = [sys.executable, "-I", str(GATE), "--token-path", str(self.token),
               "--system-config", str(self.system_config), "--plugin-dir", str(self.plugin_dir)]
        if work:
            cmd += ["--work", str(self.work)]
        if repo:
            cmd += ["--repo", str(self.repo)]
        proc = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout + proc.stderr

    def configs(self):
        out = {}
        for name, path in (("work", self.work / "opencode.json"),
                           ("repo", self.repo / ".opencode" / "opencode.json")):
            if path.exists():
                out[name] = json.loads(path.read_text())
        return out

    def test_disabled_by_default(self):
        out = self.run_gate(env_extra={"MEMORY_RUNNERS": ""})
        self.assertIn("disabled", out)
        self.assertEqual(self.configs(), {})

    def test_enabled_injects_all_three_layers(self):
        out = self.run_gate(prepared_config={
            "mcp": {"servers": {"orm-lens": {}, "playwright": {}}},
            "policies": [{"action": "mcp.use", "resource": "github", "effect": "deny"}],
        })
        self.assertIn("enabled", out)
        configs = self.configs()
        self.assertEqual(set(configs), {"work", "repo"})
        for name, config in configs.items():
            entry = config["mcp"]["servers"]["gedaechtnis"]
            self.assertEqual(entry["type"], "remote")
            self.assertEqual(entry["url"], "http://10.99.21.254:8091/gedaechtnis/mcp")
            self.assertEqual(entry["oauth"], False)
            self.assertEqual(entry["headers"]["Host"], "ota-erweiterungen")
            self.assertEqual(entry["headers"]["Authorization"],
                             "Bearer {file:%s}" % str(self.token))
            # The secret itself never lands in any configuration file.
            self.assertNotIn(TOKEN_VALUE, json.dumps(config))
            plugin = [e for e in config["plugin"] if e[0] == str(self.plugin_dir)]
            self.assertEqual(len(plugin), 1)
            self.assertEqual(plugin[0][1], {"server": ["gedaechtnis"], "identitaet": "mrmap-fabrik"})
            denied = {r["resource"] for r in config["policies"]
                      if r["action"] == "tool.use" and r["effect"] == "deny"}
            for tool in ("memory_save", "memory_update", "memory_forget",
                         "document_list", "document_versions", "document_pages", "document_read"):
                self.assertIn(f"gedaechtnis_{tool}:*", denied)
            # Read tools stay reachable: no deny rules for them.
            for tool in ("memory_recall", "memory_search", "document_search"):
                self.assertNotIn(f"gedaechtnis_{tool}:*", denied)
            # Untouched servers survive (checked on the pre-seeded job config).
            if name == "work":
                self.assertIn("orm-lens", config["mcp"]["servers"])
                self.assertIn("playwright", config["mcp"]["servers"])

    def test_idempotent(self):
        self.run_gate()
        out = self.run_gate()
        self.assertIn("enabled", out)
        config = self.configs()["work"]
        self.assertEqual(len([e for e in config["plugin"] if e[0] == str(self.plugin_dir)]), 1)
        self.assertEqual(len(config["policies"]), len({r["resource"] for r in config["policies"]}))

    def test_runner_not_listed_stays_inert(self):
        env = {"MEMORY_RUNNERS": RUNNER_B, "RUNNER_NAME": RUNNER_A}
        out = self.run_gate(env_extra=env)
        self.assertIn("runner not in MEMORY_RUNNERS", out)
        self.assertEqual(self.configs(), {})

    def test_malformed_variable_enables_nothing(self):
        for raw in ("*,mrmap-runner-docker-a9a305f4b870", "MRMAP-RUNNER-DOCKER-A9A305F4B870",
                    "mrmap-runner-docker-a9a305f4b870,", "all"):
            out = self.run_gate(env_extra={"MEMORY_RUNNERS": raw})
            self.assertIn("disabled", out, raw)
        self.assertEqual(self.configs(), {})

    def test_missing_token_disables(self):
        self.token.unlink()
        out = self.run_gate()
        self.assertIn("token file", out)
        self.assertEqual(self.configs(), {})

    def test_world_writable_token_disables(self):
        os.chmod(self.token, 0o666)
        out = self.run_gate()
        self.assertIn("token file", out)
        self.assertEqual(self.configs(), {})

    def test_missing_plugin_disables(self):
        (self.plugin_dir / "index.js").unlink()
        out = self.run_gate()
        self.assertIn("plugin", out)
        self.assertEqual(self.configs(), {})

    def test_missing_system_denies_disables(self):
        self.system_config.write_text(json.dumps(system_config(with_denies=False)))
        out = self.run_gate()
        self.assertIn("write denies", out)
        self.assertEqual(self.configs(), {})

    def test_partial_system_denies_disables(self):
        config = system_config()
        config["policies"] = [r for r in config["policies"]
                              if r.get("resource") != "gedaechtnis_memory_forget:*"]
        self.system_config.write_text(json.dumps(config))
        out = self.run_gate()
        self.assertIn("write denies", out)
        self.assertEqual(self.configs(), {})

    def test_foreign_mcp_url_rejected(self):
        for url in ("http://evil.example/gedaechtnis/mcp", "https://10.99.21.254:8091/gedaechtnis/mcp",
                    "http://10.99.21.254:9999/gedaechtnis/mcp"):
            out = self.run_gate(env_extra={"MEMORY_MCP_URL": url})
            self.assertIn("not allowlisted", out, url)
        self.assertEqual(self.configs(), {})

    def test_malformed_identity_rejected(self):
        for value in ("", "MRMAP", "a", "x" * 60, "mrmap fabrik"):
            out = self.run_gate(env_extra={"MEMORY_IDENTITAET": value})
            self.assertIn("disabled", out, value)
        self.assertEqual(self.configs(), {})

    def test_custom_identity_accepted(self):
        out = self.run_gate(env_extra={"MEMORY_IDENTITAET": "mrmap-fabrik-canary"})
        self.assertIn("identity mrmap-fabrik-canary", out)
        entry = [e for e in self.configs()["work"]["plugin"] if e[0] == str(self.plugin_dir)][0]
        self.assertEqual(entry[1]["identitaet"], "mrmap-fabrik-canary")

    def test_broken_job_config_disables_without_failing(self):
        (self.work / "opencode.json").write_text("{not json")
        out = self.run_gate(work=True)
        self.assertIn("not valid JSON", out)

    def test_missing_work_config_created_when_enabled(self):
        out = self.run_gate()
        self.assertIn("enabled", out)
        self.assertIn("gedaechtnis", self.configs()["work"]["mcp"]["servers"])

    def test_log_never_contains_token(self):
        out = self.run_gate()
        self.assertNotIn(TOKEN_VALUE, out)

    # --- checkout layer can never become part of a published patch ---------

    def make_git_repo(self):
        import subprocess
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        subprocess.run(["git", "-C", str(self.repo), "config", "user.email", "t@example.invalid"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "config", "user.name", "t"], check=True)
        (self.repo / "tracked.txt").write_text("x\n")
        subprocess.run(["git", "-C", str(self.repo), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-qm", "base"], check=True)

    def test_checkout_layer_is_excluded_from_git_add(self):
        self.make_git_repo()
        self.run_gate()
        import subprocess
        exclude = subprocess.run(
            ["git", "-C", str(self.repo), "rev-parse", "--git-common-dir"],
            capture_output=True, text=True, check=True).stdout.strip()
        exclude_dir = Path(exclude)
        if not exclude_dir.is_absolute():
            exclude_dir = self.repo / exclude_dir
        text = (exclude_dir / "info" / "exclude").read_text()
        self.assertIn("/.opencode/opencode.json", text)
        subprocess.run(["git", "-C", str(self.repo), "add", "-A"], check=True)
        staged = subprocess.run(["git", "-C", str(self.repo), "diff", "--cached", "--name-only"],
                                capture_output=True, text=True, check=True).stdout
        self.assertNotIn(".opencode", staged)
        # idempotent: no duplicated exclude lines on a second run
        self.run_gate()
        text2 = (exclude_dir / "info" / "exclude").read_text()
        self.assertEqual(text2.count("/.opencode/opencode.json"), 1)

    # --- observability marker for the quarantined phase log ------------------

    def test_state_marker_enabled(self):
        state = self.root / "gate.state"
        out = self.run_gate(env_extra={"MEMORY_GATE_STATE": str(state)})
        self.assertIn("read-only memory MCP enabled", out)
        self.assertEqual(state.read_text(), "enabled")

    def test_state_marker_disabled_and_never_publishes_details(self):
        state = self.root / "gate.state"
        out = self.run_gate(env_extra={"MEMORY_GATE_STATE": str(state),
                                       "MEMORY_RUNNERS": RUNNER_B})
        self.assertIn("runner not in MEMORY_RUNNERS", out)
        # Only the fixed word leaves the quarantined phase; no reasons,
        # no runner names, no token.
        self.assertEqual(state.read_text(), "disabled")
        self.assertNotIn(TOKEN_VALUE, state.read_text())

    def test_state_marker_written_on_unexpected_failure(self):
        state = self.root / "gate.state"
        # An unreadable token path type (directory) still yields a decision.
        broken = self.root / "token-dir"
        broken.mkdir()
        env = {"MEMORY_GATE_STATE": str(state)}
        cmd = [sys.executable, "-I", str(GATE), "--work", str(self.work),
               "--repo", str(self.repo), "--token-path", str(broken),
               "--system-config", str(self.system_config),
               "--plugin-dir", str(self.plugin_dir)]
        full = dict(self.base_env)
        full.update(env)
        proc = subprocess.run(cmd, capture_output=True, text=True, env=full, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(state.read_text(), "disabled")

    def test_no_state_file_requested_writes_nothing(self):
        out = self.run_gate()
        self.assertIn("read-only memory MCP enabled", out)
        self.assertEqual(list(self.root.glob("gate.state")), [])

    def test_invalid_repo_config_prevents_any_write(self):
        (self.repo / ".opencode").mkdir()
        (self.repo / ".opencode" / "opencode.json").write_text("{broken")
        out = self.run_gate()
        self.assertIn("repo .opencode config is not valid JSON", out)
        # The work layer must not have been touched (no partial activation).
        self.assertFalse((self.work / "opencode.json").exists())

    def test_write_phase_failure_restores_everything(self):
        # A read-only .git/info makes the last write (info/exclude) fail after
        # the config layers were written: all of them must be rolled back.
        self.make_git_repo()
        original = {"sentinel": "original"}
        (self.work / "opencode.json").write_text(json.dumps(original))
        info_dir = self.repo / ".git" / "info"
        self.assertTrue(info_dir.is_dir())  # git init ships info/exclude
        os.chmod(info_dir, 0o500)
        try:
            out = self.run_gate()
        finally:
            os.chmod(info_dir, 0o755)
        self.assertIn("injection aborted, state restored", out)
        self.assertEqual(json.loads((self.work / "opencode.json").read_text()), original)
        self.assertFalse((self.repo / ".opencode" / "opencode.json").exists())
        self.assertFalse((self.work / "opencode.json.memory-gate.tmp").exists())

    def test_non_git_repo_dir_still_injects_without_exclude(self):
        # Plain directories cannot produce a publish diff; injection works.
        self.run_gate()
        self.assertIn("gedaechtnis", self.configs()["work"]["mcp"]["servers"])
        self.assertIn("gedaechtnis", self.configs()["repo"]["mcp"]["servers"])


if __name__ == "__main__":
    unittest.main()
