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
| `docker/runner/memory_gate.py` | neu — Feature-Flag-Gate + Injektor, alles-oder-nichts (im Image unter `/opt/mrmap-runner/`) |
| `docker/runner/test_memory_gate.py` | neu — 20 Unit-Tests inkl. Atomicität und Publish-Ausschluss (discover wie `test_fleet.py`) |
| `docker/runner/test_memory_governance.py` | neu — Regressionstests: Variablen-Weitergabe je Gate-Job + Record-/Index-Invarianten |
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

Alle vier Variablen werden in den Workflows exakt nach dem `SONAR_RUNNERS`-
Muster (`${{ vars.X }}` im `env:`-Block) an jeden Job übergeben, der das Gate
ausführt: `task.yml` (Build- und Repair-Job), `review.yml` (Review-Job),
`preflight.yml` (Repair-Schritt). Ein Regressionstest
(`test_memory_governance.py`) prüft die Weitergabe strukturell für jeden
Gate-Job.

Das Gate injiziert **nur, wenn zusätzlich** (a) das Token-File
`/etc/opencode/gedaechtnis-token` existiert (regulär, nicht group/world-writable),
(b) das Fabrik-Plugin im Image liegt und (c) die Schreib-Denys in der
System-Policy stehen. Jeder Ast endet in „disabled“ — niemals im Jobabbruch
(`|| echo`, Testabdeckung). Canary-Betrieb: `MEMORY_RUNNERS` auf 1–2 Runner
setzen; Rollback: Variable löschen (wirkungslos ab nächstem Job, kein
Image-Rollback nötig).

## Status nach Betreiberlieferung (01.01.2027)

Der OTA-Betreiber hat das Fabrik-Dienstkonto bereitgestellt: eigenes
Gedächtnis + eigene Dokumentenbibliothek, getrennt vom persönlichen
Gedächtnis (serverseitig durch Row Level Security je Konto), und **zwei
Schlüssel**: einen **serverseitig schreibgeschützten** Runner-Schlüssel und
einen Lese-/Schreib-Schlüssel ausschließlich für den späteren Kuratur-Job.
Verifiziert am 01.01.2027 (Test-Identitäten, folgenlos gelöscht):

- Schreibversuch mit dem Read-only-Schlüssel ⇒ serverseitig abgelehnt
  („This key is read-only. Saving, changing and deleting notes is not
  allowed.“) — **der zuvor verpflichtende Aktivierungsblocker
  (serverseitiger Schreibschutz) ist damit erfüllt**; der Token-Lese-/curl-
  Bypass läuft ins Leere.
- Konto-Trennung: persönlicher Schlüssel sieht das Fabrik-Bucket nicht,
  Fabrik-Schlüssel sieht frühere persönliche Probe-Buckets nicht.
- Beide Schlüssel teilen dasselbe Fabrik-Konto (Notiz mit Schreib-Schlüssel
  ⇒ mit Lese-Schlüssel sichtbar) — Kuratur schreibt, Runner lesen.
- Runner (uid 1001) liest `/etc/opencode/gedaechtnis-token` (50 Bytes) und
  erreicht den MCP (HTTP 200); Recall-Latenz ~28–37 ms.
- Schlüssel sind stabil über Anhalten/Fortsetzen des Arbeitsplatzes (Zusage
  Betreiber) — das Rotationsproblem aus dem Entwurf entfällt.
- **Offen beim Betreiber:** für das Dienstkonto ist noch kein Dokument
  freigegeben („No documents are shared with this session.“) — nötig erst,
  wenn `document_search` für die Rollen scharf geschaltet wird.

Der **Lese-/Schreib-Schlüssel liegt bewusst nicht auf dem Runner-Host in
einem Runner-pfad** (nur `~/geheim/fabrik-schreiben`, 0600, Besitzer ota —
außerhalb aller Runner-Mounts); er gehört ausschließlich in den
Kuratur-Job (Reifegrad 3, Workflow `memory-curate.yml`, Server-Limit 60 Schreibvorgänge
pro Minute). Auf dem Runner liegt **nur** der Read-only-Schlüssel
(`runtime/provider-a/opencode/gedaechtnis-token`, `0440 root:1001`).

### Einzelnes Gedächtnis je Dienstkonto (Betreiber-Hinweis 01.01.2027)

