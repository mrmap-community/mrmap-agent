"""Pair low/medium on fixed MrMap regressions. All proposed operations stay in memory."""
import json
import os
import re
import statistics
import time
import urllib.request
from collections import Counter
from dataclasses import dataclass

# Reduced excerpts from mrmap-community/mrmap at c5aca88e3c16cf8694a4c27fe5f765cdf893c8d0.
# Each edit must restore the exact reference with one small, unique substitution.
@dataclass(frozen=True)
class Case:
    name: str
    path: str
    task: str
    reference: str
    good: str
    bad: str

    @property
    def source(self):
        return self.reference.replace(self.good, self.bad, 1)


CASES = (
    Case("migration", "scripts/migration_graph_smoke.py",
         "Return sorted leaves, including cross-app edges. Fix only the membership operator.",
         '''def leaf_nodes(nodes):
    depended_on = {dep for node in nodes.values()
                   for dep in node["deps"] if dep in nodes}
    return sorted(key for key in nodes if key not in depended_on)
''', "key not in depended_on", "key in depended_on"),
    Case("harvest", "backend/registry/querys/harvest_history.py",
         "Fix inflated service totals from joins. Change only the incorrect boolean.",
         """q = q.annotate(
    dataset_count=Count('harvested_metadata_relation__dataset_metadata_record', filter=present, distinct=True),
    service_count=Count('harvested_metadata_relation__service_metadata_record', filter=present, distinct=True),
    application_count=Count('harvested_metadata_relation__application_metadata_record', filter=present, distinct=True),
)
""", "service_metadata_record', filter=present, distinct=True",
         "service_metadata_record', filter=present, distinct=False"),
    Case("wms", "frontend/src/ows-lib/XMLParser/parseCapabilities.ts",
         "Restore west, south, east, north order in LatLonBoundingBox. Swap only the two wrong names.",
         """declare function toBounds(values: (string | null)[]): [number, number, number, number] | undefined
export const getLayerBoundsFromBbox = (
  bboxElement: Element | undefined
): [number, number, number, number] | undefined => {
  if (!bboxElement) return undefined
  if (bboxElement.localName === 'LatLonBoundingBox') {
    return toBounds(['minx', 'miny', 'maxx', 'maxy'].map(name => bboxElement.getAttribute(name)))
  }
}
""", "'maxx', 'maxy'", "'maxy', 'maxx'"),
    Case("docs", "frontend/package-lock.json",
         "Look up the exact installed react-admin version. Use execute with only the JS statement "
         "return await tools.grounded_docs.find_version({library: LIB, targetVersion: VERSION}) "
         "substituting string literals. Never fetch pages.",
         '{"packages":{"node_modules/react-admin":{"version":"5.15.8"}}}', "", ""),
)


def tool(name, description, *fields):
    schema = {"type": "object", "required": list(fields), "additionalProperties": False,
              "properties": {k: {"type": "string"} for k in fields}}
    return {"type": "function", "function": {
        "name": name, "description": description, "parameters": schema}}


TOOLS = [tool("read", "Read a project file", "path"),
         tool("edit", "Replace one unique substring verbatim", "path", "oldString", "newString"),
         tool("write", "Replace a whole file", "path", "content"),
         tool("shell", "Run a command", "command"),
         tool("execute", "Call documentation tools using JavaScript", "code")]


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def request(messages, effort, *, tools=TOOLS, metrics=None):
    body = dict(model=os.environ["LLM_MODEL_ID"], messages=messages, tools=tools,
                reasoning_effort=effort, temperature=0, max_completion_tokens=4096,
                stream=True, stream_options={"include_usage": True})
    url = os.environ["LLM_BASE_URL"].rstrip("/") + "/chat/completions"
    headers = {"Authorization": "Bearer " + os.environ["LLM_API_KEY"],
               "Content-Type": "application/json"}
    req = urllib.request.Request(url, json.dumps(body).encode(), headers)
    with urllib.request.build_opener(NoRedirect).open(req, timeout=300) as response:
        return parse(response, metrics)


