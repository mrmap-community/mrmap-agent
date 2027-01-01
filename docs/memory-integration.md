# OTA-Memory-Anbindung der Agenten (Phase 1, opt-in)

Stand: 2027-01-01. Grundlage: `learning-design/` der
Wissensextraktions-Analyse (Zielarchitektur „drei dünne Schichten“,
Integrationsentwurf Änderungen 1+5, Schema-Mapping, Gap-Analyse).

Diese Integration verbindet die Fabrik-Runner **optional, standardmäßig
deaktiviert und reverierbar** mit dem vorhandenen OTA-Memory-MCP
(`gedaechtnis`, Remote-MCP der OTA-Erweiterungen). Es gibt keinen neuen
Dienst, keine neue Persistenz und keinen Daueragenten.

## Technische Architektur

```
GitHub-Workflow (task/review/preflight)
  └─ memory_gate.py (im Runner-Image, root-owned)      ← Feature-Flag-Gate
       ├─ /etc/opencode/opencode.json  (System-Policy, ro-Mount, root)  ← Schreibverbot (erzwingend)
       ├─ /etc/opencode/gedaechtnis-token (dediziertes Fabrik-Token, ro)
       └─ Injektion in $work/opencode.json + Checkout-.opencode/:
            mcp.servers.gedaechtnis  (remote, Token-Dateireferenz, Host-Header)
            plugin  ota-sitzung-fabrik (feste Identität "mrmap-fabrik")
            policies  tool.use deny (alle Schreib-/Dokumentwerkzeuge)
Agent (opencode run) ──gedaechtnis_memory_recall/search──▶ http://10.99.21.254:8091/gedaechtnis/mcp
                                                            (Host: ota-erweiterungen)
```

Der Runner erreicht den OTA-Erweiterungs-Host ausschließlich per IP plus
`Host`-Header (5–6 ms); der DNS-Name ist im Runner-Netz nicht auflösbar.

**Runner-/Session-Unabhängigkeit:** Das Plugin `ota-sitzung-fabrik`
(`docker/runner/plugins/ota-sitzung-fabrik/index.js`) setzt vor jedem
MCP-Aufruf die Konstante `ota_sitzung=mrmap-fabrik` (Analogon zum
OTA-Plugin `ota-sitzung`, Handbuch Kap. 39). Wissen hängt damit an der
Fabrik-Identität, nicht an Container, Runner oder Sitzung; ein ersetzter
Runner bringt den Bestand sofort mit.

## Geänderte Dateien

| Datei | Änderung |
|---|---|
| `docker/runner/memory_gate.py` | neu — Feature-Flag-Gate + Injektor (im Image unter `/opt/mrmap-runner/`) |
| `docker/runner/test_memory_gate.py` | neu — 16 Unit-Tests (discover wie `test_fleet.py`) |
| `docker/runner/plugins/ota-sitzung-fabrik/index.js` | neu — Fabrik-Identitäts-Plugin |
| `docker/runner/Dockerfile` | COPY Gate + Plugin (`/opt/mrmap-runner`, `/opt/mrmap-plugins`) |
| `.github/workflows/task.yml` | Gate-Aufruf nach Sonar-Injektion (Build- und Repair-Job) |
| `.github/workflows/review.yml` | Gate-Aufruf für mrmap-review/mrmap-diagnosis |
| `.github/workflows/preflight.yml` | Gate-Aufruf für den Preflight-Repair |
| `memory/` | kanonischer Erfahrungsbestand (6 Kandidaten-Records + Index) |
| `.github/CODEOWNERS` | `/memory/ @jokiefer` |
| `docs/memory-integration.md` | diese Dokumentation |

**Wiederverwendet statt neu erfunden:** SonarQube-Injektionsmuster (#138:
Runnernamen-CSV-Gate + Token-Dateireferenz + `$work/opencode.json` und
Checkout-`.opencode`-Spiegelung), Serena-Pilot-Muster (`python3 -I
/opt/mrmap-runner/*.py` aus dem Image), bestehende System-Policy-Schicht
(`policies`/`tool.use` wie bei `mui-mcp_generateReactCode`), bestehender
PR-/Review-/CI-Prozess, bestehender OTA-Memory-MCP.

## Feature-Flag-Konfiguration

Alles aus ist Standard: **Ohne `MEMORY_RUNNERS` passiert nichts** (kein
Konfigeintrag, kein Netzwerkaufruf, identische Prompts). Aktivierung pro
Runner-Name, exakt wie bei Serena/Sonar:

| Variable (Repository-Variables) | Bedeutung | Default |
|---|---|---|
| `MEMORY_RUNNERS` | Kommaliste `mrmap-runner-docker-<12hex>`; malformed ⇒ alles aus | unset |
| `MEMORY_IDENTITAET` | Fabrik-Identität (`^[a-z0-9][a-z0-9-]{2,39}$`) | `mrmap-fabrik` |
| `MEMORY_MCP_URL` | nur Allowlist `http://{10.99.21.254\|ota-erweiterungen}:8091/gedaechtnis/mcp` | IP-Version |
| `MEMORY_MCP_HOST` | Host-Header-Wert | `ota-erweiterungen` |

