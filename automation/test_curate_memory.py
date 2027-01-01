"""Unit-Tests fuer den Kuratur-Job (curate_memory) — ohne Netzwerk."""
import io
import json
import re
import unittest
from pathlib import Path

import curate_memory as cm

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "OTA-SEKRETT-WERT-darf-niemals-in-logs"


def sse(text):
    payload = {"result": {"content": [{"type": "text", "text": text}]}}
    return ("data: " + json.dumps(payload) + "\n\n").encode()


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeOpen:
    """Simuliert den MCP: Responses nach Toolnamen, protokolliert Requests."""

    def __init__(self, responses=None, token=TOKEN):
        self.responses = responses or {}
        self.calls = []
        self.token = token

    def __call__(self, request, timeout=None):
        body = json.loads(request.data.decode())
        name = body["params"]["name"]
        self.calls.append((name, body["params"]["arguments"],
                           dict(request.headers)))
        assert request.headers.get("Authorization") == f"Bearer {self.token}"
        assert request.headers.get("Host") == "ota-erweiterungen"
        canned = self.responses.get(name)
        if callable(canned):
            text = canned(*self.calls)
        elif isinstance(canned, Exception):
            raise canned
        else:
            text = canned or ""
        return FakeResponse(sse(text))


def record(rid="MC001", status="aktiv", available="2026-12-01", content=None,
           memory_type="episodisch"):
    return {
        "id": rid, "status": status, "available_at": available,
        "memory_type": memory_type, "roles": ["build"], "domains": ["backend"],
        "scope": "repository", "last_observed_at": "2026-12-20",
        "gedaechnis_notiz": {"content": content or f"Inhalt von {rid}."},
    }


def mcp_with(fake):
    return cm.FabrikMCP("http://10.99.21.254:8091/gedaechtnis/mcp",
                        "ota-erweiterungen", TOKEN, opener=fake)


class Allowlist(unittest.TestCase):
    def test_fremder_host_abgelehnt(self):
        for url in ("https://evil.example/gedaechtnis/mcp",
                    "http://10.99.21.254:9999/gedaechtnis/mcp",
                    "http://localhost:8091/gedaechtnis/mcp"):
            with self.assertRaises(cm.CuratorError):
                cm.FabrikMCP(url, "ota-erweiterungen", TOKEN)

    def test_leerer_token_abgelehnt(self):
        with self.assertRaises(cm.CuratorError):
            cm.FabrikMCP("http://10.99.21.254:8091/gedaechtnis/mcp",
                         "ota-erweiterungen", "")

    def test_identity_immer_gesetzt(self):
        fake = FakeOpen({"memory_recall": ""})
        mcp_with(fake).call("memory_recall", {"query": "x"})
        _, arguments, _ = fake.calls[0]
        self.assertEqual(arguments["ota_sitzung"], "mrmap-fabrik")
        self.assertTrue(arguments["ota_titel"])
        self.assertTrue(arguments["ota_verzeichnis"])

    def test_plain_json_antwort_ohne_sse_umbruch(self):
        # Der Server antwortet je nach Pfad ohne "data:"-Zeile.
        plain = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {
            "content": [{"type": "text", "text": "Memory of this session is empty."}],
            "isError": False}}).encode()

        def responder(request, timeout=None):
            return FakeResponse(plain)

        text = cm.FabrikMCP("http://10.99.21.254:8091/gedaechtnis/mcp",
                            "ota-erweiterungen", TOKEN, opener=responder).call(
            "memory_recall", {"query": "x"})
        self.assertIn("empty", text)


