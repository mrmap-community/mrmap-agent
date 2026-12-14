# Grounded Docs

Use checked-out source and tests first. Determine the exact dependency version from the repository lockfiles or the applicable normative specification.

- Call `tools.grounded_docs.find_version` with `library` and `targetVersion` before retrieval. Require the complete resolved version to equal the requested version; never use substring matching.
- If the exact version is unavailable, stop using that library's indexed documentation and inspect local source and tests instead. Do not list or read pages of another version.
- Use `tools.grounded_docs.search_docs` (not `search`) with `library`, `version`, `query` and `limit: 3`. Pass the exact version to every page retrieval. Prefer at most three searches per task unless further evidence is necessary.
- Combine validation and retrieval in one Code Mode execution where possible, checking the actual returned value before retrieval.
- Never use `fetch_url`. Cite the exact version and source. Do not invent APIs or citations.

These instructions guide the agent; they do not enforce exact version matching at runtime.
