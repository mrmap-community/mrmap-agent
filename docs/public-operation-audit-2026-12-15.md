# Public-operation audit — 2026-12-15

**Decision: NO-GO for visibility change or production reactivation.** The code changes do not authorize a visibility change, historical deletion, bypassed CI or enabling automation.

## Verified baseline and applied settings

- GitHub repository is private; main was `e95205a09fbc2760e024056e343b37c439803a49` at the audit baseline. PR #27 targets main; #28 targets #27's branch. No redundant PR was opened. PR #20 was already merged and its lifecycle is preserved.
- Four production organization runners and one separate maintenance runner were online and idle. No repository runners and no default-group runners remained. Both protected groups selected only this repository and the specified exact-main workflows, with public access false.
- No workflow was active or queued at the inventory snapshot. `AGENT_ENABLED=false`, parallelism 4; Grounded deployment is explicitly false. No production service was replaced or restarted.
- `agent-github` selects only the main branch. Its administrator bypass was disabled without adding per-run reviewers. The controller App's public client ID was verified against its installed App and configured in that environment. Repository workflow-token defaults were reduced to read; Actions PR approval was disabled. The public prompt-transport certificate was configured; its private key remains outside GitHub.
- Repository secrets list is empty; `agent-github` has the App private-key secret. Four organization secrets still have visibility `all`; see blocker B2. The registrar installation grants organization self-hosted-runner write plus legacy repository administration write. Registration tokens request the smaller permission subset appropriate to the selected registration mode.
- Branch protection and ruleset reads returned HTTP 403 (private Free-plan restriction). Existing environment rules alone do not establish branch protection. The transition must disable Actions and disconnect group repository access before changing visibility.

## Implemented code protections

- PR #27: fixed group routing, a separate hosted recovery path, no name-replacing registration, exact-name/group cleanup that refuses both busy and online runners, repository-mode compatibility and regression coverage.
- PR #28: pinned Gitleaks installation and fail-closed publication gates for patches, repairs, candidates, logs and Grounded indices; independent rescanning in the fresh publisher; bounded archive/binary/encoding inspection; base-aware decoding of Git binary patches; no generated policy or allowlist overrides.
- Complete prompts use encrypted CMS envelopes and an independently transferred SHA256 digest instead of Actions outputs/environment values. Raw OpenCode stdout/stderr and generated execution output are quarantined. Public diagnostics retain phase, duration, exit/check status and dashboard lifecycle state.
- Canonical-repository/ref/event admission, approval-actor permission checks, bounded smoke label admission and stricter recovery provenance. Reusable callers no longer inherit unrelated organization secrets. Product-validation jobs have no production environment or App token.
- All external Actions are pinned to resolved upstream commit SHAs. Controller CI includes pinned Actionlint/Shellcheck validation and real scanner integration tests. MIT licensing text, vulnerability-reporting guidance, architecture, key/runner/recovery procedures, protection payloads and an ordered transition checklist were added.
- Grounded provenance, immutable digest/checksum validation, bounded safe extraction and the existing exclusive activation/rollback lifecycle remain enforced. New candidates require the publication-policy manifest; old exports must be rebuilt before hardened import.

## Historical evidence and cleanup

The supplied local archive contains exactly the same 42 artifact IDs still present on GitHub: 2,887,560,676 bytes; all ZIP integrity checks passed; no new artifact existed at inventory time. Gitleaks found no secrets in those artifacts or in the complete local Git history. Public metadata, issue/PR bodies, issue comments, review comments, reviews, releases and organization variables were scanned without findings.

The Actions inventory contains 1,161 historical runs. Logs for 1,159 were archived privately and all ZIP integrity checks passed; logs for runs `49176063935` and `49169702986` were unavailable. Standard Gitleaks reported 109 log findings: 106 are admission/candidate fingerprints, which are non-secret task hashes. Two additional potential API-key findings occur in runs `48281268356` (reported archive line 409) and `48996074814` (reported archive line 5738). A third is a potential Basic-auth value in run `49462708988` (reported archive line 5285, `curl-auth-user`). Its value was never included in the report, commits or public output. Private owner classification of these three potential findings is still required; rotate/revoke any actual credential. Values are omitted here regardless of whether a finding later proves to be a fixture. Scanner line numbers inside archived logs are locations reported by the scanner and can differ from raw text line numbers.