Betreiber-Anfrage und eigene Nachprüfung: **Ein Dienstkonto hat genau ein
Gedächtnis; der Bucket-Name (`ota_sitzung`) wird serverseitig ignoriert.**
Verifikation mit dem Fabrik-Schlüssel: in Bucket A gespeicherte Notiz war
mit Bucket B **und** mit leerer `ota_sitzung` identisch sichtbar
(Testnotiz danach folgenlos entfernt). Die in Phase 1 dokumentierte
„Bucket-Trennung bei gleichem Token“ galt daher nur für das persönliche
Testkonto — für das Dienstkonto existiert diese Trennstufe **nicht**.

Konsequenzen für das Design:

* Kein Rollen-/Repo-Schnitt über Bucket-Namen möglich; die feste
  Plugin-Identität `mrmap-fabrik` ist nur Konvention (Layout-Stabilität,
  keine Sicherheitsgrenze).
* **Kuratur ist die einzige Isolationsstufe**: Trennung von Rollen-/Repo-
  Wissen muss der Kuratur-Job über Notiz-Inhalt und Tags leisten
  (`memory_recall` ist semantisch, Mischtreffer möglich).
* **Entscheidung Pilot:** ein gemeinsames Konto. Begründung: Runner sind
  read-only, alle Schreibpfade laufen über den menschenüberwachten
  Kuratur-Job, und Phase-1-Kandidaten stammen ausschließlich aus dem
  MrMap-Kontext. **Auslöser für ein zweites Konto** (Betreiber hätte
  dafür weitere Dienstkonten in Aussicht gestellt): (a) dieselben Runner
  bedienen ein zweites, inhaltlich getrenntes Projekt, oder (b) im Pilot
  werden cross-Kontaminationen (Regel aus falschem Repo/Kontext wird
  abgerufen und befolgt) beobachtet. Da das Fabrik-Gedächtnis beim
  Start leer ist, wäre ein Wechsel vor dem ersten Kuraturlauf kostenlos.

Die gemeinsame Dokumentenbibliothek wird über die Oberfläche
(opencode-erinnerungen → Dokumente → mrmap-fabrik → „Pflegen“) befüllt;
das Dienstkonto liest sie automatisch mit. Solange sie leer ist, meldet
`document_list` „No documents are shared with this session“ — das ist der
erwartete Anfangszustand, kein Fehler.

## Operator-Voraussetzungen (bewusst nicht Teil dieses PRs)

> Stand 01.01.2027: Punkte 1–5 sind **erledigt**: 1 und 2 siehe oberen
> Status-Abschnitt; 3 (System-Policy-Denys) als root/ro auf dem Provider-Host
> installiert; 4 (Image-Rollout + Canary-`MEMORY_RUNNERS`) via CI-Publish auf
> den `main`-Digest, Fleet recreiert, Variable auf zwei Canary-Runner gesetzt;
> 5 (`require_code_owner_reviews`) per `gh api` auf `true` gesetzt (Verifikations-
> diff: dieses eine Feld geändert, übrige Regeln inkl. Bypass bitgleich).
> Verbleibend beim Betreiber: Fabrik-Dokumente fürs Dienstkonto freigeben.

