#!/usr/bin/env bash
# Host operator only. Use a candidate validated by import.sh from trusted main.
set -euo pipefail
run_id="${1:?Usage: bash activate.sh RUN_ID}"
[[ "$run_id" =~ ^[0-9]+$ ]]
dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec 9>"${TMPDIR:-/tmp}/mrmap-grounded-activate.lock"
flock -n 9
# Automated callers must use the shared host admission lock.
if [[ "${GROUNDED_REQUIRE_GATE:-false}" == true ]]; then
  : "${GROUNDED_GATE_FILE:?Missing shared admission lock}"
  exec 8<"$GROUNDED_GATE_FILE"
  flock -xn 8 || { echo "Coding jobs active; deployment deferred" >&2; exit 75; }
fi
# Refuse unresolved rollback state before importing anything.
if docker container inspect mrmap-grounded-production-rollback >/dev/null 2>&1; then
  echo "Recovering interrupted activation" >&2
  if docker container inspect mrmap-grounded-production >/dev/null 2>&1; then
    docker rm -f mrmap-grounded-production
  fi
  docker rename mrmap-grounded-production-rollback mrmap-grounded-production
  docker start mrmap-grounded-production >/dev/null
fi
# Repeated deployment of the running index is a no-op.
if [[ "$(docker container inspect -f '{{.State.Running}} {{range .Mounts}}{{if eq .Destination "/data"}}{{.Name}}{{end}}{{end}}' mrmap-grounded-production 2>/dev/null || true)" == "true grounded-index-$run_id" ]]; then
  echo "Index $run_id already active."
  exit 0
fi
# Import must succeed before touching the active service.
output="$(bash "$dir/import.sh" "$run_id")"
printf '%s\n' "$output"
volume="grounded-index-$run_id"
image="$(printf '%s\n' "$output" | sed -n 's/^GROUNDED_DOCS_IMAGE=//p')"
[[ "$image" =~ ^ghcr\.io/arabold/docs-mcp-server@sha256:[a-f0-9]{64}$ ]]
network=mrmap-grounded-production
server=mrmap-grounded-production
backup="$server-rollback"
docker network inspect "$network" >/dev/null 2>&1 || docker network create --internal "$network" >/dev/null
[[ "$(docker network inspect -f '{{.Internal}}' "$network")" == true ]]
if docker container inspect "$backup" >/dev/null 2>&1; then
  echo "Existing rollback container requires operator review" >&2
  exit 1
fi
old=false
created=false
rollback() {
  rc=$?
  if (( rc != 0 )); then
    if [[ "$created" == true ]]; then docker rm -f "$server" || true; fi
    if [[ "$old" == true ]]; then
      docker rename "$backup" "$server"
      docker start "$server"
    fi
  fi
}
trap rollback EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
if docker container inspect "$server" >/dev/null 2>&1; then
  docker rename "$server" "$backup"
  old=true
  docker stop "$backup"
fi
docker create --name "$server" --network "$network" --network-alias grounded-docs --restart unless-stopped --memory 2g --cpus 2 --cap-drop ALL --security-opt no-new-privileges -e DOCS_MCP_TELEMETRY=false -e DOCS_MCP_APP_TELEMETRY_ENABLED=false -v "$volume:/data:ro" -v "$dir/hardened.json:/hardened.json:ro" "$image" mcp --config /hardened.json --protocol http --host 0.0.0.0 --port 6280 --read-only >/dev/null
created=true
docker start "$server" >/dev/null
docker run --rm -i --network "$network" --cap-drop ALL --security-opt no-new-privileges python:3.13-alpine python - <<'PY'
import json, time, urllib.request
url = "http://grounded-docs:6280/mcp"
headers = {"Content-Type":"application/json","Accept":"application/json, text/event-stream"}
def rpc(method, params, id=1):
    body = {"jsonrpc":"2.0","method":method,"params":params}
    if id is not None: body["id"] = id
    with urllib.request.urlopen(urllib.request.Request(url,json.dumps(body).encode(),headers),timeout=10) as r:
        if r.headers.get("Mcp-Session-Id"): headers["Mcp-Session-Id"] = r.headers["Mcp-Session-Id"]
        raw = r.read().decode()
    if not raw: return {}
    return json.loads(raw if raw.lstrip().startswith("{") else next(x[6:] for x in raw.splitlines() if x.startswith("data: ")))
for attempt in range(30):
    try:
        assert "result" in rpc("initialize",{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"activation","version":"1"}})
        rpc("notifications/initialized",{},None)
        tools = rpc("tools/list",{})["result"]["tools"]
        assert {"search_docs","find_version"} <= {t["name"] for t in tools}
        result = rpc("tools/call",{"name":"search_docs","arguments":{"library":"ogc-wms","version":"1.3.0","query":"GetMap CRS axis order","limit":1}})
        assert "result" in result and not result["result"].get("isError"), result
        assert result["result"]["content"], result
        break
    except Exception:
        headers.pop("Mcp-Session-Id",None)
        if attempt == 29: raise
        time.sleep(2)
PY
trap - EXIT
if [[ "$old" == true ]]; then docker rm "$backup"; fi
echo "Activated $volume; previous index volume retained."
