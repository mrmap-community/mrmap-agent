#!/bin/bash
set -eu
network=${1:?missing network}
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
        version = rpc("tools/call", {"name":"find_version","arguments":{"library":"ogc-wms","targetVersion":"1.3.0"}})
        assert version["result"]["content"][0]["text"] == "Best match: 1.3.0.", version
        result = rpc("tools/call",{"name":"search_docs","arguments":{"library":"ogc-wms","version":"1.3.0","query":"GetMap CRS axis order","limit":1}})
        assert "result" in result and not result["result"].get("isError"), result
        assert "GetMap" in json.dumps(result["result"]["content"]), result
        break
    except Exception:
        headers.pop("Mcp-Session-Id",None)
        if attempt == 29: raise
        time.sleep(2)
PY