1. **Dediziertes Fabrik-Token beschaffen** (OTA-Plattform, nicht selbst
   erzeugbar): Das Gedächtnis ist eine OTA-Erweiterung (Handbuch Kap. 39,
   `bmetallica/plugin_ota-opencode`); Tokens werden **von OTA signiert und
   je Arbeitsplatz vergeben** (`zugang.py` prüft OTAs Signaturen) — es gibt
   keinen selbst ausstellbaren Service-Token. Praktischer Weg: dediziertes
   OTA-Konto „mrmap-fabrik“ anlegen, die Gedächtnis-Erweiterung für seine
   Gruppe einschalten (Einstellungen → Erweiterungen) und das diesem
   Arbeitsplatz ausgehändigte Token als Fabrik-Token auslegen. Achtung
   Lebenszyklus: „Anhalten widerruft, Fortsetzen gibt neues Token“ — der
   Rollout muss die Datei dann nachziehen (z. B. Root-Arbeitsplatz-Skript).
   Der OTA-Memory-MCP autorisiert **pro Token** (verifiziert: tools/call mit
   fehlendem/ungültigem Token ⇒ serverseitige Ablehnung; leere `ota_sitzung`
   ⇒ Ablehnung beim persönlichen Testkonto — beim Dienstkonto wird
   `ota_sitzung` ignoriert, siehe „Einzelnes Gedächtnis“). Ein geteiltes
   Token mit dem menschlichen Gedächtnis wäre
   **keine** technische Isolation — deshalb ist das dedizierte Token Pflicht
   vor jeder Aktivierung.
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
   CODEOWNERS-Regel für `memory/` **erzwingend** wird. **Erledigt 01.01.2027:**
   per `gh api -X PUT .../branches/main/protection` auf `true` gesetzt;
   Gegengeprüft mit Diff gegen die Vorher-Konfiguration — einziges geändertes
   Feld, alle übrigen (Status-Checks, `enforce_admins`,
   `bypass_pull_request_allowances` für `@jokiefer`, Beschränkungen) bitgleich
   erhalten. **Falle:** Das `PUT` ersetzt die gesamte Regel — ein Payload ohne
   `bypass_pull_request_allowances` löscht den Bypass stillschweigend; bei
   `enforce_admins: true` wäre der Hauptentwickler danach nicht mehr in der
   Lage, eigene `memory/`-PRs zu mergen (Selbst-Freigabe verbietet GitHub).
   Deshalb immer zuerst `gh api .../branches/main/protection` lesen und den
   Payload **aus diesem IST-Zustand** ableiten, nicht aus diesem Beispiel:

   ```bash
   # 1) IST-Zustand holen, 2) nur require_code_owner_reviews auf true setzen
   #    (alle anderen Felder unverändert übernehmen, inkl. Bypass-Listen),
   #    3) PUT, 4) Diff gegen den gespeicherten Vorher-Stand pruefen.
   gh api /repos/mrmap-community/mrmap-agent/branches/main/protection > vor.json
   # ... payload.json aus vor.json ableiten, dann:
   gh api -X PUT /repos/mrmap-community/mrmap-agent/branches/main/protection \
     --input payload.json
   ```

   Damit ist die CODEOWNERS-Freigabe technischer Zwang: jede PR, die `memory/`
   (Records, `index.json`) oder `.github/CODEOWNERS` selbst ändert, braucht die
   Freigabe von `@jokiefer` — sofern nicht ausdrücklich als Bypass hinterlegt.
   Die eigentliche technische Bremse in Phase 1 bleibt zusätzlich, dass dieser
   PR **keinen** automatischen Import-Mechanismus enthält: Records starten bei
   `status: kandidat`, und ohne Merge durch `@jokiefer` (und ohne späteren
   Kuratur-Job) gelangt kein Eintrag in ein produktives Gedächtnis.

## Sicherheitskonzept (verifizierte Schichten + Restrisiken)

| Schicht | Wirkung | Nachweis |
|---|---|---|
| Token-Pflicht serverseitig | ohne/falsches Token kein Datenzugriff | Live-Probe (Stufe 0): `invalid or revoked token` bei tools/call |
| Identität nur per Plugin | Konvention: das Plugin setzt fest `ota_sitzung=mrmap-fabrik`; **der Server erzwingt sie beim Dienstkonto nicht** — Buckets werden dort ignoriert (siehe „Einzelnes Gedächtnis“ unten), echte Grenze ist das Token pro Konto | Live-Probe 01.01.2027: Notiz in Bucket A ⇒ mit Bucket B und leerer `ota_sitzung` gleichfalls sichtbar; Konto-Trennung (RLS) bleibt bestehen |
| Fabrik-Token dediziert | Kapselung gegen menschliches Gedächtnis/andere Betreiber | **verifiziert 01.01.2027:** persönlicher Schlüssel sieht Fabrik-Buckets nicht und umgekehrt (RLS je Konto) |
| **Read-only serverseitig erzwungen** | selbst ein vom Runner gestohlener Runner-Schlüssel kann nicht schreiben | **verifiziert 01.01.2027:** `memory_save` mit Read-only-Schlüssel ⇒ „This key is read-only. …“ |
| System-Policy-Deny | Schreib-/Dokument-Werkzeuge für Agenten nicht aufrufbar | root-owned, ro-Mount, Modell kann nicht editieren; Gate-Assertion |
| Kein Secret im Repo/Log | nur `{file:/etc/opencode/gedaechtnis-token}`-Referenz | Unit-Test: Tokenwert taucht in keiner Config/Log-Zeile auf |
| URL-Allowlist | kein Umleiten des Tokens auf fremde Hosts | Unit-Test |
| Token-Dateihygiene | group/world-writable ⇒ Gate aus | Unit-Test |

