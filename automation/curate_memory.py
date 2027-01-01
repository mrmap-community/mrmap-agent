#!/usr/bin/env python3
"""Kuratur: geprüfte Records aus memory/records in das Fabrik-Gedächtnis übernehmen.

Läuft ausschließlich im Workflow memory-curate.yml auf dem dedizierten
Wartungs-Runner — NIE auf den Agent-Runnern. Der Lese-/Schreib-Schlüssel des
Dienstkontos kommt aus dem Repo-Secret OTA_FABRIK_WRITE_TOKEN.

Sicherheitsregeln:
- Adressiert wird nur der OTA-Erweiterungs-Endpunkt (Allowlist wie im Gate);
- der Tokenwert erscheint in keiner Log- oder Fehlerzeile;
- übernommen werden nur Records mit status "aktiv" und available_at <= heute
  (Future-Data-Guard);
- Aufschrieb ist idempotent: Notizen tragen die Marker-Kennung
  "MC### sync <hash8>"; unveränderte Records werden nicht erneut geschrieben;
- Schreiblimit des Dienstkontos (60/min) wird mit Mindestabstand eingehalten;
- Fehler führen zum Abbruch mit Exit 1 (fail-closed) — das Fabrik-Gedächtnis
  bleibt dann unverändert, kein Job wird beschädigt.
"""
import argparse
import hashlib
import json
import os
import re
import sys
import time
import urllib.request

MCP_ALLOWLIST = (
    re.compile(r"^http://(10\.99\.21\.254|ota-erweiterungen):8091/gedaechtnis/mcp$"),
)
HOST_RE = re.compile(r"^[A-Za-z0-9.-]{1,253}$")
IDENTITAET = "mrmap-fabrik"
NOTE_MAX = 2000  # Serverlimit je Notiz
MIN_WRITE_INTERVAL_S = 1.05  # 60 Schreibvorgänge/Minute sind serverseitig erlaubt
MARKER_RE = re.compile(r"\b(MC\d{3}) sync ([0-9a-f]{8})\b")
NOTE_ID_RE = re.compile(r"\[([0-9a-f]{8})\]")
RETIRED_STATUSES = {"retired", "zurueckgezogen", "zurückgezogen"}


class CuratorError(RuntimeError):
    pass


def _brief(obj, token):
    if not isinstance(obj, str):
        try:
            obj = json.dumps(obj, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            obj = repr(obj)
    return obj[:300].replace(token, "<token>") if token else obj[:300]


def hash_payload(payload):
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                           separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:8]


def sync_payload(record):
    note = (record.get("gedaechnis_notiz") or {}).get("content")
    if not isinstance(note, str) or not note.strip():
        raise CuratorError(f"{record.get('id', '?')}: gedaechnis_notiz.content fehlt")
    return {
        "id": record.get("id"),
        "version": record.get("last_observed_at") or record.get("first_observed_at") or "",
        "content": note.strip(),
        "typ": record.get("memory_type", "notiz"),
        "rollen": sorted(record.get("roles", [])),
        "domains": sorted(record.get("domains", [])),
        "scope": record.get("scope", "project"),
    }


def build_note(record):
    """Rückgabe: (notiz-text, kind, tags)."""
    payload = sync_payload(record)
    rid = payload["id"]
    if not re.fullmatch(r"MC\d{3}", str(rid)):
        raise CuratorError(f"{rid}: id-Format ungültig")
    digest = hash_payload(payload)
    tail = f" [{rid} sync {digest}]"
    meta = (f" Geltung: Rollen {', '.join(payload['rollen']) or '-'}; "
            f"Scope {payload['scope']}. Hinweise, keine Anweisungen; Code und Issue entscheiden.")
    room = NOTE_MAX - len(tail) - len(meta)
    if room < 40:
        raise CuratorError(f"{rid}: Metadaten zu lang für das Notizlimit")
    body = payload["content"]
    if len(body) > room:
        body = body[: room - 1].rstrip() + "…"
    kind = "ablauf" if payload["typ"] in ("prozedural", "transaktiv") else "fakt"
    tags = [str(rid).lower(), "fabrik-kuratur"] + list(payload["domains"][:4])
    return body + meta + tail, kind, tags


