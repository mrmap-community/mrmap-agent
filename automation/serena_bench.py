"""Paired KKS navigation benchmark. Replay only fixed public lookup results."""
import base64
import gzip
import json
import os
from pathlib import Path
import runpy
import time

shared = runpy.run_path(str(Path(__file__).with_name("effort_bench.py")))
tool = shared["tool"]
CASES = {
    "Python": ("leaf_nodes", "Which local variable stores the set of dependencies?",
               "depended_on", {"cyclic", "main"}),
    "TypeScript": ("getLayerBoundsFromBbox",
                   "Which XML child name comes first in the non-LatLonBoundingBox branch?",
                   "westBoundLongitude", {"resolveLayerSettings"}),
}
LOOKUPS = {
    "read": "Return the entire target file.",
    "grep": "Return numbered lines matching the target symbol.",
    "find_symbol": "Return the definition and body of the target symbol.",
    "find_referencing_symbols": "Return references to the target symbol with enclosing symbols.",
}


def fact_mismatch(value, expected, symbol):
    """Report only fixed labels. Diagnostic comparisons never affect scoring."""
    if not value.strip():
        return "empty"
    if value.strip() == symbol:
        return "lookup symbol"
    if value.strip() == expected:
        return "whitespace"
    if value.strip() in (f"'{expected}'", f'"{expected}"', f"`{expected}`"):
        return "quoted"
    if value.casefold() == expected.casefold():
        return "case"
    if expected in value:
        return "extra text"
    return "other"


def trial(lang, records, enabled, send=shared["request"]):
    symbol, question, fact, callers = CASES[lang]
    allowed = list(LOOKUPS)[:4 if enabled else 2]
    lookups = [tool(name, LOOKUPS[name], "symbol") for name in allowed]
    for lookup in lookups:
        lookup["function"]["parameters"]["properties"]["symbol"]["enum"] = [symbol]
    submit = tool("submit", "Submit fact and comma-separated direct caller names.", "fact", "callers")
    fields = submit["function"]["parameters"]["properties"]
    fields["fact"]["description"] = question + " Copy only the bare name, preserving case."
    fields["callers"]["description"] = "Comma-separated names of all direct callers in this file."
    messages = [dict(role="user", content=(
        f"Inspect the {lang} file for {symbol}. All tools are scoped to this file and symbol. "
        f'Pass exactly {{"symbol":"{symbol}"}} to every lookup. '
        f'For "fact", answer this question with one bare name from the function body: {question} '
        'For "callers", list every directly calling function in this file, separated by commas. '
        'Omit quotes, backticks, and explanations inside both values. '
        "Use at least one lookup, at most four, then submit exact identifiers only. "
        "Minimize context and calls. Issue one tool call per turn."))]
    totals = dict(prompt=0, completion=0, reasoning=0, calls=0, semantic=0)
    for turn in range(5):
        tools = lookups if not turn else [submit] if turn == 4 else lookups + [submit]
        metrics = {}
        finish, name, raw, reasoning = send(messages, "medium", tools=tools, metrics=metrics)
        for key, value in (("prompt", metrics.get("prompt_tokens")),
                           ("completion", metrics.get("completion_tokens")), ("reasoning", reasoning)):
            if totals[key] is not None:
                totals[key] = totals[key] + value if type(value) is int and value >= 0 else None
        if finish != "tool_calls" or name not in allowed + ["submit"]:
            return "selection", totals
        if name == "submit" and not turn:
            return "early-submit", totals
        if not raw.strip():
            return "empty-args", totals
        try:
            args = json.loads(raw)
        except (ValueError, RecursionError):
            return "invalid-json", totals
        if name == "submit":
            if (not isinstance(args, dict) or set(args) != {"fact", "callers"}
                    or not all(isinstance(v, str) for v in args.values())):
                return "submit-shape", totals
            names = sorted(s.strip() for s in args["callers"].split(","))
            fact_ok = args["fact"] == fact
            callers_ok = names == sorted(callers)
            if fact_ok and callers_ok:
                return "pass", totals
            reasons = []
            if not fact_ok:
                reasons.append("fact mismatch (" + fact_mismatch(args["fact"], fact, symbol) + ")")
            if not callers_ok:
                reasons.append("callers mismatch")
            totals["diagnosis"] = ", ".join(reasons)
            return "wrong", totals
        if not isinstance(args, dict) or set(args) != {"symbol"}:
            return "lookup-shape", totals
        if args["symbol"] != symbol:
            return "wrong-symbol", totals
        if turn == 4:
            return "limit", totals
        totals["calls"] += 1
        totals["semantic"] += int(name.startswith("find_"))
        call = dict(id=f"call_{turn}", type="function", function=dict(name=name, arguments=json.dumps({"symbol": symbol})))
        messages.extend([dict(role="assistant", content=None, tool_calls=[call]),
                         dict(role="tool", tool_call_id=call["id"], content=records[name])])


def main():
    data = json.loads(gzip.decompress(base64.b64decode(os.environ.pop("REPLAY"), validate=True)))
    print("|Round|Task|Serena|Result|Seconds|Prompt|Completion|Reasoning|Lookups|Semantic|Diagnosis|")
    print("|---|---|---|---|---|---|---|---|---|---|---|")
    pairs = []
    for run in range(2):
        for i, lang in enumerate(CASES):
            pair = {}
            for enabled in ([False, True] if (run+i) % 2 == 0 else [True, False]):
                start = time.monotonic()
                result, totals = trial(lang, data[lang], enabled)
                seconds = time.monotonic() - start
                pair[enabled] = (result, seconds)
                diagnosis = totals.pop("diagnosis", "-")
                values = "|".join(str(v) if v is not None else "-" for v in totals.values())
                print(f"|{run+1}|{lang}|{'on' if enabled else 'off'}|{result}|{seconds:.2f}|{values}|{diagnosis}|")
            pairs.append(pair)
    matched = [p for p in pairs if all(r == "pass" for r, _ in p.values())]
    for enabled in (False, True):
        passed = sum(p[enabled][0] == "pass" for p in pairs)
        avg = sum(p[enabled][1] for p in matched) / len(matched) if matched else None
        print(f"\nSerena {'on' if enabled else 'off'}: {passed}/4 passed. "
              f"Mean seconds across {len(matched)} matched pairs: {round(avg, 2) if matched else '-'}.")
    return int(len(matched) != len(pairs))


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception:
        print("\nBenchmark incomplete. Check fixture or inference transport.")
        raise SystemExit(2) from None