class Secrets(unittest.TestCase):
    def test_token_niemals_im_klartext_der_eigenen_ausgaben(self):
        # Servertext, der versehentlich den Token enthaelt, wird abgewehrt.
        fake = FakeOpen({"memory_recall": f"echo {TOKEN}"})
        with self.assertRaises(cm.CuratorError):
            mcp_with(fake).call("memory_recall", {"query": "x"})

    def test_serverfehler_saniert(self):
        fake = FakeOpen({"memory_save": RuntimeError(TOKEN)})
        with self.assertRaises(cm.CuratorError) as caught:
            mcp_with(fake).call("memory_save", {"content": "x"})
        self.assertNotIn(TOKEN, str(caught.exception))

    def test_tool_error_wird_abbruch(self):
        payload = {"result": {"isError": True,
                              "content": [{"type": "text", "text": "This key is read-only"}]}}

        def responder(request, timeout=None):
            return FakeResponse(("data: " + json.dumps(payload) + "\n\n").encode())

        with self.assertRaises(cm.CuratorError):
            cm.FabrikMCP("http://10.99.21.254:8091/gedaechtnis/mcp",
                         "ota-erweiterungen", TOKEN, opener=responder).call(
                "memory_save", {"content": "x"})


class Auswahl(unittest.TestCase):
    def test_kandidat_und_future_data_uebersprungen(self):
        self.assertEqual(cm.is_eligible(record(status="kandidat"), "2027-01-01"),
                         ("skip", None))
        action, detail = cm.is_eligible(record(available="2027-06-01"), "2027-01-01")
        self.assertEqual(action, "future")
        self.assertEqual(detail, "2027-06-01")
        self.assertEqual(cm.is_eligible(record(), "2027-01-01")[0], "sync")
        self.assertEqual(cm.is_eligible(record(status="retired"), "2027-01-01")[0],
                         "retired")


class Notizformat(unittest.TestCase):
    def test_marker_und_limit(self):
        base = record(memory_type="transaktiv")
        text, kind, tags = cm.build_note(base)
        self.assertLessEqual(len(text), cm.NOTE_MAX)
        marker = cm.MARKER_RE.search(text)
        self.assertTrue(marker, text[-120:])
        self.assertEqual(marker.group(1), "MC001")
        self.assertEqual(kind, "ablauf")
        self.assertIn("mc001", tags)
        self.assertIn("fabrik-kuratur", tags)
        # Hash ist stabil gegen Schluesselreihenfolge/zusaetzliche Recordfelder,
        # aendert sich aber mit dem Inhalt.
        same = json.loads(json.dumps(dict(base, **{"z": 1})))
        self.assertEqual(cm.MARKER_RE.search(cm.build_note(same)[0]).group(2),
                         marker.group(2))
        changed = record(memory_type="transaktiv", content="Inhalt von MC001 geaendert.")
        self.assertNotEqual(cm.MARKER_RE.search(cm.build_note(changed)[0]).group(2),
                            marker.group(2))

    def test_ohne_notiztext_fehler(self):
        kaputt = record()
        kaputt["gedaechnis_notiz"] = {}
        with self.assertRaises(cm.CuratorError):
            cm.build_note(kaputt)


class Sync(unittest.TestCase):
    def _run(self, recall_text, records, apply=True):
        fake = FakeOpen({
            "memory_recall": recall_text,
            "memory_save": lambda *call: "Saved as [abc12345].",
            "memory_update": lambda *call: "Updated [abc12345].",
            "memory_forget": lambda *call: "Deleted [abc12345].",
        })
        limiter = cm.RateLimiter(interval=0, clock=lambda: 0.0, sleep=lambda s: None)
        stats = cm.sync(mcp_with(fake), records, "2027-01-01", limiter, apply=apply)
        return stats, fake

    def test_neue_notiz_wird_gespeichert(self):
        stats, fake = self._run("Memory of this session is empty.", [record()])
        self.assertEqual(stats["gespeichert"], 1)
        self.assertEqual(fake.calls[-1][0], "memory_save")
        arguments = fake.calls[-1][1]
        self.assertTrue(cm.MARKER_RE.search(arguments["content"]))
        self.assertEqual(arguments["kind"], "fakt")

    def test_unveraendert_kein_schreiben(self):
        note, _, _ = cm.build_note(record())
        stats, fake = self._run(f"[deadbeef] {note}", [record()])
        self.assertEqual(stats["unveraendert"], 1)
        self.assertEqual([c[0] for c in fake.calls], ["memory_recall"])

    def test_geaenderte_notiz_wird_aktualisiert(self):
        alt, _, _ = cm.build_note(record(content="alter text"))
        stats, fake = self._run(f"[deadbeef] {alt}", [record()])
        self.assertEqual(stats["aktualisiert"], 1)
        self.assertEqual(fake.calls[-1][0], "memory_update")
        self.assertEqual(fake.calls[-1][1]["id"], "deadbeef")

    def test_retired_loescht_notiz(self):
        note, _, _ = cm.build_note(record())
        stats, fake = self._run(f"[cafe0001] {note}", [record(status="retired")])
        self.assertEqual(stats["entfernt"], 1)
        self.assertEqual(fake.calls[-1][0], "memory_forget")
        self.assertEqual(fake.calls[-1][1]["id"], "cafe0001")

    def test_dry_run_ohne_schreibaufrufe(self):
        stats, fake = self._run("Memory of this session is empty.", [record()],
                                apply=False)
        self.assertEqual(stats["gespeichert"], 1)
        self.assertEqual([c[0] for c in fake.calls], ["memory_recall"])