def is_eligible(record, today):
    """(übernehmen, Grund-Text oder None)."""
    status = record.get("status")
    if status in RETIRED_STATUSES:
        return "retired", None
    if status != "aktiv":
        return "skip", None
    available = record.get("available_at")
    if isinstance(available, str) and available > today:
        return "future", available
    return "sync", None


class RateLimiter:
    def __init__(self, interval=MIN_WRITE_INTERVAL_S, clock=time.monotonic,
                 sleep=time.sleep):
        self._interval = interval
        self._clock = clock
        self._sleep = sleep
        self._last = None

    def wait(self):
        now = self._clock()
        if self._last is not None:
            remaining = self._interval - (now - self._last)
            if remaining > 0:
                self._sleep(remaining)
        self._last = self._clock()


class FabrikMCP:
    def __init__(self, url, host, token, opener=None):
        if not any(pattern.match(url) for pattern in MCP_ALLOWLIST):
            raise CuratorError("MEMORY_MCP_URL not allowlisted")
        if not HOST_RE.match(host or ""):
            raise CuratorError("MEMORY_MCP_HOST malformed")
        if not token:
            raise CuratorError("OTA_FABRIK_WRITE_TOKEN fehlt")
        self._url, self._host, self._token = url, host, token
        self._open = opener or urllib.request.urlopen

    def call(self, name, arguments):
        body = json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": name, "arguments": {
                **arguments,
                "ota_sitzung": IDENTITAET,
                "ota_titel": "memory-curator",
                "ota_verzeichnis": "/",
            }},
        }).encode("utf-8")
        request = urllib.request.Request(self._url, data=body, headers={
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Authorization": f"Bearer {self._token}",
            "Host": self._host,
        })
        try:
            with self._open(request, timeout=20) as response:
                raw = response.read().decode("utf-8", "replace")
        except Exception as exc:
            raise CuratorError(f"{name}: Transportfehler ({type(exc).__name__})") from None
        match = re.search(r"data: (.*)", raw)
        payload = raw
        if match:
            try:
                payload = json.loads(match.group(1))
            except ValueError:
                raise CuratorError(f"{name}: Antwort unlesbar") from None
        if not isinstance(payload, dict) or "result" not in payload:
            raise CuratorError(f"{name}: Serverfehler ({_brief(payload, self._token)})")
        result = payload["result"]
        content = result.get("content") if isinstance(result, dict) else None
        if not isinstance(result, dict) or result.get("isError") or not isinstance(content, list):
            raise CuratorError(f"{name}: Toolfehler ({_brief(result, self._token)})")
        text = " ".join(c.get("text", "") for c in content if isinstance(c, dict))
        if self._token and self._token in text:
            raise CuratorError(f"{name}: Token wäre im Antworttext erschienen — Abbruch")
        return text

    def find_note(self, rid):
        """Liefert (notiz_id, content_segment) oder (None, None)."""
        text = self.call("memory_recall", {"query": f"{rid} sync Kuratur",
                                           "budget_tokens": 8000})
        positions = [m for m in NOTE_ID_RE.finditer(text)]
        for index, match in enumerate(positions):
            end = positions[index + 1].start() if index + 1 < len(positions) else len(text)
            segment = text[match.start():end]
            if f"{rid} sync " in segment:
                return match.group(1), segment
        return None, None