All raw logs/configuration from earlier runs remain unfit for automatic publication even where no secret rule matched. The concrete cleanup manifest therefore proposes deleting logs only, for the frozen 1,161 run IDs. It defers every artifact deletion. It is stored privately with SHA256 `da92a95c49f5ba20b0dc3290154f5d1ba2bedc4ee7a458a6b517c783d402ec59`. Nothing was deleted, retention was not shortened, and the repository was not made public.

Among the 42 artifacts are 21 Grounded records/indices, seven patches, seven candidates and one tested runner image. Three open MrMap agent PRs (#2002, #2001 and #1996) need their recovery dependencies checked before any artifact deletion. Local ZIPs cannot be downloaded by `actions/download-artifact`. First retain the live/rollback Grounded volumes, rebuild and accept a new index, then finish or restart remaining recovery tasks and produce a second explicit artifact-deletion manifest. Do not turn the deferred list into an unconditional delete loop.

Private operator evidence and exact snapshot-bound cleanup/organization-secret commands were prepared outside the repository. Never attach that evidence directory or raw scanner reports to this PR.

## Release blockers

| ID | Required resolution |
| --- | --- |
| B1 | Privately classify all three historical potential credential findings; revoke/rotate if applicable. Approve and execute the frozen historical-log cleanup. Rescan any later run logs before publication. |
| B2 | Exclude `mrmap-agent` from organization-wide Docker Hub, PyPI and Sonar secrets while preserving each other repository's intended access. The documented CLI requires the original secret value; GitHub does not expose it through the API. An owner can instead edit repository visibility in the secret settings. No organization-secret value was read or replaced during this audit. |
| B3 | Install the private prompt recipient key and tested image on all actual runner profiles; update the trusted maintenance installation. These host changes have not been performed. Remove the production registrar App’s unused legacy repository-administration grant after confirming organization-only operation. Reconfirm provider-key scope, egress/isolation and absence of privileged credentials in every worker; a compromised root/Docker-capable validation worker could bypass pre-upload checks even though fresh publication rescanning still protects Git. The current Compose profile does not itself enforce an outbound service allowlist. |
| B4 | The reviewer allowlist was present initially but absent on a later live variable read. Preserve parallel administrative work: confirm the intended reviewer set instead of silently restoring it. Verify the environment App key/client-ID pair through a controlled App test. |
| B5 | Resolve hosted-CI billing and obtain actual successful checks at the repaired PR heads. Live external/fork/feature/reusable runner denial and exact-main controlled smoke/issue execution remain unperformed. Do not widen protected groups to run a feature-branch smoke. |
| B6 | Review redistribution/attribution for every indexed documentation source. Publicly readable upstream content is not automatically licensed for republishing a complete index. Rebuild and accept a scanned index before deleting or exposing historical index artifacts. |
| B7 | Install enforceable branch protection, validate all environment/group settings and enable private reporting in the Actions-disabled, disconnected transition state. Obtain separate explicit approvals for visibility change, irreversible deletion and final automation reactivation. |

## Validation

Local results: 139 controller/security tests (including the real pinned scanner), seven runner tests, one eight-process gate test and six real-Docker lifecycle/provenance tests passed. Actionlint 1.7.12, Shellcheck 0.11.0, YAML/shell syntax, Compose in both registration modes, the image build, root-only registrar/UID-drop and independent-cache probes, k6 and actual Chromium execution passed. Actual repaired-head CI is recorded separately in the PR descriptions. Locally exercised coverage includes controller/security regression tests with the real pinned scanner, runner tests, Actionlint, Shellcheck, all workflow YAML/shell syntax, Compose validation, a fresh runner-image build, UID/capability/immutable-policy checks, eight-process admission locking and real-Docker Grounded activation/rollback/crash recovery. The full documentation reindex/load benchmark and production host rollout are separate acceptance work, not implied by these unit/lifecycle tests. No blocked CI or unexecuted production integration is counted as passing.

See [Public operation](public-operation.md) for executable protection payloads, the safe transition sequence and the security limits of heuristic scanning and shared Unix process boundaries.
