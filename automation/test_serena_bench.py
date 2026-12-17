import json
import unittest

import serena_bench as bench


class Navigation(unittest.TestCase):
    def simulate(self, enabled, names, callers="main, cyclic", lookup_args=None, lang="Python",
                 submitted_fact=None):
        actions = iter(names)
        symbol, _, fact, _ = bench.CASES[lang]

        def send(messages, effort, tools, metrics):
            self.assertEqual(effort, "medium")
            functions = {t["function"]["name"]: t["function"]["parameters"] for t in tools}
            self.assertEqual("submit" in functions, len(messages) > 1)
            if len(messages) == 9:
                self.assertEqual(set(functions), {"submit"})
            else:
                self.assertEqual("find_symbol" in functions, enabled)
            for key, schema in functions.items():
                if key != "submit":
                    self.assertEqual(schema["required"], ["symbol"])
                    self.assertEqual(schema["properties"]["symbol"]["enum"], [symbol])
                    self.assertFalse(schema["additionalProperties"])
            if len(messages) > 1:
                previous = messages[-2]["tool_calls"][0]["function"]
                self.assertEqual(json.loads(previous["arguments"]), {"symbol": symbol})
            if "submit" in functions:
                fields = functions["submit"]["properties"]
                self.assertIn(bench.CASES[lang][1], fields["fact"]["description"])
                self.assertNotIn(fact, json.dumps([messages[0], tools]))
            name = next(actions)
            raw = json.dumps({"symbol": symbol}) if lookup_args is None else lookup_args
            if name == "submit":
                raw = json.dumps({"fact": fact if submitted_fact is None else submitted_fact, "callers": callers})
            # Exercise the actual streaming parser, including fragmented arguments.
            chunks = []
            for part in (raw[:5], raw[5:]):
                fn = {"arguments": part}
                if not chunks:
                    fn["name"] = name
                chunks.append({"choices": [{"delta": {"tool_calls": [{"index": 0, "function": fn}]}}]})
            chunks.append({"choices": [{"delta": {}, "finish_reason": "tool_calls"}],
                           "usage": {"prompt_tokens": 20, "completion_tokens": 5,
                                     "completion_tokens_details": {"reasoning_tokens": 3}}})
            return bench.shared["parse"]([b"data: " + json.dumps(c).encode() for c in chunks], metrics)

        return bench.trial(lang, dict.fromkeys(bench.LOOKUPS, "fixture"), enabled, send)

    def test_paired(self):
        for lang, callers in (("Python", "main, cyclic"), ("TypeScript", "resolveLayerSettings")):
            for lookup in bench.LOOKUPS:
                enabled = lookup.startswith("find_")
                result, totals = self.simulate(enabled, [lookup, "submit"], callers, lang=lang)
                self.assertEqual(result, "pass")
                self.assertEqual(totals, dict(prompt=40, completion=10, reasoning=6,
                                              calls=1, semantic=int(enabled)))

    def test_fact_diagnostics_preserve_exact_scoring(self):
        for value, label in [
            ("", "empty"), ("leaf_nodes", "lookup symbol"), (" depended_on", "whitespace"),
            ("`depended_on`", "quoted"), ("DEPENDED_ON", "case"),
            ("answer: depended_on", "extra text"), ("private|data\\n", "other"),
        ]:
            with self.subTest(value=value):
                result, totals = self.simulate(False, ["read", "submit"], submitted_fact=value)
                self.assertEqual(result, "wrong")
                self.assertEqual(totals["diagnosis"], f"fact mismatch ({label})")
        result, totals = self.simulate(True, ["find_symbol", "submit"], "main", submitted_fact="x")
        self.assertEqual(result, "wrong")
        self.assertEqual(totals["diagnosis"], "fact mismatch (other), callers mismatch")

    def test_fail_closed(self):
        self.assertEqual(self.simulate(False, ["find_symbol"])[0], "selection")
        self.assertEqual(self.simulate(True, ["shell"])[0], "selection")
        self.assertEqual(self.simulate(True, ["submit"])[0], "early-submit")
        self.assertEqual(self.simulate(True, ["read"] * 5)[0], "limit")
        self.assertEqual(self.simulate(True, ["grep", "submit"], "main")[0], "wrong")
        for raw, reason in [("", "empty-args"), ("{", "invalid-json"), ("{}", "lookup-shape"),
                            ('{"symbol":"other"}', "wrong-symbol"),
                            ('{"symbol":"leaf_nodes","extra":"data"}', "lookup-shape")]:
            result, totals = self.simulate(True, ["read"], lookup_args=raw)
            self.assertEqual((result, totals["calls"]), (reason, 0))