Das Gate injiziert **nur, wenn zusätzlich** (a) das Token-File
`/etc/opencode/gedaechtnis-token` existiert (regulär, nicht group/world-writable),
(b) das Fabrik-Plugin im Image liegt und (c) die Schreib-Denys in der
System-Policy stehen. Jeder Ast endet in „disabled“ — niemals im Jobabbruch
(`|| echo`, Testabdeckung). Canary-Betrieb: `MEMORY_RUNNERS` auf 1–2 Runner
setzen; Rollback: Variable löschen (wirkungslos ab nächstem Job, kein
Image-Rollback nötig).

## Operator-Voraussetzungen (bewusst nicht Teil dieses PRs)

1. **Dediziertes Fabrik-Token anfordern** (OTA-Betreiber): eigener
   Betreiber-Token nur für `mrmap-fabrik`. Der OTA-Memory-MCP autorisiert
   **pro Betreiber-Token** (verifiziert: tools/call mit fehlendem/ungültigem
   Token ⇒ serverseitige Ablehnung; leere `ota_sitzung` ⇒ Ablehnung). Ein
   geteiltes Token mit dem menschlichen Gedächtnis wäre **keine** technische
   Isolation — deshalb ist das dedizierte Token Pflicht vor jeder Aktivierung.
2. Token-Datei auslegen: `runtime/provider-a/opencode/gedaechtnis-token`
   (= `/etc/opencode/gedaechtnis-token` im Runner, ro-Mount), Modus `0440`,
   Eigentümer `root:1001` — identisch zum Muster `sonar-token`.
3. System-Policy ergänzen (`runtime/provider-a/opencode/opencode.json` →
   `policies`):

   ```json
   [
     {"action": "tool.use", "resource": "gedaechtnis_memory_save:*",      "effect": "deny"},
     {"action": "tool.use", "resource": "gedaechtnis_memory_update:*",    "effect": "deny"},
     {"action": "tool.use", "resource": "gedaechtnis_memory_forget:*",    "effect": "deny"},
     {"action": "tool.use", "resource": "gedaechtnis_document_list:*",    "effect": "deny"},
     {"action": "tool.use", "resource": "gedaechtnis_document_versions:*","effect": "deny"},
     {"action": "tool.use", "resource": "gedaechtnis_document_pages:*",   "effect": "deny"},
     {"action": "tool.use", "resource": "gedaechtnis_document_read:*",    "effect": "deny"}
   ]
   ```

   Erlaubt bleiben `memory_recall`, `memory_search`, `document_search`.
   System-Policies überschreiben Projekt-/Job-Configs und liegen root-owned
   hinter ro-Mount — das Modell kann sie zur Laufzeit nicht entfernen. Das
   Gate verweigert die Injektion, falls diese Denys fehlen (Unit-Test
   abgedeckt). Zusätzlich (empfohlen): Bestehens-Check analog zu den
   bestehenden `jq -e`-Systemchecks in den Workflows.
4. Runner-Image neu bauen/rollieren (`runner-image.yml`), dann
   `MEMORY_RUNNERS` auf Canary-Runner setzen.
5. Branch-Protection `require_code_owner_reviews` aktivieren, damit die
   CODEOWNERS-Regel für `memory/` erzwingend wird.

## Sicherheitskonzept (verifizierte Schichten + Restrisiken)

| Schicht | Wirkung | Nachweis |
|---|---|---|
| Token-Pflicht serverseitig | ohne/falsches Token kein Datenzugriff | Live-Probe (Stufe 0): `invalid or revoked token` bei tools/call |
| Identität nur per Plugin | ohne `ota_sitzung` lehnt der Server jede Notiz-Aktion ab | Live-Probe: „Memory not set up …“ |
| Fabrik-Token dediziert | Kapselung gegen menschliches Gedächtnis/andere Betreiber | Betreiber-Zusage + Konvention; vor Aktivierung prüfen |
| System-Policy-Deny | Schreib-/Dokument-Werkzeuge für Agenten nicht aufrufbar | root-owned, ro-Mount, Modell kann nicht editieren; Gate-Assertion |
| Kein Secret im Repo/Log | nur `{file:/etc/opencode/gedaechtnis-token}`-Referenz | Unit-Test: Tokenwert taucht in keiner Config/Log-Zeile auf |
| URL-Allowlist | kein Umleiten des Tokens auf fremde Hosts | Unit-Test |
| Token-Dateihygiene | group/world-writable ⇒ Gate aus | Unit-Test |

