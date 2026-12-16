"""Private smoke probes. Only fixed exit codes cross the workflow boundary."""
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tempfile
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
            reader = next((name for name in names if name.lower() == "read"), None)
            # A request already in flight cannot acquire new tools by waiting.
            # Trigger a fresh turn in this same session, using only our fixture.
            if status in (12, 13) and reader and self.server.pending < len(DELAYS) and 11 not in self.server.results:
                turn = self.server.pending
                self.server.pending += 1
                time.sleep(DELAYS[turn])
                args = {"filePath": self.server.fixture, "offset": turn + 1, "limit": 1}
                message = {"role": "assistant", "tool_calls": [{
                    "id": f"call_inventory_{turn}", "type": "function",
                    "function": {"name": reader, "arguments": json.dumps(args)},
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


DELAYS = (2, 4, 8, 16)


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
            with tempfile.NamedTemporaryFile(dir=Path.cwd(), prefix="inventory-", suffix=".txt") as fixture:
                fixture.write(b"inventory\n" * len(DELAYS))
                fixture.flush()
                server.fixture = fixture.name
                result = run_model("Read only the inventory fixture if needed, then reply OK.", dict(
                    os.environ, OPENCODE_CONFIG=str(probe), LLM_BASE_URL=url,
                    LLM_API_KEY="inventory", NO_PROXY="127.0.0.1", no_proxy="127.0.0.1"))
        finally:
            server.shutdown()
            thread.join()
        return outcome(server.results, result.returncode)


def evidence(lines, pins):
    found = set()
    searched = set()
    skill = False
    for line in lines:
        if not line.strip():
            continue
        event = json.loads(line)
        if event["type"] == "error":
            return 31
        if event["type"] != "tool_use":
            continue
        part = event["part"]
        tool = normalize(part["tool"])
        state = part["state"]
        if tool not in ("grounded_docs_find_version", "grounded_docs_search_docs", "skill"):
            return 32
        if state["status"] != "completed":
            return 33
        args = state["input"]
        if tool == "skill":
            if args.get("name") != "react-admin":
                return 34
            skill = True
            continue
        lib = args.get("library")
        if lib not in pins:
            return 35
        if tool == "grounded_docs_find_version":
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
        "Load the react-admin skill using skill. For EACH library in " + json.dumps(pins)
        + " call grounded_docs.find_version with library and targetVersion exactly as supplied, "
        "then grounded_docs.search_docs with that same library and version and a relevant query. "
        "Use only these tools. Do not edit files. Finish after these calls."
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
