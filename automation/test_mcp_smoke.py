import json
import os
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

    @patch.object(smoke, "DELAYS", (0, 0))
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
                call = request(["read"] + TOOLS[:index * 2], bool(index))["tool_calls"][0]
                self.assertEqual(call["function"]["name"], "read")
                args = json.loads(call["function"]["arguments"])
                self.assertEqual(args["offset"], index + 1)
                with open(args["filePath"]) as fixture:
                    self.assertEqual(fixture.read(), "inventory\ninventory\n")
            self.assertEqual(request(["read"], False)["content"], "OK")
            self.assertEqual(request(TOOLS, True)["content"], "OK")
            return MagicMock(returncode=0)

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

    def test_json_evidence(self):
        self.assertEqual(smoke.evidence(self.events, PINS), 0)
        marker = json.dumps({"type": "text", "text": "MCP_ROLLOUT_OK"})
        self.assertEqual(smoke.evidence([marker], PINS), 34)
        self.assertEqual(smoke.evidence(self.events[:-1], PINS), 36)
        self.assertEqual(smoke.evidence(self.events[1:], PINS), 34)
        self.assertEqual(smoke.evidence(self.events + [call("bash")], PINS), 32)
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
