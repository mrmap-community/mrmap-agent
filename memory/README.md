# Erfahrungswissen der MrMap-Softwarefabrik (kanonisch)

Dieses Verzeichnis enthält den **kanonischen, versionierten Erfahrungsbestand**
der lernenden MrMap-Softwarefabrik (Phase 1, `docs/memory-integration.md`).

## Grundregeln

1. **Kanonische Wahrheit ist hier in Git.** Der OTA-Memory-MCP (`gedaechtnis`)
   trägt nur **derivierte, löschbare Notiz-Kopien** (`gedaechnis_notiz.content`,
   Textkonvention aus dem Schema-Mapping). Consistency-Check: Wochen-Kuratur.
2. **Aktivierung ist ein Merge.** Alle Records starten mit `status: kandidat`.
   Ein KI-Agent darf einen Record **nie selbst** aktivieren; der Übergang
   `kandidat → aktiv` erfolgt ausschließlich über einen von `@jokiefer`
   gemergten PR (`.github/CODEOWNERS`: `/memory/`).
3. **Widerruf ist ein Revert.** `aktiv → zurueckgezogen` oder Revert des
   Status-Commits; die abgeleitete MCP-Notiz wird dabei per `memory_forget`
   entfernt (`memory_id`-Feld verknüpft beide Richtungen).
4. **Quellenpflicht.** Jeder Record führt Issues/PRs/Fallzahlen unter
   `evidence`/`supporting_cases`. Ohne Quellen kein Record.
5. **Kein Regelersatz.** Records sind Erfahrungswissen (Reifegrad des
   Wissensstands), keine Projektregeln. Bei Konflikt gelten `AGENTS.md`,
   Rollprompts, aktueller Code und objektive Testergebnisse vor.
6. **Keine Secrets, keine unveröffentlichten Rohdaten** — Records zitieren nur
   GitHub-Referenzen und aggregierte Fallzahlen.

## Future-Data-Guard (Pilot)

`available_at` markiert den Zeitpunkt, ab dem das Wissen in dieser Form
existierte. Experimentgruppen dürfen nur Records mit `available_at` vor ihrer
Aufgabe verwenden; enthaltene Evidenzen nach diesem Datum sind zu maskieren
(betrifft z. B. MC001 mit Fällen vom 27.–31.12.).

## Dateiformate

- `index.json` — Maschinenlesbares Verzeichnis (`mrmap-memory-index/1`).
- `records/mc###.json` — Einzelrecord (`mrmap-memory-record/1`) nach dem
  konzeptionellen Modell aus dem Architekturentwurf, inkl.
  `gedaechnis_notiz` (Ableitungsanleitung für die MCP-Kopie) und
  `freigabe` (Regeln, Widerruf, Wiederherstellbarkeit).

Zustände: `kandidat | validiert | aktiv | umstritten | ersetzt | zurueckgezogen`.