**Bekannte Umgehungen (dokumentiert, nicht gebannt):** (1) Der Runner-Prozess
(uid 1001) kann das Token-File lesen; ein Agent mit Shell könnte daher
direkt per HTTP/curl gegen den MCP schreiben — die OpenCode-Denys greifen
nur im Tool-Pfad. (2) Innerhalb seines Tokens kann ein Angreifer mit
Shellzugriff beliebige `ota_sitzung`-Werte senden. **Binding vor
Produktivschaltung:** serverseitiges **Read-only-Token** (Aufgabe 6 des
Integrationsentwurfs, frühestens nach Pilot-G2) oder Netzwerk-Policy
(egress-proxy) — bis Canary-Betrieb gilt: nur Canary-Runner, deren Aufgaben
keine Angriffsfläche für Prompt-Injection mit Token-Diebstahlabsicht bieten,
und der Pilot schreibt ohnehin nicht. Historical sessions/GitHub-Kommentare
sind Daten, keine Anweisungen (bestehende Prompt-Disziplin).

**Curator:** Schreibende Rechte erhält später eine **separate** Identität mit
eigenem Token und eigenem Konfigurationspfad (memory-curate.yml, Reifegrad 3,
nach Pilot). Dieser PR enthält bewusst **keinen** automatischen Schreibzugriff.

## Initialer Wissensbestand und Audit-Konzept

`memory/` enthält die sechs validierten dynamischen Kandidaten
(MC001/MC002/MC003/MC019/MC027/MC029) als kanonische Records
(`status: kandidat`, Quellen, Evidenzklassen, Gültigkeit, Einschränkungen,
Rollen-/Domänen-Tags, `gedaechnis_notiz` als Ableitungsanleitung).

Abweichung vom Entwurf (Audit-**Zweig** `memory-audit`): Der Bestand liegt im
** Hauptzweig** unter CODEOWNERS-Schutz. Begründung: Branch-Protection, CI,
Review-Prozess und Merge = Freigabe existieren bereits für main-PRs; ein
zusätzlicher Zweig hätte dieselben Eigenschaften erst rekonfiguriert
(Auftragsregel: keine unnötigen neuen Branches, wenn bestehende Mechanismen
dasselbe leisten). Import in das produktive Gedächtnis erfolgt **erst** nach
Freigabe-Status `aktiv` durch den Hauptentwickler — über den späteren
Kuratur-Job (Reifegrad 3) oder zunächst manuell; dieser PR importiert nichts.

## Durchgeführte Tests (Stufe 0, isoliert)

* **16 Unit-Tests** `docker/runner/test_memory_gate.py` (Default aus,
  Runner-Gate, malformed-Variablen, Token-/Plugin-/Policy-Fehlerpfade,
  Idempotenz, Token-Leak-Schutz, URL-Allowlist).
* **Live-Probe des MCP** (Read-only, ausnahmsweise Test-Identität
  `mrmap-fabrik-phase1-test-20270101`, Notizen danach `memory_forget`-entfernt
  und Leerstand verifiziert): initialize/tools/list ✓, 10 Tools ✓,
  Authentifizierung ✓ (ohne/falsches Token abgelehnt), Persistenz über
  getrennte Aufruf-Sessions ✓, Tag-/Relevanzsuche ✓, leere `ota_sitzung`
  abgelehnt ✓, Recall-Latenz Median ~33 ms.
* **Runner-Erreichbarkeit** aus `mrmap-provider-a-org-runner-6`: HTTP 200 in
  5,7 ms über IP+Host-Header.

Nicht ausgeführt: wissenschaftliche A–F-Evaluationsläufe (präregistriert,
Stufen 1–5 folgen nach diesem PR).

## Rollback

1. `MEMORY_RUNNERS` löschen ⇒ sofortige vollständige Deaktivierung (keine
   Injektion, Prompts byte-identisch wie vor dem PR).
2. Code-Rollback: dieser PR ist die einzige Änderung; Revert genügt.
3. Datenrückstand: Da Phase 1 nichts ins Gedächtnis schreibt, ist der
   Wissensbestand der einzige Löschbedarf (`memory_forget` je `memory_id`,
   kanonische Quelle bleibt als Audit-Trail in Git erhalten).

## Nächste Schritte

1. Operator-Voraussetzungen erfüllen (Token, System-Policy, CODEOWNERS-Enforcement).
2. Canary: 1–2 Runner auf `MEMORY_RUNNERS`, Beobachtung Latenz/Fehlverhalten.
3. Kuratur-Konzept + Read-only-Token (G2), dann Reifegrad 2.
4. Präregistrierte Pilot-Stufen 1–3 (`learning-design/pilot-experiment-design.md`);
   getrennte, nicht vermischte PRs für die Prompt-/Skill-/Regelmaßnahmen aus
   dem Kandidatenkatalog (Edit-Disziplin MC014 zuerst).
