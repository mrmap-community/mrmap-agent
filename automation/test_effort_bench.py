import ast
import contextlib
import io
import json
import unittest
from unittest.mock import patch

import effort_bench as b


def reply(name, **args):
    return "tool_calls", name, json.dumps(args), 5


def solve(case, messages):
    if len(messages) == 1:
        return reply("read", path=case.path)
    if case.name == "docs":
        return reply("execute", code="""return await tools.grounded_docs.find_version({
            library: 'react-admin', targetVersion: '5.15.8'})""")
    return reply("edit", path=case.path, oldString=case.bad, newString=case.good)


class Benchmark(unittest.TestCase):
    def test_reference(self):
        # Only the trusted reference is executed, never a candidate.
        ns = {}
        exec(b.CASES[0].reference, ns)
        nodes = {("b", 1): {"deps": [("a", 1)]}, ("a", 1): {"deps": []},
                 ("a", 2): {"deps": [("missing", 1)]}}
        self.assertEqual(ns["leaf_nodes"](nodes), [("a", 2), ("b", 1)])
        tree = ast.parse(b.CASES[1].reference)
        counts = tree.body[0].value.keywords
        self.assertEqual(len(counts), 3)
        for count in counts:
            self.assertTrue(any(k.arg == "distinct" and k.value.value is True
                                for k in count.value.keywords))

    def test_pairs_and_private_output(self):
        order = []

        def send(messages, effort):
            case = next(c for c in b.CASES if c.path in messages[0]["content"])
            if len(messages) == 1:
                order.append((case.name, effort))
            else:
                self.assertEqual(messages[-1]["content"], case.source)
            return solve(case, messages)

        log = io.StringIO()
        with patch.object(b, "request", send), contextlib.redirect_stdout(log):
            self.assertEqual(b.main(), 0)
        self.assertEqual(len(order), 16)
        for i in range(0, 8, 2):
            self.assertEqual(order[i:i+2], order[i+8:i+10][::-1])
        self.assertEqual(log.getvalue().count("8/8 passed"), 2)
        for case in b.CASES:
            self.assertNotIn(case.path, log.getvalue())

    def test_invalid_calls(self):
        c = b.CASES[0]
        for output, reason in [
            (reply("shell", command="ignored"), "selection"),
            (reply("write", content=c.reference), "rewrite"),
            (reply("edit", path=c.path, oldString="nodes", newString="x"), "match"),
            (reply("edit", path=c.path, oldString=c.source, newString=c.reference), "rewrite"),
            (reply("edit", path=c.path, oldString=c.bad, newString="wrong"), "patch"),
            (("tool_calls", "read", "{}", 1), "selection"),
            (("tool_calls", "edit", "{", 1), "arguments"),
            (("length", "", "", 1), "limit"),
        ]:
            def send(messages, effort):
                return solve(c, messages) if len(messages) == 1 else output
            self.assertEqual(b.trial(c, "low", send)[0], reason)
        self.assertEqual(b.grade(b.CASES[-1], "execute", {"code": "anything()"}), "code")

    def test_stream(self):
        def event(fn, finish=None):
            call = {"index": 0, "function": fn}
            choice = {"delta": {"tool_calls": [call]}, "finish_reason": finish}
            return b"data: " + json.dumps({"choices": [choice]}).encode()

        lines = [event({"name": "read", "arguments": "{"}),
                 event({"arguments": "}"}, "tool_calls"),
                 b'data: {"usage":{"completion_tokens_details":{"reasoning_tokens":17}}}',
                 b'data: [DONE]']
        self.assertEqual(b.parse(lines), ("tool_calls", "read", "{}", 17))
        with self.assertRaises(RuntimeError):
            b.parse(lines[:1])
