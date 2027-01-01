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
außerhalb aller Runner-Mounts); er gehört ausschließlich in den späteren
Kuratur-Job (Reifegrad 3, separate Identität, Server-Limit 60 Schreibvorgänge
pro Minute). Auf dem Runner liegt **nur** der Read-only-Schlüssel
(`runtime/provider-a/opencode/gedaechtnis-token`, `0440 root:1001`).

## Operator-Voraussetzungen (bewusst nicht Teil dieses PRs)

> Stand 01.01.2027: Punkte 1 und 2 sind **erledigt** (siehe oberen Status-
> Abschnitt). Offens sind noch: 3 (System-Policy, vor Aktivierung vom
> Betreiber/root anzuwenden), 4 (Image-Rollout + `MEMORY_RUNNERS`, erst nach
> Merge) und 5 (GitHub-Admin).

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
   ⇒ Ablehnung). Ein geteiltes Token mit dem menschlichen Gedächtnis wäre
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
   CODEOWNERS-Regel für `memory/` **erzwingend** wird. Geprüft: auf `main`
   ist die Regel vorgesehen (`/memory/ @jokiefer`), der Schutzschalter aber
   aktuell `false` (`gh api .../branches/main/protection` →
   `require_code_owner_reviews: false`) — ein PR, der nur `memory/`-Records
   ändert, könnte ohne Freigabe des Hauptentwicklers gemergt werden.
   Erforderliche Admin-Änderung (Betreiber/Hauptentwickler, nicht Teil
   dieses PRs):

   ```bash
   # vorher: gh api /repos/mrmap-community/mrmap-agent/branches/main/protection
   # Payload exakt an die bestehende Schutzkonfiguration anpassen, dann:
   gh api -X PATCH /repos/mrmap-community/mrmap-agent/branches/main/protection \
     --input - <<'JSON'
   { "required_status_checks": { "strict": true,
       "contexts": ["unittest", "dispatch-input-contract / task / input_contract",
                    "workflow-security"] },
     "required_pull_request_reviews": { "required_approving_review_count": 1,
       "require_code_owner_reviews": true },
     "enforce_admins": false, "restrictions": null }
   JSON
   ```

   Bis dahin ist die CODEOWNERS-Freigabe eine **Prozessregel ohne technischen
   Zwang**; die eigentliche technische Bremse in Phase 1 bleibt, dass dieser
   PR **keinen** automatischen Import-Mechanismus enthält: Records starten bei
   `status: kandidat`, und ohne Merge durch `@jokiefer` (und ohne späteren
   Kuratur-Job) gelangt kein Eintrag in ein produktives Gedächtnis.

## Sicherheitskonzept (verifizierte Schichten + Restrisiken)

| Schicht | Wirkung | Nachweis |
|---|---|---|
| Token-Pflicht serverseitig | ohne/falsches Token kein Datenzugriff | Live-Probe (Stufe 0): `invalid or revoked token` bei tools/call |
| Identität nur per Plugin | ohne `ota_sitzung` lehnt der Server jede Notiz-Aktion ab | Live-Probe: „Memory not set up …“ |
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
akzeptiert: (1) Ein Angreifer mit Shell auf einem aktiven Canary-Runner kann
mit dem Read-only-Schlüssel beliebige `ota_sitzung`-Werte **lesen** (kein
Schreibpfad, kein Zugang zu anderen Konten); der Runner hält zudem nur
Fabrik-Wissen ohne Verschlusssachen. (2) Das Lösch-/Änderungsrisiko liegt
allein beim Kuratur-Schlüssel — er liegt außerhalb aller Runner-Mounts
(`~/geheim/fabrik-schreiben`, 0600) und wird erst mit dem Kuratur-Job
scharf. Deshalb bleibt `MEMORY_RUNNERS` bis Merge + Image-Rollout +
System-Policy unset (Standardzustand dieses PRs); Canary nur auf 1–2
Runner.

**Curator:** Schreibende Rechte erhält später der **Kuratur-Job** mit dem
separaten Lese-/Schreib-Schlüssel des Dienstkontos (memory-curate.yml,
Reifegrad 3, nach Pilot; Server-Limit 60 Schreibvorgänge/Minute). Dieser
Schlüssel liegt auf keinem Runner und in keinem Repository. Dieser PR enthält
bewusst **keinen** automatischen Schreibzugriff.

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
* **Isolation gegenüber anderen OTA-Wissensbeständen** (gleiches Betreiber-
  Token, getrennte Bucket-Identitäten): Notiz in Identität A bei identischem
  Query in Identität B **nicht** sichtbar; B bleibt leer; Testnotizen
  gelöscht und Leerstand verifiziert. Innerhalb eines Tokens trennt also
  die Identität (Plugin-Konstante), nicht aber gegen Token-Diebstahl —
  deshalb dediziertes Fabrik-Token + Read-only-Token als Aktivierungs-
  blocker (siehe Sicherheitskonzept).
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
| 6 | Isolation gegen andere OTA-Wissensbestände prüfen | Live-Probe: invalidiertes/fehlendes Token ⇒ serverseitige Ablehnung aller `tools/call`; leere `ota_sitzung` ⇒ Ablehnung; **Bucket-Trennung bei gleichem Token nachgewiesen** (Notiz in A aus B unsichtbar, Testnotizen folgenlos entfernt). Verbleibende Lücke (Token-Lesebarkeit im Runner) ist als Blocker #5 zugeordnet |
| 7 | CODEOWNERS-Enforcement für `memory/` sichern | Geprüft: `require_code_owner_reviews` auf `main` ist `false` ⇒ dokumentierte Admin-Änderung inkl. `gh api -X PATCH …/branches/main/protection` (Payload im Abschnitt Operator-Voraussetzungen); technische Bremse bis dahin: kein automatischer Import-Mechanismus, alles startet als `status: kandidat` |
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

1. **Vor Aktivierung (Betreiber/root):** 7 `tool.use`-Denys in
   `runtime/provider-a/opencode/opencode.json` ergänzen und die Datei
   root-owned/ro auslegen (Snippet oben, Punkt 3); GitHub:
   `require_code_owner_reviews` aktivieren (Befehl oben, Punkt 5).
   (Fabrik-Konto, Read-only-Schlüssel und Token-Datei sind seit 01.01.2027
   erledigt.)
2. PR #143 mergen, Runner-Image neu bauen/rollieren (`runner-image.yml`),
   dann Canary: `MEMORY_RUNNERS` auf 1–2 Runner, Beobachtung Latenz
   (~30 ms verifiziert)/Fehlverhalten.
3. Kuratur-Konzept: memory-curate.yml mit dem Lese-/Schreib-Schlüssel
   (Reifegrad 3) — inkl. erster Befüllung des Fabrik-Gedächtnisses aus den
   auf `status: aktiv` gehobenen Records und Freigabe der Fabrik-Dokumente
   für `document_search` (bisher keine Dokumente freigegeben).
4. Präregistrierte Pilot-Stufen 1–3 (`learning-design/pilot-experiment-design.md`);
   getrennte, nicht vermischte PRs für die Prompt-/Skill-/Regelmaßnahmen aus
   dem Kandidatenkatalog (Edit-Disziplin MC014 zuerst).