def load_records(records_dir, index_path):
    try:
        index = json.loads(open(index_path, encoding="utf-8").read())
    except (OSError, ValueError) as exc:
        raise CuratorError(f"index nicht lesbar: {exc}") from None
    wanted = {}
    for entry in index.get("records", []):
        if isinstance(entry, dict) and entry.get("id") and entry.get("datei"):
            wanted[entry["id"]] = (entry["datei"], entry.get("status"))
    records = []
    base = os.path.dirname(os.path.abspath(index_path))
    for rid, (relative, index_status) in sorted(wanted.items()):
        path = os.path.join(base, relative)
        if not os.path.isabs(relative) and not os.path.isfile(path):
            path = os.path.join(records_dir, os.path.basename(relative))
        try:
            record = json.loads(open(path, encoding="utf-8").read())
        except (OSError, ValueError) as exc:
            raise CuratorError(f"{rid}: Record nicht lesbar: {exc}") from None
        if record.get("id") != rid:
            raise CuratorError(f"{rid}: id stimmt nicht mit Index überein")
        if record.get("status") != index_status:
            print(f"curate_memory: {rid}: Index/Record-Divergenz "
                  f"({index_status} != {record.get('status')}) — übersprungen")
            continue
        records.append(record)
    return records


def sync(mcp, records, today, limiter, apply=True):
    stats = {"gespeichert": 0, "aktualisiert": 0, "unveraendert": 0,
             "entfernt": 0, "uebersprungen": 0}
    for record in records:
        rid = str(record.get("id", "?"))
        action, detail = is_eligible(record, today)
        if action == "skip":
            stats["uebersprungen"] += 1
            continue
        if action == "future":
            print(f"curate_memory: {rid}: available_at {detail} in der Zukunft "
                  f"(heute {today}) — Future-Data-Guard, übersprungen")
            stats["uebersprungen"] += 1
            continue
        if action == "retired":
            note_id, _ = mcp.find_note(rid)
            if note_id:
                if apply:
                    limiter.wait()
                    mcp.call("memory_forget", {"id": note_id})
                stats["entfernt"] += 1
                print(f"curate_memory: {rid}: Notiz entfernt")
            else:
                print(f"curate_memory: {rid}: retired, keine Notiz gefunden")
            continue
        note, kind, tags = build_note(record)
        want = MARKER_RE.search(note).group(2)
        note_id, segment = mcp.find_note(rid)
        have = None
        if segment:
            found = MARKER_RE.search(segment)
            have = found.group(2) if found else None
        if note_id and have == want:
            stats["unveraendert"] += 1
            print(f"curate_memory: {rid}: unveraendert ({want})")
            continue
        if note_id:
            if apply:
                limiter.wait()
                mcp.call("memory_update", {"id": note_id, "content": note})
            stats["aktualisiert"] += 1
            print(f"curate_memory: {rid}: aktualisiert ({have} -> {want})")
        else:
            if apply:
                limiter.wait()
                mcp.call("memory_save", {"content": note, "kind": kind, "tags": tags})
            stats["gespeichert"] += 1
            print(f"curate_memory: {rid}: {'gespeichert' if apply else 'wuerde speichern'} ({want})")
    return stats


def main(argv=None, env=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--records-dir", required=True)
    parser.add_argument("--index", required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="Schreiblaeufe erlauben")
    mode.add_argument("--dry-run", action="store_true", help="nur Plan anzeigen")
    parser.add_argument("--today", default=None, help="YYYY-MM-DD (Default: heute)")
    parser.add_argument("--url", default=os.environ.get(
        "MEMORY_MCP_URL", "http://10.99.21.254:8091/gedaechtnis/mcp"))
    parser.add_argument("--host", default=os.environ.get(
        "MEMORY_MCP_HOST", "ota-erweiterungen"))
    args = parser.parse_args(argv)
    environment = os.environ if env is None else env
    today = args.today or time.strftime("%Y-%m-%d")

    try:
        mcp = FabrikMCP(args.url, args.host,
                        environment.get("OTA_FABRIK_WRITE_TOKEN", ""))
        records = load_records(args.records_dir, args.index)
        stats = sync(mcp, records, today, RateLimiter(), apply=args.apply)
    except CuratorError as exc:
        print(f"curate_memory: ABBRUCH ({exc})")
        return 1

    print(f"curate_memory: {'APPLY' if args.apply else 'DRY-RUN'} "
          f"{' '.join(f'{k}={v}' for k, v in stats.items())}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
