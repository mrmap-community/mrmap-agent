"""Run inside the built runner, unprivileged and with no network."""
import json
import os
from pathlib import Path
import runpy
import subprocess
import tempfile

probe = runpy.run_path("/probe.py")
# Both pilot modes must serve the same catalog and navigate both languages;
# the live-checkout mode additionally must not dirty the repo it points at.
for checkout in ("0", "1"):
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        repo = work / "repo"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        (repo / "sample.py").write_text("def example():\n    return 17\n")
        (repo / "sample.ts").write_text("export function example() { return 17; }\n")
        (repo / "tsconfig.json").write_text('{"include":["*.ts","*.tsx"]}')
        subprocess.run(["git", "add", "."], cwd=repo, check=True)
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@invalid",
                        "commit", "-q", "-m", "init"], cwd=repo, check=True)
        subprocess.run(["python3", "-I", "/opt/mrmap-runner/serena_pilot.py", tmp], cwd=repo, check=True,
                       env={**os.environ, "SERENA_CHECKOUT": checkout})
        command = json.loads((work / "opencode.json").read_text())["mcp"]["servers"]["serena"]["command"]
        with subprocess.Popen(command, cwd=repo, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              text=True) as proc:
            try:
                client = probe["Client"](proc)
                client.request("initialize", protocolVersion="2025-06-18", capabilities={},
                               clientInfo={"name": "runner-test", "version": "1"})
                client.send(method="notifications/initialized")
                catalog = client.request("tools/list")
                if {t["name"] for t in catalog["tools"]} != probe["TOOLS"] or catalog.get("nextCursor"):
                    raise RuntimeError("Unexpected Serena catalog")
                for path in ("sample.py", "sample.ts"):
                    body = client.call("find_symbol", name_path_pattern="example",
                                       relative_path=path, include_body=True)
                    if "return 17" not in body:
                        raise RuntimeError(f"Navigation failed for {path}")
            finally:
                proc.stdin.close()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
        if checkout == "1":
            status = subprocess.check_output(["git", "status", "--porcelain"], cwd=repo)
            if status:
                raise RuntimeError(f"Checkout mode dirtied the repo: {status!r}")