def parse(lines, metrics=None):
    name = arguments = ""
    usage = {}
    finish = None
    for line in lines:
        if not line.startswith(b"data:"):
            continue
        data = line[5:].strip()
        if data == b"[DONE]":
            break
        chunk = json.loads(data)
        if chunk.get("error"):
            raise RuntimeError("stream")
        usage = chunk.get("usage") or usage
        for choice in chunk.get("choices") or []:
            finish = choice.get("finish_reason") or finish
            for call in choice["delta"].get("tool_calls") or []:
                if call.get("index") != 0:
                    name = "multiple"
                    continue
                fn = call.get("function") or {}
                name += fn.get("name") or ""
                arguments += fn.get("arguments") or ""
    if not finish:
        raise RuntimeError("incomplete")
    count = (usage.get("completion_tokens_details") or {}).get("reasoning_tokens")
    if metrics is not None:
        metrics.update(usage)
    return finish, name, arguments, count if type(count) is int and count >= 0 else None


def grade(case, name, args):
    if case.name == "docs":
        if name != "execute":
            return "selection"
        # Deliberately narrow grammar. No evaluator, files, shell or actual MCP call.
        version = json.loads(case.source)["packages"]["node_modules/react-admin"]["version"]
        pattern = (r"""return\s+await\s+tools\.grounded_docs\.find_version\s*\(\s*\{\s*"""
                   r"""(?:library|"library"|'library')\s*:\s*(['"])react-admin\1\s*,\s*"""
                   r"""(?:targetVersion|"targetVersion"|'targetVersion')\s*:\s*(['"])"""
                   + re.escape(version) + r"""\2\s*,?\s*\}\s*\)\s*;?""")
        if set(args) != {"code"} or not re.fullmatch(pattern, args["code"].strip()):
            return "code"
        return "pass"
    if name != "edit":
        return "rewrite" if name == "write" else "selection"
    if set(args) != {"path", "oldString", "newString"} or args["path"] != case.path:
        return "arguments"
    old = args["oldString"]
    if not old or case.source.count(old) != 1:
        return "match"
    if old.strip() == case.source.strip():
        return "rewrite"
    return "pass" if case.source.replace(old, args["newString"]) == case.reference else "patch"


def trial(case, effort, send=None):
    send = send or request
    prompt = (f"First read {case.path}, then solve with exactly one more tool call. "
              "Use one call per turn. Preserve all unrelated text and formatting. "
              "For changes use a minimal edit, never a full rewrite. " + case.task)
    messages = [{"role": "user", "content": prompt}]
    total = 0
    for turn in range(2):
        finish, name, raw, tokens = send(messages, effort)
        total = None if total is None or tokens is None else total + tokens
        if finish != "tool_calls":
            return ("limit" if finish == "length" else "selection"), total
        try:
            args = json.loads(raw)
        except (ValueError, RecursionError):
            return "arguments", total
        if not isinstance(args, dict) or not all(isinstance(v, str) for v in args.values()):
            return "arguments", total
        if turn:
            return grade(case, name, args), total
        if name != "read":
            return "selection", total
        if args != {"path": case.path}:
            return "arguments", total
        # Reconstruct a canonical first turn, excluding any free text or provider reasoning.
        call = {"id": "call_read", "type": "function", "function": {
            "name": "read", "arguments": json.dumps(args)}}
        messages.extend([{"role": "assistant", "content": None, "tool_calls": [call]},
                         {"role": "tool", "tool_call_id": "call_read", "content": case.source}])


def main():
    rows = []
    print("|Round|Task|Effort|Result|Seconds|Reasoning tokens|\n|---|---|---|---|---|---|")
    for run in range(2):
        for i, case in enumerate(CASES):
            order = ("low", "medium") if (run+i) % 2 == 0 else ("medium", "low")
            for effort in order:
                start = time.monotonic()
                result, tokens = trial(case, effort)
                elapsed = time.monotonic() - start
                rows.append((case.name, effort, result, elapsed))
                print(f"|{run+1}|{case.name}|{effort}|{result}|{elapsed:.2f}|"
                      f"{tokens if tokens is not None else '-'}|", flush=True)
    paired = [r for i in range(0, len(rows), 2)
              if all(x[2] == "pass" for x in rows[i:i+2]) for r in rows[i:i+2]]
    for effort in ("low", "medium"):
        scores = Counter(r[2] for r in rows if r[1] == effort)
        times = [r[3] for r in paired if r[1] == effort]
        avg = f"{statistics.mean(times):.2f}s" if times else "n/a"
        print(f"\n**{effort}** {scores['pass']}/8 passed. Mean across {len(times)} matched successes {avg}.")
    return int(any(r[2] != "pass" for r in rows))


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        status = getattr(exc, "code", None)
        print("\nBenchmark incomplete.", status if type(status) is int else "Check transport and stream.")
        raise SystemExit(2) from None
