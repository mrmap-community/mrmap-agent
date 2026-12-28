"""Offline, deterministic MCP probe. No model, source execution or external services."""
import json
import base64
import gzip
import os
import re
import runpy
import threading
from http.server import HTTPServer
import shutil
import signal
import subprocess
import time
from pathlib import Path

CASES = (
    ("Python", "scripts/migration_graph_smoke.py", "leaf_nodes", "depended_on", ("cyclic", "main")),
    ("TypeScript", "frontend/src/ows-lib/XMLParser/parseCapabilities.ts",
     "getLayerBoundsFromBbox", "westBoundLongitude", ("resolveLayerSettings",)),
)
TOOLS = {"find_symbol", "find_referencing_symbols", "get_symbols_overview",
         "find_implementations", "find_declaration"}
# Mirrors the pilot's canary gates so the image smoke checks every tool set.
if os.environ.get("SERENA_EXTRA_TOOLS") == "1":
    TOOLS |= {"search_for_pattern", "get_diagnostics_for_file"}
if (os.environ.get("SERENA_CHECKOUT") == "1" and os.environ.get("SERENA_EDIT_TOOLS") == "1"):
    TOOLS |= {"replace_symbol_body", "insert_before_symbol", "insert_after_symbol"}


def prepare(root):
    root.mkdir()
    for _, path, *_ in CASES:
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(Path("/fixture") / path, root / path)
        (root / path).chmod(0o444)
    (root / "tsconfig.json").write_text('{"include":["frontend/**/*.ts"]}')
    config = Path.home() / ".serena"
    config.mkdir(exist_ok=True)
    (config / "serena_config.yml").write_text(f"""
language_backend: LSP
projects: []
fixed_tools: {json.dumps(sorted(TOOLS))}
agent_interface: tools
web_dashboard: false
gui_log_window: false
ls_specific_settings:
  python:
    ls_path: /usr/local/bin/pyright-langserver
""")
    (root / ".serena").mkdir()
    (root / ".serena/project.yml").write_text(f"""
project_name: mrmap_probe
language_servers: [python, typescript]
read_only: true
fixed_tools: {json.dumps(sorted(TOOLS))}
""")
    subprocess.run(["git", "init", "-q", str(root)], check=True)


class Client:
    def __init__(self, process):
        self.p = process
        self.sequence = 0

    def send(self, **fields):
        self.p.stdin.write(json.dumps(dict(jsonrpc="2.0", **fields)) + "\n")
        self.p.stdin.flush()

    def request(self, method, **params):
        self.sequence += 1
        self.send(id=self.sequence, method=method, params=params)
        signal.alarm(90)
        try:
            for line in self.p.stdout:
                msg = json.loads(line)
                if "method" in msg:
                    if "id" in msg:
                        self.send(id=msg["id"], error={"code": -32601, "message": "Unsupported"})
                    continue
                if msg.get("id") != self.sequence or "result" not in msg:
                    raise RuntimeError("RPC rejected")
                return msg["result"]
            raise RuntimeError("Server exited")
        finally:
            signal.alarm(0)

    def call(self, name, **args):
        if name not in TOOLS:
            raise ValueError("Unexpected tool")
        result = self.request("tools/call", name=name, arguments=args)
        if result.get("isError"):
            raise RuntimeError("Tool error")
        return "\n".join(part["text"] for part in result["content"] if part["type"] == "text")


RECORDS = {}
def compare(client, root, case, run):
    lang, path, symbol, marker, callers = case
    begin = time.monotonic()
    hits = subprocess.check_output(["grep", "-nwF", symbol, path], cwd=root)
    source = (root / path).read_bytes()
    plain = time.monotonic() - begin
    begin = time.monotonic()
    body = client.call("find_symbol", name_path_pattern=symbol, relative_path=path, include_body=True)
    refs = client.call("find_referencing_symbols", name_path=symbol, relative_path=path)
    elapsed = time.monotonic() - begin
    if run == 1:
        RECORDS[lang] = dict(read=source.decode(), grep=hits.decode(), find_symbol=body,
                             find_referencing_symbols=refs)
    found = sum(bool(re.search(r"\b" + name + r"\b", refs)) for name in callers)
    valid = symbol in body and marker in body and found == len(callers)
    size = len(body.encode()) + len(refs.encode())
    print(f"|{lang}|{run}|{len(hits)}|{len(source)}|{size}|{plain*1000:.1f}|{elapsed*1000:.1f}|"
          f"{found}/{len(callers)}|{'pass' if valid else 'fail'}|", flush=True)
    return valid


def command(root):
    return ["serena", "start-mcp-server", "--project", str(root), "--agent-interface", "tools",
         "--enable-web-dashboard", "false", "--enable-gui-log-window", "false"]


