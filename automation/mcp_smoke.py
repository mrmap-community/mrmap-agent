"""Private smoke probes. Only fixed exit codes cross the workflow boundary."""
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer


def versions():
    lock = json.loads(Path("frontend/package-lock.json").read_text())["packages"]
    requirements = Path("backend/.requirements/base.txt").read_text()
    return {
        "django": re.search(r"^Django==(\S+)$", requirements, re.M)[1],
        "mui": lock["node_modules/@mui/material"]["version"],
        "react-admin": lock["node_modules/react-admin"]["version"],
    }


def docs():
    url = "http://grounded-docs:6280/mcp"
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}

    def rpc(method, params, id=1):
        body = {"jsonrpc": "2.0", "method": method, "params": params}
        if id is not None:
            body["id"] = id
        with urllib.request.urlopen(urllib.request.Request(url, json.dumps(body).encode(), headers), timeout=30) as response:
            if response.headers.get("Mcp-Session-Id"):
                headers["Mcp-Session-Id"] = response.headers["Mcp-Session-Id"]
            raw = response.read().decode()
        if not raw:
            return {}
        return json.loads(raw if raw.lstrip().startswith("{") else next(x[6:] for x in raw.splitlines() if x.startswith("data: ")))

    if "result" not in rpc("initialize", {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "runner-smoke", "version": "1"}}):
        return 20
    rpc("notifications/initialized", {}, None)
    pins = versions()
    for library, query, expected in (
        ("django", "transaction commit callback", "on_commit"),
        ("mui", "customize component theme style overrides", "styleOverrides"),
        ("react-admin", "authorization resource action", "canAccess"),
    ):
        version = pins[library]
        result = rpc("tools/call", {"name": "find_version", "arguments": {
            "library": library, "targetVersion": version}})["result"]
        if result.get("isError") or result["content"][0]["text"] != f"Best match: {version}.":
            return 21
        result = rpc("tools/call", {"name": "search_docs", "arguments": {
            "library": library, "version": version, "query": query, "limit": 5}})["result"]
        if result.get("isError") or expected.lower() not in json.dumps(result["content"]).lower():
            return 22
    return 0


def normalize(name):
    return re.sub(r"[.-]", "_", name.lower())


def check_tools(names):
    names = {normalize(name) for name in names}
    # Namespaced tools outside the delegated set must never reach inference.
    builtins = {"apply_patch", "batch", "code_search", "web_search", "list_files",
                "plan_enter", "plan_exit", "todo_read", "todo_write", "multi_edit"}
    if "grounded_docs_fetch_url" in names or any(
        "_" in name and name not in builtins
        and not name.startswith(("grounded_docs_", "orm_lens_", "playwright_"))
        for name in names
    ):
        return 11
    if not {"grounded_docs_find_version", "grounded_docs_search_docs"} <= names:
        return 12
    if not all(any(name.startswith(prefix) for name in names)
               for prefix in ("orm_lens_", "playwright_")):
        return 13
    return 0


def run_model(prompt, env):
    return subprocess.run(
        ["opencode", "run", "--standalone", "--auto", "--format", "json",
         "--model", env["AGENT_MODEL"], prompt],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=600,
    )


# OpenCode 2.5.1 packages/codemode/src/codemode/tool-runtime.ts:
# search({}) enumerates the runtime inventory, even when instructions are partial.
# Only this constant program is sent to execute. No call to a discovered tool.
INVENTORY_JS = """
const paths = [];
for (let offset = 0; offset < 2048;) {
  const page = await search({offset, limit: 128});
  paths.push(...page.items.map(item => item.path));
  if (page.remaining === 0 && page.next === null) return JSON.stringify(paths);
  if (!page.next || page.next.offset <= offset) break;
  offset = page.next.offset;
}
throw new Error("Incomplete inventory");
""".strip()


# OpenCode 2.5.1 registers these itself (core/src/tool/plugin/automation.ts).
# Recognition in search results never authorizes invocation in either probe.
AUTOMATION_BUILTINS = frozenset({
    "tools.automation.create", "tools.automation.delete", "tools.automation.list",
    "tools.automation.pause", "tools.automation.resume",
})


