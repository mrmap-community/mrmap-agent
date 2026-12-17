import json
import unittest

import serena_bench as bench


class Navigation(unittest.TestCase):
    def simulate(self, enabled, names, callers="main, cyclic"):
        actions = iter(names)
        def send(messages, effort, tools, metrics):
            self.assertEqual(effort, "medium")
            self.assertEqual("find_symbol" in [t["function"]["name"] for t in tools], enabled)
            metrics.update(prompt_tokens=20, completion_tokens=5)
            name = next(actions)
            args = {"fact": "depended_on", "callers": callers} if name == "submit" else {}
            return "tool_calls", name, json.dumps(args), 3
        return bench.trial("Python", dict.fromkeys(bench.LOOKUPS, "fixture"), enabled, send)

    def test_paired(self):
        for enabled, lookup in ((True, "find_symbol"), (False, "read")):
            result, totals = self.simulate(enabled, [lookup, "submit"])
            self.assertEqual(result, "pass")
            self.assertEqual(totals, dict(prompt=40, completion=10, reasoning=6,
                                          calls=1, semantic=int(enabled)))

    def test_fail_closed(self):
        self.assertEqual(self.simulate(False, ["find_symbol"])[0], "selection")
        self.assertEqual(self.simulate(True, ["shell"])[0], "selection")
        self.assertEqual(self.simulate(True, ["submit"])[0], "arguments")
        self.assertEqual(self.simulate(True, ["read"] * 5)[0], "limit")
        self.assertEqual(self.simulate(True, ["grep", "submit"], "main")[0], "wrong")
