import json
import os
import subprocess
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, MagicMock
import urllib.request

import yaml
import mcp_smoke as smoke


TOOLS = ["grounded_docs_find_version", "grounded_docs_search_docs",
         "orm-lens_models", "playwright_browser_snapshot", "skill"]
PINS = {"django": "5.2", "mui": "9", "react-admin": "5"}


def call(tool, **args):
    return json.dumps({"type": "tool_use", "part": {
        "tool": tool, "state": {"status": "completed", "input": args}}})


PATHS = ["tools.grounded_docs.find_version", "tools.grounded_docs.search_docs",
         'tools["orm-lens"].models', "tools.playwright.browser_snapshot", "tools.opencode.session.move"]


def execute(calls, output="", **extra):
    return json.dumps({"type": "tool_use", "part": {"tool": "execute", "state": {
        "status": "completed", "input": {"code": smoke.INVENTORY_JS}, "output": output,
        "metadata": {"metadata": {"toolCalls": calls, **extra}, "content": []}}}})


class Smoke(unittest.TestCase):
    def setUp(self):
        self.events = [call("skill", name="react-admin")]
        for lib, pin in PINS.items():
            self.events.extend([
                call(TOOLS[0], library=lib, targetVersion=pin),
                call(TOOLS[1], library=lib, version=pin, query="example")])

    def test_inventory(self):
        self.assertEqual(smoke.check_tools(TOOLS), 0)
        for extra in ("context7_query", "mui-mcp_docs", "unknown_tool",
                      "github_read", "grounded_docs.fetch_url"):
            self.assertEqual(smoke.check_tools(TOOLS + [extra]), 11)
        self.assertEqual(smoke.check_tools(TOOLS[1:]), 12)
        self.assertEqual(smoke.check_tools(TOOLS[:2]), 13)

    def test_inventory_outcomes(self):
        self.assertEqual(smoke.outcome([12, 13, 0], 0), 0)
        self.assertEqual(smoke.outcome([11, 0], 0), 11)
        self.assertEqual(smoke.outcome([0, 11], 1), 11)
        self.assertEqual(smoke.outcome([0, 13], 0), 13)
        self.assertEqual(smoke.outcome([0], 1), 16)
        self.assertEqual(smoke.outcome([], 0), 15)

    @patch.object(smoke.time, "sleep", lambda _: None)
    def test_loopback_provider(self):
        def probe(prompt, env):
            self.assertEqual(env["LLM_API_KEY"], "inventory")
            def request(names, stream):
                payload = {"tools": [{"function": {"name": n}} for n in names], "stream": stream}
                with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
                        env["LLM_BASE_URL"] + "/chat/completions", json.dumps(payload).encode(),
                        timeout=3) as response:
                    self.assertEqual(response.status, 200)
                    body = response.read()
                if stream:
                    lines = body.splitlines()
                    self.assertEqual(lines[-2], b"data: [DONE]")
                    return json.loads(lines[0][6:])["choices"][0]["delta"]
                return json.loads(body)["choices"][0]["message"]

            self.assertEqual(request([], False)["content"], "OK")
            for index in range(2):
                call = request(["read", "execute", "skill"], bool(index))["tool_calls"][0]
                self.assertEqual(call["function"]["name"], "execute")
                args = json.loads(call["function"]["arguments"])
                self.assertEqual(args, {"code": smoke.INVENTORY_JS})
            self.assertEqual(request(["execute"], False)["content"], "OK")
            snapshots = [execute([{"tool": "search", "status": "completed"}], json.dumps(paths))
                         for paths in ([], PATHS)]
            return MagicMock(returncode=0, stdout="\n".join(snapshots).encode())

        policy = [{"action": "mcp.use", "resource": name, "effect": "deny"}
                  for name in ("github", "postgres", "sonarqube", "context7", "mui-mcp")]
        files = [json.dumps({"mcp": {"servers": {"orm-lens": {}, "playwright": {}}}}),
                 json.dumps({"mcp": {"servers": {"grounded_docs": {}}}, "policies": policy}), "{}"]
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
                "AGENT_MODEL": "local/build", "OPENCODE_CONFIG": tmp + "/config.json"}), \
                patch.object(Path, "read_text", side_effect=files * 2), \
                patch.object(smoke, "run_model", side_effect=probe) as model:
            self.assertEqual(smoke.catalog(), 0)
            model.side_effect = None
            self.assertEqual(smoke.catalog(), 15)

    def test_runtime_search_pagination(self):
        # Exercise the actual fixed JS with OpenCode's paged search result shape.
        program = """
        const pages = JSON.parse(process.argv[1]);
        async function search({offset}) {
          const paths = pages[offset];
          const more = offset < pages.length - 1;
          return {items: paths.map(path => ({path})), remaining: more ? 1 : 0,
                  next: more ? {offset: offset + 1} : null};
        }
        (async () => {""" + smoke.INVENTORY_JS + """})().then(console.log);
        """
        out = subprocess.check_output(["node", "-e", program, json.dumps([PATHS[:2], PATHS[2:]])])
        self.assertEqual(json.loads(out), PATHS)

    def test_runtime_catalog(self):
        check = lambda paths: smoke.code_mode_tools(json.dumps(paths))
        self.assertEqual(check(PATHS), 0)
        self.assertEqual(check(PATHS[1:]), 12)
        self.assertEqual(check(PATHS[:2]), 13)
        for extra in ["tools.grounded_docs.fetch_url", "tools.context7.docs",
                      'tools["mui-mcp"].lookup', "tools.unknown.lookup", "tools.github.read"]:
            self.assertEqual(check(PATHS + [extra]), 11)
        bad = execute([], json.dumps(PATHS + ["tools.github.read"]))
        good = execute([], json.dumps(PATHS))
        self.assertEqual(smoke.snapshots([bad, good]), [11])
        self.assertEqual(smoke.snapshots([execute([], "not a catalog")]), [17])
        self.assertEqual(smoke.snapshots([execute([], json.dumps(PATHS), error=True)]), [17])

    def test_native_automation_inventory_is_not_invocation_permission(self):
        native = ["tools.automation." + name for name in
                  ("create", "delete", "list", "pause", "resume")]
        paths = native + PATHS
        self.assertEqual(smoke.code_mode_tools(json.dumps(paths)), 0)
        self.assertEqual(smoke.code_mode_tools(json.dumps(native)), 12)
        for extra in ("tools.automation.run", "tools.automation.list.extra",
                      "tools.grounded_docs.fetch_url", "tools.unknown.lookup"):
            self.assertEqual(smoke.code_mode_tools(json.dumps(paths + [extra])), 11)
        for path in native:
            event = execute([{"tool": path[6:], "status": "completed"}])
            self.assertEqual(smoke.evidence([event], PINS), 39)
            self.assertEqual(smoke.snapshots([event]), [11])

    def test_host_profile_denies_fetch_url(self):
        root = Path(__file__).resolve().parents[1]
        profile = json.loads((root / "docker/runner/profile/opencode-system.json.example").read_text())
        self.assertIn({"action": "grounded_docs_fetch_url", "resource": "*", "effect": "deny"},
                      profile["permissions"])
        self.assertIn({"action": "tool.use", "resource": "grounded_docs_fetch_url:*", "effect": "deny"},
                      profile["policies"])

    def test_initial_code_error_requires_full_recovery(self):
        skill = self.events[0]
        parts = [json.loads(line)["part"] for line in self.events[1:]]
        calls = [dict(p["state"], tool=p["tool"].replace("docs_", "docs.")) for p in parts]
        discovery = execute([{"tool": "search", "status": "completed"}])
        docs = [execute(calls[::2]), execute(calls[1::2])]
        for message, retry in [("Error: Unknown tool: docs", [discovery]),
                               ("SyntaxError: Unexpected token ')'", [])]:
            failure = execute([], message, error=True)
            prefix = [skill, failure] + retry
            self.assertEqual(smoke.evidence(prefix + docs, PINS), 0)
            self.assertEqual(smoke.evidence(prefix + docs[:1], PINS), 36)
            self.assertEqual(smoke.evidence(prefix + [failure] + docs, PINS), 33)
            self.assertEqual(smoke.evidence([skill, discovery, failure] + docs, PINS), 33)
            self.assertEqual(smoke.evidence(prefix + docs + [call("shell")], PINS), 38)
            self.assertEqual(smoke.evidence(prefix + docs, dict(PINS, mui="8")), 35)

    def test_other_failures_remain_fatal(self):
        message = "Unknown tool: docs"
        for failure in [execute([], text, error=True) for text in
                        ("", "Timeout", "Permission denied", "Unknown tool: blocked",
                         "TypeError", "SyntaxError: other", "example Unknown tool")] + [
                execute(None, message, error=True), execute([], message),
                execute([{"tool": "shell", "status": "error"}], message, error=True)]:
            self.assertEqual(smoke.evidence(self.events[:1] + [failure] + self.events[1:], PINS), 33)
        failure = execute([], message, error=True)
        self.assertEqual(smoke.evidence([failure] + self.events, PINS), 33)
        self.assertEqual(smoke.evidence(self.events + [failure], PINS), 33)

    def test_nested_evidence(self):
        skill = call("skill", id="react-admin")
        calls = [{"tool": "search", "status": "completed"}]
        for line in self.events[1:]:
            part = json.loads(line)["part"]
            calls.append(dict(part["state"], tool=part["tool"].replace("docs_", "docs.")))
        self.assertEqual(smoke.evidence([skill, execute(calls)], PINS), 0)
        self.assertEqual(smoke.evidence([skill, execute(calls, error=True)], PINS), 33)
        self.assertEqual(smoke.evidence([skill, execute([], json.dumps(calls))], PINS), 33)
        self.assertEqual(smoke.evidence([skill, execute(calls[:1])], PINS), 36)
        for name in ("fetch", "grounded_docs.fetch_url", "github.read", "shell"):
            bad = {"tool": name, "status": "completed"}
            self.assertEqual(smoke.evidence([skill, execute(calls + [bad])], PINS),
                             38 if name == "shell" else 39)
        calls[1]["input"]["targetVersion"] = "wrong"
        self.assertEqual(smoke.evidence([skill, execute(calls)], PINS), 35)
        calls[1]["status"] = "error"
        self.assertEqual(smoke.evidence([skill, execute(calls)], PINS), 33)

    def test_local_reads_are_optional_and_never_supply_evidence(self):
        for name in ("read", "grep", "glob"):
            nested = execute([{"tool": name, "status": "completed"}])
            for event in (call(name), nested):
                with self.subTest(name=name, event=event):
                    self.assertEqual(smoke.evidence(self.events[:2] + [event] + self.events[2:], PINS), 0)
                    self.assertEqual(smoke.evidence(self.events[:-1] + [event], PINS), 36)
                    self.assertEqual(smoke.evidence([event] + self.events[1:], PINS), 34)
                    self.assertEqual(smoke.evidence(self.events + [event.replace("completed", "error")], PINS), 33)
        self.assertEqual(smoke.evidence(self.events + [execute([{"tool": "grep", "status": "error"}])], PINS), 33)

    def test_grep_between_batches_does_not_hide_late_errors(self):
        docs = [json.loads(line)["part"] for line in self.events[1:]]
        calls = [dict(part["state"], tool=part["tool"].replace("docs_", "docs.")) for part in docs]
        # Observed sequence in run 49813056012, using synthetic version pins.
        events = [call("skill", id="react-admin"), execute(calls[::2]), execute(calls),
                  call("grep"), execute(calls[:4])]
        self.assertEqual(smoke.evidence(events, PINS), 0)
        calls[0]["input"]["targetVersion"] = "wrong"
        self.assertEqual(smoke.evidence(events + [execute(calls)], PINS), 35)

    def test_unexpected_tools_after_complete_coverage(self):
        for name, code in (("edit", 37), ("write", 37), ("apply_patch", 37), ("shell", 38),
                           ("bash", 38), ("webfetch", 32), ("mcp.grep", 32), ("read_file", 32)):
            with self.subTest(name=name):
                self.assertEqual(smoke.evidence(self.events + [call(name)], PINS), code)
                nested = execute([{"tool": name, "status": "completed"}])
                self.assertEqual(smoke.evidence(self.events + [nested], PINS), 39 if code == 32 else code)

    def test_json_evidence(self):
        self.assertEqual(smoke.evidence(self.events, PINS), 0)
        marker = json.dumps({"type": "text", "text": "MCP_ROLLOUT_OK"})
        self.assertEqual(smoke.evidence([marker], PINS), 34)
        self.assertEqual(smoke.evidence(self.events[:-1], PINS), 36)
        self.assertEqual(smoke.evidence(self.events[1:], PINS), 34)
        self.assertEqual(smoke.evidence(self.events + [call("bash")], PINS), 38)
        self.assertEqual(smoke.evidence([self.events[2]], PINS), 35)
        self.assertEqual(smoke.evidence(self.events, dict(PINS, mui="8")), 35)
        self.assertEqual(smoke.evidence([self.events[0].replace("completed", "error")], PINS), 33)
        self.assertEqual(smoke.evidence(self.events + ['{"type":"error"}'], PINS), 31)

    @patch.object(smoke, "versions", return_value=PINS)
    def test_docs(self, versions):
        def response(text):
            value = MagicMock()
            value.__enter__.return_value.headers = {}
            value.__enter__.return_value.read.return_value = json.dumps({
                "result": {"content": [{"text": text}]}}).encode()
            return value
        replies = [response("init"), response("ack")]
        for pin, term in zip(PINS.values(), ["on_commit", "styleOverrides", "canAccess"]):
            replies.extend([response(f"Best match: {pin}."), response(term)])
        for expected, sequence in [(0, replies), (21, replies[:2] + [response("fallback")]),
                                   (22, replies[:3] + [response("wrong")])]:
            with patch.object(urllib.request, "urlopen", side_effect=sequence):
                self.assertEqual(smoke.docs(), expected)

    def test_workflow(self):
        workflow = Path(__file__).resolve().parents[1] / ".github/workflows/smoke.yml"
        steps = yaml.safe_load(workflow.read_text())["jobs"]["runner"]["steps"]
        stages = {s["id"]: s for s in steps if "id" in s}
        for name in ("catalog", "docs", "integration"):
            step = stages[name]
            self.assertIn("inputs.mcp_rollout", step["if"])
            self.assertNotIn("tool_diagnostics", step["if"])
            self.assertIn(f'check.py" {name} >/dev/null 2>&1', step["run"])
            self.assertIn('exit "$status"', step["run"])
        self.assertIn("!cancelled()", stages["docs"]["if"])
        self.assertIn("steps.catalog.outcome", stages["integration"]["if"])
        self.assertIn("steps.docs.outcome", stages["integration"]["if"])