def code_mode_tools(output):
    paths = json.loads(output)
    if not isinstance(paths, list):
        raise ValueError("Invalid catalog")
    names = []
    for path in paths:
        # The runtime uses bracket notation for hyphenated identifiers.
        path = re.sub(r'\["([A-Za-z0-9_-]+)"\]', r'.\1', path)
        if not re.fullmatch(r'tools(?:\.[A-Za-z0-9_-]+)+', path):
            raise ValueError("Invalid tool path")
        parts = path.split(".")[1:]
        if len(parts) == 1 or parts[0] == "opencode" or path in AUTOMATION_BUILTINS:
            # Built-in session utilities, not delegated MCP servers.
            continue
        if len(parts) != 2 or parts[0] not in {"grounded_docs", "orm-lens", "orm_lens", "playwright"}:
            return 11
        names.append(".".join(parts))
    return check_tools(names)


def nested_metadata(state):
    # CLI noninteractive.ts wraps event.data.metadata with provider details.
    meta = state.get("metadata") or {}
    return meta.get("metadata", meta) or {}


def snapshots(lines):
    results = []
    for line in lines:
        if not line.strip():
            continue
        event = json.loads(line)
        if event["type"] == "error":
            return [16]
        if event["type"] != "tool_use":
            continue
        part = event["part"]
        state = part["state"]
        if part["tool"] != "execute" or state["status"] != "completed":
            return [17]
        meta = nested_metadata(state)
        if meta.get("error") or state["input"].get("code") != INVENTORY_JS:
            return [17]
        if any(c["tool"] != "search" or c["status"] != "completed"
               for c in meta.get("toolCalls", [])):
            return [11]
        try:
            status = code_mode_tools(state["output"])
        except (KeyError, TypeError, ValueError):
            return [17]
        if status == 11:
            return [11]
        results.append(status)
    return results


class Inventory(BaseHTTPRequestHandler):
    """Inspect only function names at the local provider boundary. Never relay requests."""
    def log_message(self, *args):
        pass

    def do_POST(self):
        self.connection.settimeout(10)
        size = int(self.headers.get("Content-Length", "0"))
        if self.path != self.server.route or not 0 < size <= 16 * 1024 * 1024:
            self.send_error(400)
            return
        request = json.loads(self.rfile.read(size))
        names = [tool["function"]["name"] for tool in request.get("tools") or []]
        message = {"role": "assistant", "content": "OK"}
        if names:
            status = check_tools(names)
            self.server.results.append(status)
            if "execute" in names and 11 not in self.server.results and self.server.pending < 2:
                # The first turn can predate asynchronous MCP registration.
                # A second snapshot observes later arrivals in the same session.
                if self.server.pending == 0:
                    time.sleep(3)
                self.server.pending += 1
                message = {"role": "assistant", "tool_calls": [{
                    "id": f"call_inventory_{self.server.pending}", "type": "function",
                    "function": {"name": "execute", "arguments": json.dumps({"code": INVENTORY_JS})},
                }]}
        self.reply(message, request.get("stream", False))

    def reply(self, message, stream):
        finish = "tool_calls" if "tool_calls" in message else "stop"
        meta = {"id": "chatcmpl-" + secrets.token_hex(8), "created": int(time.time()),
                "model": "inventory", "object": "chat.completion.chunk" if stream else "chat.completion"}

        def encode(choice):
            return json.dumps({**meta, "choices": [{"index": 0, **choice}]}).encode()

        if stream:
            if "tool_calls" in message:
                message["tool_calls"][0]["index"] = 0
            body = (b"data: " + encode({"delta": message, "finish_reason": None})
                    + b"\n\ndata: " + encode({"delta": {}, "finish_reason": finish})
                    + b"\n\ndata: [DONE]\n\n")
        else:
            body = encode({"message": message, "finish_reason": finish})
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream" if stream else "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def outcome(results, returncode):
    if 11 in results:
        return 11
    if not results:
        return 15
    if returncode:
        return 16
    return results[-1]


