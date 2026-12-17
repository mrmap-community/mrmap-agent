"""Offline, deterministic MCP probe. No model, source execution or external services."""
import json
import re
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
TOOLS = {"find_symbol", "find_referencing_symbols"}


def prepare(root):
    root.mkdir()
    for _, path, *_ in CASES:
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(Path("/fixture") / path, root / path)
        (root / path).chmod(0o444)
    (root / "tsconfig.json").write_text('{"include":["frontend/**/*.ts"]}')
    config = Path.home() / ".serena"
    config.mkdir(exist_ok=True)
    (config / "serena_config.yml").write_text("""
language_backend: LSP
projects: []
fixed_tools: [find_symbol, find_referencing_symbols]
agent_interface: tools
web_dashboard: false
gui_log_window: false
ls_specific_settings:
  python:
    ls_path: /usr/local/bin/pyright-langserver
""")
    (root / ".serena").mkdir()
    (root / ".serena/project.yml").write_text("""
project_name: mrmap_probe
language_servers: [python, typescript]
read_only: true
fixed_tools: [find_symbol, find_referencing_symbols]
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
    found = sum(bool(re.search(r"\b" + name + r"\b", refs)) for name in callers)
    valid = symbol in body and marker in body and found == len(callers)
    size = len(body.encode()) + len(refs.encode())
    print(f"|{lang}|{run}|{len(hits)}|{len(source)}|{size}|{plain*1000:.1f}|{elapsed*1000:.1f}|"
          f"{found}/{len(callers)}|{'pass' if valid else 'fail'}|", flush=True)
    return valid


def main():
    root = Path.home() / "mrmap"
    prepare(root)
    start = time.monotonic()
    process = subprocess.Popen(
        ["serena", "start-mcp-server", "--project", str(root), "--agent-interface", "tools",
         "--enable-web-dashboard", "false", "--enable-gui-log-window", "false"],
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
        print(f"Serena initialization and catalog {time.monotonic()-start:.2f}s. Two read-only tools.\n")
        print("|Language|Round|grep bytes|File bytes|MCP bytes|grep + read ms|MCP ms|Callers|Check|")
        print("|---|---|---|---|---|---|---|---|---|")
        outcomes = [compare(client, root, case, run) for run in (1, 2, 3) for case in CASES]
        return int(not all(outcomes))
    finally:
        process.stdin.close()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


if __name__ == "__main__":
    raise SystemExit(main())