def check_opencode(root):
    smoke = runpy.run_path("/mcp_smoke.py")
    # Inspect the runtime namespace before using either lookup.
    code = "const names = JSON.parse(await (async () => {\n" + smoke["INVENTORY_JS"] + """
    })()).filter(name => name.startsWith("tools.serena.")).sort();
    if (!names.length) return "pending";
    const results = [];
    for (const [language, relative_path, symbol, marker, callers] of CASES) {
      const body = JSON.stringify(await tools.serena.find_symbol({
        relative_path, name_path_pattern: symbol, include_body: true
      }));
      const refs = JSON.stringify(await tools.serena.find_referencing_symbols({
        relative_path, name_path: symbol
      }));
      results.push(body.includes(symbol) && body.includes(marker)
                   && callers.every(name => refs.includes(name)));
    }
    return JSON.stringify({names, results});
    """.replace("CASES", json.dumps(CASES))

    class ScriptedProvider(smoke["Inventory"]):
        def do_POST(self):
            size = int(self.headers.get("Content-Length", 0))
            if self.path != "/v1/chat/completions" or not 0 < size < 2**22:
                self.send_error(400)
                return
            request = json.loads(self.rfile.read(size))
            message = {"role": "assistant", "content": "OK"}
            if any(t["function"]["name"] == "execute" for t in request.get("tools", [])):
                # One retry while the asynchronous MCP connection starts.
                if self.server.attempts < 2 and not any(
                    m["role"] == "tool" and "pending" not in str(m.get("content"))
                    for m in request["messages"]
                ):
                    self.server.attempts += 1
                    time.sleep(4)
                    message = {"role": "assistant", "tool_calls": [{
                        "id": f"call_probe_{self.server.attempts}", "type": "function",
                        "function": {"name": "execute", "arguments": json.dumps({"code": code})},
                    }]}
            self.reply(message, request.get("stream", False))

    with HTTPServer(("127.0.0.1", 0), ScriptedProvider) as server:
        server.attempts = 0
        config = {
            "update": "disable", "snapshots": False,
            "providers": {"local": {
                "name": "Offline", "package": "@opencode/ai/providers/openai-compatible",
                "settings": {"baseURL": f"http://127.0.0.1:{server.server_port}/v1", "apiKey": "offline"},
                "models": {"build": {"modelID": "offline", "capabilities": {"tools": True, "input": ["text"], "output": ["text"]},
                                     "limit": {"context": 131072, "output": 16384}}},
            }},
            "mcp": {"timeout": {"startup": 90000},
                    "servers": {"serena": {"type": "local", "command": command(root)}}},
        }
        cfg = Path.home() / ".config/opencode/opencode.json"
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text(json.dumps(config))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            result = subprocess.run(
                ["opencode", "run", "--standalone", "--auto", "--format", "json",
                 "--model", "local/build", "Run the offline navigation probe."],
                cwd=root, env=dict(os.environ, OPENCODE_DISABLE_FREE_MODELS="1"),
                capture_output=True, timeout=150)
        finally:
            server.shutdown()
            thread.join()
    print(f"\nOpenCode exit {result.returncode}, scripted calls {server.attempts}.")
    expected = {"names": sorted("tools.serena." + name for name in TOOLS),
                "results": [True] * len(CASES)}
    outputs = []
    for line in result.stdout.splitlines():
        if not line.strip():
            continue
        event = json.loads(line)
        if event["type"] == "error":
            raise RuntimeError("OpenCode error")
        if event["type"] == "tool_use":
            part = event["part"]
            state = part["state"]
            if (part["tool"] != "execute" or state["status"] != "completed"
                    or state["input"]["code"] != code or smoke["nested_metadata"](state).get("error")):
                raise RuntimeError("Unexpected or failed Code Mode call")
            outputs.append(state["output"])
    if (result.returncode or len(outputs) != server.attempts or not outputs
            or outputs[:-1] not in ([], ["pending"]) or outputs[-1] == "pending"
            or json.loads(outputs[-1]) != expected):
        raise RuntimeError("OpenCode catalog or navigation mismatch")
    print("\nOpenCode Code Mode passed for Python and TypeScript with five Serena tools.")


def main():
    root = Path.home() / "mrmap"
    prepare(root)
    start = time.monotonic()
    process = subprocess.Popen(
        command(root),
        cwd=root, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        client = Client(process)
        client.request("initialize", protocolVersion="2025-06-18", capabilities={},
                       clientInfo={"name": "mrmap-probe", "version": "1"})
        client.send(method="notifications/initialized")
        catalog = client.request("tools/list")
        exposed = {t["name"] for t in catalog["tools"]}
        if exposed != TOOLS or catalog.get("nextCursor"):
            raise RuntimeError(f"Unexpected catalog ({len(exposed)} tools, {len(TOOLS-exposed)} missing)")
        print(f"Serena initialization and catalog {time.monotonic()-start:.2f}s. Five read-only tools.\n")
        print("|Language|Round|grep bytes|File bytes|MCP bytes|grep + read ms|MCP ms|Callers|Check|")
        print("|---|---|---|---|---|---|---|---|---|")
        outcomes = [compare(client, root, case, run) for run in (1, 2, 3) for case in CASES]
        if not all(outcomes):
            return 1
    finally:
        process.stdin.close()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


    check_opencode(root)
    print("REPLAY=" + base64.b64encode(gzip.compress(json.dumps(RECORDS).encode())).decode())


if __name__ == "__main__":
    raise SystemExit(main())
