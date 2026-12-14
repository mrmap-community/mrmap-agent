#!/usr/bin/env bash
# Run on the Docker host with authenticated gh and a trusted successful default-branch run.
set -euo pipefail
run_id="${1:?Usage: bash docker/grounded-docs/import.sh RUN_ID}"
[[ "$run_id" =~ ^[0-9]+$ ]]
repo=mrmap-community/mrmap-agent
branch="$(gh repo view "$repo" --json defaultBranchRef --jq .defaultBranchRef.name)"
gh run view "$run_id" --repo "$repo" --json conclusion,headBranch,workflowName,event --jq   'select(.conclusion == "success" and .workflowName == "Grounded Docs evaluation" and (.event == "schedule" or .event == "workflow_dispatch")) | .headBranch' | grep -Fx "$branch" >/dev/null
command -v flock >/dev/null
exec 9>"${TMPDIR:-/tmp}/mrmap-grounded-import.lock"
flock -n 9 || { echo "Another index import is running" >&2; exit 1; }
volume="grounded-index-$run_id"
network="grounded-import-net-$run_id"
server="grounded-import-server-$run_id"
created=false
network_created=false
server_created=false
config="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/hardened.json"
validated=false
cleanup() {
  if [[ "$server_created" == true ]]; then docker rm -f "$server" >/dev/null 2>&1 || true; fi
  if [[ "$network_created" == true ]]; then docker network rm "$network" >/dev/null 2>&1 || true; fi
  if [[ "$created" == true && "$validated" == false ]]; then docker volume rm "$volume" >/dev/null || true; fi
  rm -rf "$artifact"
}
# Never overwrite an existing index.
if docker volume inspect "$volume" >/dev/null 2>&1; then echo "Volume already exists: $volume" >&2; exit 1; fi
artifact="$(mktemp -d)"
trap cleanup EXIT
gh run download "$run_id" --repo "$repo" --name "grounded-index-$run_id" --dir "$artifact"
(cd "$artifact"; sha256sum -c SHA256SUMS)
IMAGE="$(cat "$artifact/image.txt")"
[[ "$IMAGE" =~ ^ghcr\.io/arabold/docs-mcp-server@sha256:[a-f0-9]{64}$ ]]
if ! docker pull "$IMAGE"; then
  mkdir -p "$artifact/docker-config"
  docker --config "$artifact/docker-config" pull "$IMAGE"
fi
docker pull python:3.13-alpine
docker volume create "$volume" >/dev/null
created=true
docker network create --internal "$network" >/dev/null
network_created=true
docker run --rm -i --network none --cap-drop ALL --security-opt no-new-privileges -v "$volume:/data" python:3.13-alpine tar -xzf - -C /data < "$artifact/index.tar.gz"
docker run -d --name "$server" --network "$network" --cap-drop ALL --security-opt no-new-privileges --memory 2g --cpus 2 -e DOCS_MCP_TELEMETRY=false -e DOCS_MCP_APP_TELEMETRY_ENABLED=false -v "$volume:/data:ro" -v "$config:/hardened.json:ro" "$IMAGE" mcp --config /hardened.json --protocol http --host 0.0.0.0 --port 6280 --read-only >/dev/null
server_created=true
docker run --rm -i --user "$(id -u):$(id -g)" --network "$network" --cap-drop ALL --security-opt no-new-privileges -e SERVER="$server" -v "${artifact}/exact-cases.tsv:/cases.tsv:ro" python:3.13-alpine python - <<'PY'
import concurrent.futures, json, os, time, urllib.request
url = "http://" + os.environ["SERVER"] + ":6280/mcp"
def rpc(method, params, session=None, request_id=1):
    body = {"jsonrpc":"2.0","method":method,"params":params}
    if request_id is not None:
        body["id"] = request_id
    headers = {"Content-Type":"application/json","Accept":"application/json, text/event-stream","MCP-Protocol-Version":"2025-03-26"}
    if session:
        headers["Mcp-Session-Id"] = session
    with urllib.request.urlopen(urllib.request.Request(url, json.dumps(body).encode(), headers), timeout=30) as response:
        raw = response.read().decode()
        sid = response.headers.get("Mcp-Session-Id", session)
        if not raw:
            return {}, sid
        if raw.lstrip().startswith("{"):
            return json.loads(raw), sid
        return json.loads(next(line[6:] for line in raw.splitlines() if line.startswith("data: "))), sid
def connect():
    result, sid = rpc("initialize", {"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"eval","version":"1"}})
    assert "result" in result, result
    rpc("notifications/initialized", {}, sid, None)
    result, _ = rpc("tools/list", {}, sid)
    return sid, result["result"]["tools"]
for attempt in range(30):
    try:
        sid, tools = connect()
        break
    except Exception:
        if attempt == 29:
            raise
        time.sleep(2)
print(json.dumps(tools, indent=2))
for name in ("scrape_docs", "remove_docs", "refresh_docs"):
    result, _ = rpc("tools/call", {"name":name,"arguments":{}}, sid)
    assert "error" in result or result.get("result",{}).get("isError"), result
names = [t["name"] for t in tools]
assert not any(any(word in n.lower() for word in ("scrape","remove","refresh","rename","compact","index","delete")) for n in names), names
search = next(t for t in tools if "search" in t["name"].lower())
props = search["inputSchema"]["properties"]
args = {}
for key in props:
    k = key.lower()
    if k in ("library","libraryname","library_name"):
        args[key] = "django"
    elif k in ("query","searchquery","search_query"):
        args[key] = "select_related foreign key"
    elif k == "version":
        args[key] = "5.2.0"
    elif k == "limit":
        args[key] = 3
    elif k in ("exactmatch","exact_match"):
        args[key] = True
assert set(search["inputSchema"].get("required", [])) <= args.keys(), search
def client(i):
    sid, _ = connect()
    durations = []
    cases = [line.rstrip("\n").split("\t") for line in open("/cases.tsv")]
    for j in range(len(cases)):
        lib, version, query, expected = cases[(i+j)%len(cases)]
        local_args = dict(args, library=lib, version=version, query=query, limit=10)
        resolved, _ = rpc("tools/call", {"name":"find_version","arguments":{"library":lib,"targetVersion":version}}, sid)
        assert not resolved.get("result", {}).get("isError"), resolved
        assert resolved["result"]["content"][0]["text"] == f"Best match: {version}.", resolved
        start = time.monotonic()
        result, _ = rpc("tools/call", {"name":search["name"],"arguments":local_args}, sid, j+2)
        durations.append(time.monotonic()-start)
        assert "error" not in result and not result["result"].get("isError"), result
        assert __import__("re").search(expected, json.dumps(result["result"]), __import__("re").I), result
    return durations
with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
    times = sorted(t for batch in pool.map(client, range(8)) for t in batch)
assert len(times) == 8 * len(open("/cases.tsv").readlines())
p95 = times[int(len(times)*0.95)-1]
print(f"requests={len(times)} p95={p95:.3f}s max={max(times):.3f}s")
assert p95 < 1.0, p95
PY
validated=true
printf '\nValidated candidate (not activated):\nGROUNDED_INDEX_VOLUME=%s\nGROUNDED_DOCS_IMAGE=%s\n' "$volume" "$IMAGE"