class Rate(unittest.TestCase):
    def test_mindestabstand(self):
        ticks = iter([0.0, 0.0, 0.9, 0.9, 5.0, 5.0])
        slept = []
        limiter = cm.RateLimiter(interval=1.05, clock=lambda: next(ticks),
                                 sleep=slept.append)
        limiter.wait()
        limiter.wait()  # 0.9s nach erstem -> warten 0.15
        self.assertEqual(len(slept), 1)
        self.assertAlmostEqual(slept[0], 0.15, places=6)
        limiter.wait()  # 5.0 > intervall -> kein sleep
        self.assertEqual(len(slept), 1)


class Index(unittest.TestCase):
    def _write(self, tmp, records, index_entries):
        base = Path(tmp)
        (base / "records").mkdir(parents=True)
        for entry in index_entries:
            path = base / "records" / f"{entry['id'].lower()}.json"
            path.write_text(json.dumps(next(r for r in records if r["id"] == entry["id"])),
                            encoding="utf-8")
        index = {"schema": "mrmap-memory-index/1", "records": [
            {**e, "datei": f"records/{e['id'].lower()}.json"} for e in index_entries]}
        (base / "index.json").write_text(json.dumps(index), encoding="utf-8")
        return base

    def test_divergenenz_index_record_wird_uebersprungen(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            base = self._write(tmp, [record(rid="MC001", status="kandidat")],
                               [{"id": "MC001", "status": "aktiv"}])
            records = cm.load_records(str(base / "records"), str(base / "index.json"))
            self.assertEqual(records, [])

    def test_konsistente_records_geladen(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            base = self._write(tmp, [record()], [{"id": "MC001", "status": "aktiv"}])
            records = cm.load_records(str(base / "records"), str(base / "index.json"))
            self.assertEqual([r["id"] for r in records], ["MC001"])


class WorkflowSicherheit(unittest.TestCase):
    def test_curator_workflow_haelt_sicherheitsregln_ein(self):
        import yaml
        text = (ROOT / ".github/workflows/memory-curate.yml").read_text()
        data = yaml.safe_load(text)
        self.assertEqual(data["permissions"], {"contents": "read"})
        self.assertIn("concurrency", data)
        job = data["jobs"]["curate"]
        self.assertEqual(job["runs-on"], ["grounded-maintenance"])
        self.assertLessEqual(job["timeout-minutes"], 15)
        dumped = json.dumps(job)
        self.assertIn("secrets.OTA_FABRIK_WRITE_TOKEN", dumped)
        # Actions nur pinnen (40-hex) und kein checkout mit Credentials
        for match in re.finditer(r"uses:\s*([^\s@]+)@([0-9a-f]{40})", text):
            self.assertTrue(match.group(2))
        self.assertNotIn("github-token", dumped.lower())


if __name__ == "__main__":
    unittest.main()