**Restrisiken nach Betreiberlieferung (01.01.2027):** Der früher
verpflichtende Blocker „serverseitig schreibgeschütztes Fabrik-Token“ ist
**erfüllt** — der auf dem Runner liegende Schlüssel ist read-only, ein
Token-Lese-/curl-Bypass kann das Fabrik-Gedächtnis nicht mehr verändern
(Verifikation siehe Status-Abschnitt oben). Verbleibend, aber bewusst
akzeptiert: (1) Der Read-only-Schlüssel offenbart **das gesamte Fabrik-
Gedächtnis** — das Dienstkonto unterhält genau ein Gedächtnis, `ota_sitzung`
wird serverseitig ignoriert (Verifikation unten); ein Angreifer mit Shell auf
einem aktiven Canary-Runner liest also alles, was die Kuratur je eingetragen
hat (kein Schreibpfad, kein Zugang zu anderen Konten); der Runner hält zudem
nur Fabrik-Wissen ohne Verschlusssachen. (2) Das Lösch-/Änderungsrisiko liegt
allein beim Kuratur-Schlüssel — er liegt außerhalb aller Runner-Mounts
(`~/geheim/fabrik-schreiben`, 0600) und wird erst mit dem Kuratur-Job
scharf. Deshalb bleibt `MEMORY_RUNNERS` bis Merge + Image-Rollout +
System-Policy unset (Standardzustand dieses PRs); Canary nur auf 1–2
Runner.

**Curator (Reifegrad 3, gebaut 01.01.2027):** Der Schreibpfad ist der
Workflow `memory-curate.yml` mit `automation/curate_memory.py`: Er läuft
ausschließlich auf dem dedizierten Wartungs-Runner (`grounded-maintenance`),
hält den Lese-/Schreib-Schlüssel als Repo-Secret `OTA_FABRIK_WRITE_TOKEN`
(erreicht nie einen Agent-Runner und kein Repository) und übernimmt nur
Records mit `status: aktiv` und abgelaufener `available_at`
(Future-Data-Guard). Notizen tragen den Marker `MC### sync <hash8>` für
idempotenten Upsert; retired-Records entfernen ihre Notiz; das Serverlimit
(60 Schreibvorgänge/Minute) wird mit Mindestabstand eingehalten; jeder
Fehler bricht fail-closed ab, ohne das Gedächtnis zu verändern.
Ausgelöst durch Push auf `main` bei `memory/**` (Kuratur nach Merge) oder
manuell mit `dry_run`. Die Freigabe eines Records bleibt beim Menschen:
`kandidat → aktiv` ist nur per PR-Merge durch `@jokiefer` wirksam
(CODEOWNERS `memory/`, jetzt technisch erzwungen).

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

* **40 Unit-Tests** in `docker/runner` (`python3 -m unittest discover -s
  docker/runner -p 'test_*.py'`, Discover-Pfad von `runner-image.yml`),
  davon 20 Gate-Tests (`test_memory_gate.py`: Default aus, Runner-Gate,
  malformed-Variablen, Token-/Plugin-/Policy-Fehlerpfade, Idempotenz,
  Token-Leak-Schutz, URL-Allowlist, **Alles-oder-nichts-Injektion** —
  ungültige Repo-Ebene verhindert **jeden** Schreibvorgang, Schreibfehler in
  der letzten Ebene stellt alle früheren Zustände wieder her und entfernt
  Temp-Dateien — sowie **Publish-Ausschluss**: nach Gate-Lauf bleibt
  `.opencode/opencode.json` bei `git add -A` ungestaged, `info/exclude`
  idempotent) und 5 Governance-Tests (`test_memory_governance.py`:
  Variablen-Weitergabe `${{ vars.X }}` in jedem Gate-Job von `task.yml`,
  `review.yml`, `preflight.yml`; Pflichtfelder/Enum-Werte/Datumsordnung der
  Records; Deckung Index ↔ Records; Tag-Konsistenz der abgeleiteten Notiz).
* **Live-Probe des MCP** (Read-only, ausnahmsweise Test-Identitäten
  `mrmap-fabrik-phase1-*`, Notizen danach `memory_forget`-entfernt und
  Leerstand verifiziert): initialize/tools/list ✓, 10 Tools ✓,
  Authentifizierung ✓ (ohne/falsches Token abgelehnt), Persistenz über
  getrennte Aufruf-Sessions ✓, Tag-/Relevanzsuche ✓, leere `ota_sitzung`
  abgelehnt ✓, Recall-Latenz Median ~33 ms.