def catalog():
    config = json.loads(Path(os.environ["OPENCODE_CONFIG"]).read_text())
    system = json.loads(Path("/etc/opencode/opencode.json").read_text())
    user = json.loads((Path.home() / ".config/opencode/opencode.json").read_text())
    if (set(config["mcp"]["servers"]) != {"orm-lens", "playwright"}
            or set(system["mcp"]["servers"]) != {"grounded_docs"}
            or user.get("mcp", {}).get("servers")):
        return 14
    denied = {rule["resource"] for rule in system["policies"]
              if rule["action"] == "mcp.use" and rule["effect"] == "deny"}
    if not {"github", "postgres", "sonarqube", "context7", "mui-mcp"} <= denied:
        return 14
    provider, model = os.environ["AGENT_MODEL"].split("/", 1)
    if provider != "local" or not model:
        return 15
    with HTTPServer(("127.0.0.1", 0), Inventory) as server:
        route = "/" + secrets.token_hex(24)
        server.route = route + "/chat/completions"
        server.results = []
        server.pending = 0
        url = f"http://127.0.0.1:{server.server_port}{route}"
        settings = config.setdefault("providers", {}).setdefault(provider, {}).setdefault("settings", {})
        settings.update(baseURL=url, apiKey="inventory")
        probe = Path(os.environ["OPENCODE_CONFIG"]).with_name("inventory.json")
        probe.write_text(json.dumps(config))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            result = run_model("Inspect only the available tool catalog.", dict(
                os.environ, OPENCODE_CONFIG=str(probe), LLM_BASE_URL=url,
                LLM_API_KEY="inventory", NO_PROXY="127.0.0.1", no_proxy="127.0.0.1"))
        finally:
            server.shutdown()
            thread.join()
        if 11 in server.results or not server.pending:
            return outcome(server.results, result.returncode)
        statuses = snapshots(result.stdout.splitlines())
        if 11 in statuses:
            return 11
        if result.returncode:
            return 16
        if len(statuses) != 2 or server.pending != 2:
            return 17
        return statuses[-1]


def initial_code_error(state):
    """Recognize only pre-call diagnostics. Never count output as docs evidence."""
    output = state.get("output")
    if not isinstance(output, str):
        return False
    if re.search(r"denied|forbidden|permission|timeout|timed out|cancelled|blocked", output, re.I):
        return False
    return bool(re.match(
        r"^\s*(?:Error:\s*)?(?:Unknown tool\b|SyntaxError:\s*Unexpected token\b)",
        output, re.I))


def evidence(lines, pins):
    found = set()
    searched = set()
    skill = False
    first_execute = True
    for line in lines:
        if not line.strip():
            continue
        event = json.loads(line)
        if event["type"] == "error":
            return 31
        if event["type"] != "tool_use":
            continue
        part = event["part"]
        state = part["state"]
        if state["status"] != "completed":
            return 33
        if part["tool"] == "skill":
            args = state["input"]
            if args.get("id", args.get("name")) != "react-admin":
                return 34
            skill = True
            continue
        if part["tool"] == "execute":
            meta = nested_metadata(state)
            calls = meta.get("toolCalls")
            initial = first_execute
            first_execute = False
            if (initial and skill and not found and meta.get("error") is True
                    and calls == [] and initial_code_error(state)):
                continue
            if meta.get("error") or not isinstance(calls, list) or not calls:
                return 33
        else:
            calls = [dict(state, tool=part["tool"])]
        for call in calls:
            if call.get("status") != "completed":
                return 33
            name = call["tool"]
            # Optional local reads never satisfy any skill or documentation check.
            if name in ("read", "grep", "glob"):
                continue
            if name == "search" and part["tool"] == "execute":
                continue
            if name not in ("grounded_docs.find_version", "grounded_docs.search_docs",
                            "grounded_docs_find_version", "grounded_docs_search_docs"):
                if name in ("write", "edit", "apply_patch", "multi_edit"):
                    return 37
                if name in ("shell", "bash"):
                    return 38
                return 39 if part["tool"] == "execute" else 32
            args = call.get("input") or {}
            lib = args.get("library")
            if lib not in pins:
                return 35
            if name.endswith("find_version"):
                if args.get("targetVersion") != pins[lib]:
                    return 35
                found.add(lib)
            elif lib in found and args.get("version") == pins[lib] and args.get("query", "").strip():
                searched.add(lib)
            else:
                return 35
    if not skill:
        return 34
    return 0 if searched == set(pins) else 36


def integration():
    pins = versions()
    prompt = (
        'Call skill directly with {"id":"react-admin"}. Then use execute (Code Mode). '
        "For EACH library in " + json.dumps(pins)
        + " await tools.grounded_docs.find_version({library, targetVersion}) with the supplied pin, "
        "then await tools.grounded_docs.search_docs({library, version, query}) with the same pin "
        "and a relevant query. If necessary use search({namespace: 'grounded_docs'}) for discovery. "
        "Optional local checks may use read, grep or glob in the checkout. "
        "Use no other tools. Do not edit files. Finish once all three searches succeed."
    )
    result = run_model(prompt, os.environ)
    if result.returncode:
        return 31
    return evidence(result.stdout.splitlines(), pins)


if __name__ == "__main__":
    try:
        sys.exit({"catalog": catalog, "docs": docs, "integration": integration}[sys.argv[1]]())
    except subprocess.TimeoutExpired:
        sys.exit(40)
    except Exception:
        sys.exit(41)
