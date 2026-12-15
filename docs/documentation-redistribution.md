# Indexed documentation redistribution rights (blocker B6)

Publicly readable upstream content is **not** automatically licensed for
republishing a complete documentation index. The Grounded Docs index is built
from upstream documentation and standards and stores the retrieved text in a
SQLite `documents` table with a full-text index (verified on a real candidate:
66,619 verbatim `content` chunks across 6,099 pages / 44 libraries). At build
time the current scraper records the source URL but **no per-chunk copyright
notice, document status, or license**. Several sources impose attribution and
anti-mirroring conditions, so the index **must not be made public as-is**.

This record lists every indexed source family, its exact revision where
pinned, the governing license, the redistribution right, and the required
attribution/obligations. It is the acceptance gate for publishing any new or
historical plaintext index, and for enabling `GROUNDED_DEPLOY_ENABLED` while
the repository is public.

## How to read the verdicts

- **Redistribute** — permitted with the listed notice/attribution obligations.
- **Conditional** — permitted only if the listed obligations are satisfied on
  every redistributed chunk (restricted-license pages now carry an attribution
  header; permissive-license chunks are verified during the rebuild review).
- **Do not republish verbatim** — full/verbatim reproduction is not licensed
  for this use; replace with self-authored summaries or obtain written
  permission, or exclude the content.

## Source-by-source matrix

### Standards (`docs/standards/…`, `standards.txt`)

| Source | Revision | License / policy | Verdict | Required attribution & obligations |
| --- | --- | --- | --- | --- |
| OGC WMS | 1.1.1, 1.3.0 | OGC Document Notice | **Do not republish verbatim** | URL + `Copyright © OGC. All Rights Reserved.` + STATUS + full NOTICE; **no derivatives**; **mirroring disallowed**; nothing taken out of context. A retrieval index that re-serves fragmented spec text is mirroring/out-of-context. Replace with MrMap-authored usage notes or obtain OGC permission; drop the full WMS reproduction. |
| OGC WFS | 2.0.2 | OGC Document Notice | **Do not republish verbatim** | as OGC WMS |
| OGC CSW | 2.0.2 | OGC Document Notice | **Do not republish verbatim** | as OGC WMS (currently ~220 pages reproduced) |
| OGC Filter | 2.0.3 | OGC Document Notice | **Do not republish verbatim** | as OGC WMS |
| OGC API Features | 1.0 | OGC Document Notice | **Do not republish verbatim** | as OGC WMS |
| OGC API Records | 1.0 | OGC Document Notice | **Do not republish verbatim** | as OGC WMS |
| OGC OWS Context | 1.0 | OGC Document Notice | **Do not republish verbatim** | as OGC WMS (currently ~48 pages reproduced) |
| OGC XML schemas (WFS/WMS/Filter/GML/OWS) | as listed | OGC schema copyright + OGC Software License | **Conditional** | Insert the required `<documentation>… Copyright © OGC …</documentation>`; retain schema notices; no misleading modification |
| W3C DCAT | 3 | W3C Document License | **Conditional** | URL + `Copyright © [date] W3C` + STATUS; **no derivatives**; avoid large excerpts (large excerpts need a request to site-policy@w3.org) |
| W3C XML Schema | 1.1 | W3C Document License | **Conditional** | as W3C DCAT |
| W3C XML Namespaces | 1.0 | W3C Document License | **Conditional** | as W3C DCAT |
| DCAT-AP | 3.0.0 | SEMIC/EU (CC-BY class) | **Redistribute** | Retain attribution + license statement |
| OpenAPI | 3.1.0 | Apache-2.0 (OpenAPI Initiative) | **Redistribute** | Retain copyright + NOTICE |
| JSON:API | 1.1 | **CC0-1.0 (public domain)** | **Redistribute** | None required (attribution courteous) |
| GeoJSON | RFC 7946 | IETF Trust provisions | **Redistribute** | Keep verbatim; do not present modified/abridged text as the RFC; keep attribution |
| HTTP Semantics | RFC 9110 | IETF Trust provisions | **Redistribute** | as GeoJSON |
| Atom | RFC 4287 | IETF Trust provisions | **Redistribute** | as GeoJSON |

### Upstream package documentation (`docs/<pkg>`, `packages.txt`)

All are permissive open-source licenses; redistribution is permitted provided
each chunk retains the upstream copyright + license notice (the index does not
yet store this, so it is **Conditional** until the rebuild adds attribution).

| Source | License | Verdict |
| --- | --- | --- |
| Django, DRF, django-filter, celery, django-celery-beat, channels | BSD-3-Clause | Conditional (retain notice) |
| django-guardian | BSD-2-Clause | Conditional (retain notice) |
| psycopg / psycopg3 | **LGPL-3.0-only** | Conditional (retain copyright + LGPL notice; documentation copyleft — do not present as MrMap-original) |
| Leaflet | BSD-2-Clause | Conditional (retain notice) |
| React, MUI, MUI X (charts, tree-view), React-Admin, ra-core, React-Leaflet, TanStack Query, Vite, Vitest, PyTrigger, drf-spectacular-jsonapi, drf-jsonapi | MIT | Conditional (retain notice) |
| TypeScript | Apache-2.0 | Conditional (retain copyright + NOTICE) |

## Acceptance requirements before any index becomes public

1. Rebuild the index with the hardened validator (`publication-policy.txt ==
   mrmap-publication-v2-license`). Historical unscanned/pre-hardening exports must be
   rebuilt, not re-imported. *Implemented:* the evaluation workflow hardens restricted
   sources before scraping and validates every export with
   `docker/grounded-docs/license_policy.py gate`; the trusted maintenance validator
   rejects any older marker.
2. Store, per chunk, at least: source URL, document title, upstream copyright
   notice, upstream document STATUS, and a license identifier. The scraper
   must persist these fields; retrieval responses must surface them.
   *Implemented as an attribution header* persisted into every hardened page.
3. For **OGC** sources: do **not** store or serve full/verbatim spec text.
   Either (a) replace OGC-derived entries with MrMap-authored summaries of the
   relevant API/protocol behaviour, or (b) keep only short attributed snippets
   and remove the full CSW/WMS/OWS-Context reproductions, or (c) obtain written
   OGC redistribution permission and record it here. Mirroring full specs is not
   licensed. *Implemented as (b):* per-page attributed excerpts capped below the
   substantial-copy threshold, schema corpora reduced to element signatures, and a
   gate that fails the build on any ≥200-character normalized verbatim match
   against the pristine source (verified locally: pre-hardening exports are
   rejected, hardened exports pass and still answer every exact-match case).
4. For **W3C** sources: keep excerpts short, add URL + copyright + STATUS on
   every chunk, do not create modified/derivative spec text. *Implemented:* the
   attribution header carries publisher, license, document status and source URL
   on every hardened page, and the gate enforces the excerpt ceiling.
5. Keep upstream **LICENSE/copyright** for all permissive package docs (MIT/
   BSD/Apache) and the **LGPL** notice for psycopg.
6. Run the pinned Gitleaks gate over the rebuilt export directory (already
   enforced by the publication gate) and record the clean result.
7. Activate through the existing exclusive activation/rollback lifecycle and
   **keep the active and previous Grounded volumes for rollback**; do not delete
   the live or previous index to satisfy a publication cleanup.
8. Until steps 1–7 pass, keep the repository private and
   `GROUNDED_DEPLOY_ENABLED=false`, and do **not** publish or expose the
   historical `grounded-index-*` artifacts (21 records) as public downloads.

These obligations are independent of the Gitleaks secret gate: a clean secret
scan does not establish redistribution rights.