* **Isolation gegenüber anderen OTA-Wissensbeständen** (Phase-1-Stand,
  **persönliches Betreiber-Token**, getrennte Bucket-Identitäten): Notiz in
  Identität A bei identischem Query in Identität B **nicht** sichtbar; B
  bleibt leer; Testnotizen gelöscht und Leerstand verifiziert. **Für das
  Dienstkonto 01.01.2027 widerlegt** — dort ignoriert der Server den
  Bucket-Namen (siehe „Einzelnes Gedächtnis je Dienstkonto“); innerhalb des
  Fabrik-Kontos trennt also **nichts** außer der Kuraturdisziplin, gegen
  Token-Diebstahl helfen Konto-RLS + Read-only-Schlüssel — deshalb
  dediziertes Fabrik-Token + Read-only-Token als Aktivierungs-blocker
  (siehe Sicherheitskonzept).
* **Runner-Erreichbarkeit** aus `mrmap-provider-a-org-runner-6`: HTTP 200 in
  5,7 ms über IP+Host-Header.
* **Gate-Laufzeittest im Runner-Container** (simulierte Provisionierung,
  kein produktiver Schreibzugriff): korrekte Injektion beider Config-Ebenen,
  keine Temp-Reste.
* **Nicht erreichbarer Memory-MCP:** `opencode run` mit Dead-Port-Konfigu-
  ration endet erfolgreich (Exit 0 in 6 s) — deaktivierter/ausgefallener MCP
  blockiert den Entwicklungsprozess nicht.

Nicht ausgeführt: wissenschaftliche A–F-Evaluationsläufe (präregistriert,
Stufen 1–5 folgen nach diesem PR).

## Abschließende Überarbeitung (Review-Runde, 01.01.2027)

Zehn Feststellungen der Durchsicht wurden vor dem Merge behoben:

| # | Feststellung | Behebung |
|---|---|---|
| 1 | `MEMORY_*`-Variablen fehlten in den Workflow-`env`-Blöcken | Alle vier Variablen nach `SONAR_RUNNERS`-Muster ergänzt: `task.yml` (Build- **und** Repair-Job), `review.yml` (Job-`env`), `preflight.yml` (Repair-Schritt); Strukturtest prüft jeden Gate-Job |
| 2 | Gate konnte bei Fehlern teilaktiviert enden | `memory_gate.py` neu: **Entscheidungsphase liest und validiert alle Ebenen, bevor die erste Datei geschrieben wird** (Arbeits-, Repo-JSON, `info/exclude`-Vorprüfung); Schreibphase mit Temp+`fsync`+`os.replace` und **vollständigem Rollback** bei jedem Fehler; Nicht-Git-Verzeichnisse injizieren ohne Exclude (kein Publish-Diff möglich) |
| 3 | Regressionstests für Variablenweitergabe und Teil-/Fehlinjektionen | `test_memory_governance.py` (Weitergabe je Gate-Job, PyYAML-freier Fallback) + neue Gate-Tests: ungültige Repo-Config ⇒ **kein** Write; Write-Failure ⇒ Restore + keine Temp-Datei; Nicht-Git-Verzeichnis ⇒ Injektion ohne Exclude |
| 4 | Checkout-Ebene konnte in Publish-Patches gelangen | Gate schreibt die Zeile `/.opencode/opencode.json` in `info/exclude` der **Git-Common-Dir** (dasselbe Muster wie `serena_pilot.exclude_from_publish`, funktioniert auch in verlinkten Worktrees); Regressionstest: `git add -A` staged die Datei nicht, Exclude idempotent. Wirkt in Build, Repair, Review und Preflight (gleicher Gate-Aufruf mit `--repo`). Zusätzliche Absicherung: `mrmap`-`.gitignore` ignoriert `/.opencode/*` ohnehin (nur Skills ausgenommen) |
| 5 | Client-Policies sind keine Sicherheitsgrenze; serverseitiges Read-only-Token klären | Betreiber-Anfrage dokumentiert; serverseitig derzeit **nicht nachweisbar verfügbar** (keine Admin-/Health-Endpunkte, keine geteilte Doku) ⇒ als **verpflichtender Aktivierungsblocker** formuliert; kein Ersatzdienst gebaut |
| 6 | Isolation gegen andere OTA-Wissensbestände prüfen | Live-Probe: invalidiertes/fehlendes Token ⇒ serverseitige Ablehnung aller `tools/call` (gilt auch fürs Dienstkonto). Die Phase-1-Behauptung „Bucket-Trennung bei gleichem Token“ galt nur für das **persönliche Testkonto** und ist fürs Dienstkonto widerlegt: `ota_sitzung` wird ignoriert, das Dienstkonto hat genau **ein** Gedächtnis (Nachweis + Konsequenzen im Abschnitt „Einzelnes Gedächtnis je Dienstkonto“). Verbleibende Lücke (Token-Lesebarkeit im Runner) ist als Blocker #5 zugeordnet |
| 7 | CODEOWNERS-Enforcement für `memory/` sichern | **Erledigt 01.01.2027:** `require_code_owner_reviews` auf `main` per `gh api -X PUT` auf `true` gesetzt (Einzel-Feld-Diff gegen Vorher-Zustand, Bypass für `@jokiefer` erhalten — Vorgehen und PUT-Falle im Abschnitt Operator-Voraussetzungen, Punkt 5); zusätzliche Bremse: kein automatischer Import-Mechanismus, alles startet als `status: kandidat` |
| 8 | Alle relevanten Tests erneut ausführen | 40/40 `docker/runner` grün; `automation`-Suite 488 Tests (ein Test braucht `node` auf dem Host — CI-Umgebung bringt es mit, Datei unverändert); YAML/JSON aller geänderten Dateien valide |
| 9 | Nur bestehenden PR aktualisieren | Diese Commits gehen auf denselben Branch `feat/ota-memory-integration` (PR #143), kein zweiter PR |
| 10 | Dokumentieren | Dieser Abschnitt + aktualisierte Test-/Sicherheits-/Operator-Abschnitte |

## Rollback

1. `MEMORY_RUNNERS` löschen ⇒ sofortige vollständige Deaktivierung (keine
   Injektion, Prompts byte-identisch wie vor dem PR).
2. Code-Rollback: dieser PR ist die einzige Änderung; Revert genügt.
3. Datenrückstand: Da Phase 1 nichts ins Gedächtnis schreibt, ist der
   Wissensbestand der einzige Löschbedarf (`memory_forget` je `memory_id`,
   kanonische Quelle bleibt als Audit-Trail in Git erhalten).

## Nächste Schritte

1. **Aktivierung abgeschlossen (01.01.2027):** System-Policy-Denys sind
   root-owned/ro installiert (Punkt 3), PR #143 ist gemergt, das Runner-Image
   ist auf den `main`-Digest gerollt und `MEMORY_RUNNERS` läuft als Canary auf
   zwei Runnern (Beobachtung: Gate-Logzeile, Latenz ~30 ms, Fehlverhalten).
   **Achtung:** Runner-Namen ändern sich bei jeder Container-Recreation —
   `MEMORY_RUNNERS` nach jedem Rollout auf die neuen Namen nachziehen, sonst
   bleibt die Injektion harmlos deaktiviert.
2. **Kuratur scharf (01.01.2027):** Die sechs Phase-1-Records sind per
   Freigabe-PR auf `aktiv` gehoben und kuratiert (manueller Erstanlauf vom
   Host; Runner-Sicht und Idempotenz verifiziert: 6 Marker, Zweitanlauf
   `unveraendert=6`). **Störung behoben (01.01.2027):** Der Wartungs-Runner
   `grounded-maintenance-host` nahm keine Jobs mehr an; die Ursache war die
   **org-weite Registrierung** — org-Runner empfingen in dieser Umgebung
   keine Broker-Nachrichten mehr (Fleet-Runner sind repo-weit registriert
   und waren nie betroffen). Reparatur: Container und Volume frisch
   aufgesetzt und Runner **repo-weit** (für `mrmap-agent`) neu registriert;
   der Kuratur-Job läuft seitdem wieder automatisch (verifiziert:
   `unveraendert=6`). Fällt die Jobsannahme jemals wieder aus, zuerst die
   Registrierung prüfen, nicht den Listener. Offen bleibt das
   Befüllen der Dokumentenbibliothek über die Pflege-Oberfläche
   (Kandidaten liegen unter `~/fabrik-dokumente/` bereit).
3. Präregistrierte Pilot-Stufen 1–3 (`learning-design/pilot-experiment-design.md`);
   getrennte, nicht vermischte PRs für die Prompt-/Skill-/Regelmaßnahmen aus
   dem Kandidatenkatalog (Edit-Disziplin MC014 zuerst).
