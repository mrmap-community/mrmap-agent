"""Run inside the built runner, unprivileged and with no network."""
import json
import os
from pathlib import Path
import runpy
import subprocess
import tempfile

# Every pilot mode must serve the expected catalog and navigate both
# languages; the live-checkout mode additionally must not dirty the repo it
# points at, and the edit mode must actually rewrite a symbol in the checkout.
# probe.py reads the canary environment at import, so it is loaded per mode.
for checkout, edit in (("0", "0"), ("1", "0"), ("1", "1")):
    os.environ["SERENA_CHECKOUT"] = checkout
    os.environ["SERENA_EDIT_TOOLS"] = edit
    probe = runpy.run_path("/probe.py")
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        # Production layout: one shared bare cache, the job in a linked
        # worktree. info/exclude must take effect from the common dir.
        cache = work / "repository.git"
        subprocess.run(["git", "init", "-q", "--bare", str(cache)], check=True)
        seed = work / "seed"
        subprocess.run(["git", "init", "-q", str(seed)], check=True)
        repo = work / "repo"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        (repo / "sample.py").write_text("def example():\n    return 17\n")
        (repo / "sample.ts").write_text("export function example() { return 17; }\n")
        (repo / "tsconfig.json").write_text('{"include":["*.ts","*.tsx"]}')
        subprocess.run(["git", "add", "."], cwd=repo, check=True)
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@invalid",
                        "commit", "-q", "-m", "init"], cwd=repo, check=True)
        subprocess.run(["git", "-C", str(repo), "push", "-q", str(cache), "HEAD:master"], check=True)
        subprocess.run(["git", "worktree", "add", "-q", "--detach", str(work / "wt"), "master"],
                       cwd=cache, check=True)
        repo = work / "wt"
        subprocess.run(["python3", "-I", "/opt/mrmap-runner/serena_pilot.py", tmp],
                       cwd=repo, check=True)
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
                if edit == "1":
                    client.call("replace_symbol_body", name_path="example",
                                relative_path="sample.py",
                                body="def example():\n    return 42\n")
                    if "return 42" not in (repo / "sample.py").read_text():
                        raise RuntimeError("replace_symbol_body did not modify the checkout")
                    subprocess.run(["git", "checkout", "--", "sample.py"], cwd=repo, check=True)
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
