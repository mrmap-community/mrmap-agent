# Public operation

## Trust and admission

The controller prepares and revalidates tasks on GitHub-hosted runners. The publishing job reconstructs the exact tested Git tree, checks protected paths and authorization again, scans the patch again, and publishes without executing product code. Its GitHub App installation token is restricted to `mrmap` and the explicitly requested permissions. Discovery and dashboard tokens are read-only; publication needs contents/issues/pull-requests write and Actions read. Project synchronization separately needs organization-projects write.

Local inference jobs have no GitHub App environment or publishing token. Product validation runs on disposable GitHub-hosted runners with dummy service credentials. Those workers must never receive production credentials, package publishing tokens or reusable-workflow inherited organization secrets. The task wrapper maps only the named `APP_PRIVATE_KEY` secret to the reusable task; it does not use `secrets: inherit`. Keep this secret exclusively in `agent-github`, never at repository or organization scope. GitHub resolves the environment value only for the trusted hosted jobs that select `agent-github`. The pull-request input-contract caller passes no secrets and never runs those jobs.

An issue's latest approval-label event must come from a collaborator with current write, maintain or admin permission. Issue text, ordinary comments and labels from unauthorized actors grant no execution authority. Review work still requires the configured reviewer allowlist. GitHub itself restricts manual dispatch to authorized repository users. The canonical repository, exact `refs/heads/main`, event allowlists and current task identity gate production admission. The PR input-contract job has no secrets and uses a hosted runner.

The organization runner groups are an independent server-side fence:

| Group | Repositories | Selected workflow definitions |
| --- | --- | --- |
| `mrmap-production` (4) | only `mrmap-community/mrmap-agent` | `task.yml`, `preflight.yml`, `smoke.yml`, each under `.github/workflows/` at `refs/heads/main` |
| `mrmap-maintenance` (3) | only `mrmap-community/mrmap-agent` | `.github/workflows/grounded-deploy.yml@refs/heads/main` |

Use selected repositories **and** selected workflows. Keep public-repository access false during preparation. Leave the default group empty, and register no repository-level runners. Only jobs directly defined by an allowed workflow receive group access; allowing a caller does not authorize an unlisted callee. Conversely, an allowed reusable workflow must validate its caller context itself. Feature-branch workflow changes and forks must fail these independent fences. Never add a feature ref or a wildcard workflow to make a smoke test run.

`task.yml` uses a fixed group mapping for inference and a separate hosted recovery job. This avoids relying on expressions that change `runs-on` from a string into an object. Smoke inputs cannot change the group; hosted admission validates a bounded list of exact runner labels and profile syntax before scheduling local jobs.

## Publication boundary

The delegated image contains root-owned `/opt/mrmap-security/{publication.py,publication.toml,gitleaks,prompt_transport.py}`. Generated MrMap files cannot replace these files. Hosted consumers use the separately checked-out controller policy, never a scanner or configuration from the product patch. The publishing job independently rescans on a fresh hosted machine before minting the write token and once more in `automation/agent.py` before Git publication.

Gitleaks 8.30.0 is pinned by archive and binary SHA256. Scanner installation, digest failures, findings, malformed archives, symlinks, timeouts, missing files and scanner errors block publication. Project `.gitleaks.toml`, ignore files, ambient Gitleaks configuration and inline `gitleaks:allow` suppressions cannot alter the gate. The controller's `internal-endpoint` rule permits HTTP(S) loopback examples (`localhost`, `127.0.0.1`, `[::1]`) and documentation hosts such as `api.example.org`. A rule-specific exception covers the exact example host `example.local`. Prefer `.example` for new documentation because `.local` can resolve on a real network. Other `.local` hosts, `.internal` hosts and private IPv4 endpoints remain subject to the rule. The exception applies only to the endpoint match. Secret scanning still covers the entire payload.

For work, repair and candidate patches with a base SHA, the gate recognizes six reviewed lines in four MrMap files (MapServer fixtures, an SSRF test and a proxy comment). Each exception requires the original path and full line after trimming surrounding whitespace in a full-index Git diff. If the first scan finds only internal endpoints, the gate masks the reviewed URL schemes in disposable copies and scans the complete set again. Remaining findings and scanner failures block publication. The original patch stays unchanged. New private URLs require review even in tests. Diagnostics use fixed categories and selected rule IDs without publishing matched content or file paths. This policy controls publication only and leaves runtime network access unchanged.

The gate inspects patches, repaired patches, complete candidate directories (including full test logs), and Grounded export directories before upload. It recursively inspects ZIP/tar contents, scans printable binary strings and UTF-16, and enables bounded recursive decoding. Limits are four nested archive levels, eight decode levels, 256 MiB per file, 1 GiB expanded data and 50,000 members. Opaque unsupported compression is rejected rather than silently treated as inspected. Git binary patches are reconstructed by Git against the exact pinned commit of the public MrMap repository, with hooks, credential helpers and ambient Git configuration excluded; the resulting bytes are scanned too. Missing or invalid bases block publication. No generated product code executes during reconstruction.

Raw OpenCode stdout and stderr go to `/dev/null`. Product-execution phases capture both streams in mode-0600 temporary files, remove them at phase completion and report only a fixed phase, elapsed time and numeric exit code. Relevant test logs remain available for automatic repair only after the publication scan passes. Their exit-status schema is checked before public display. Scanner findings never print matched values. The dashboard continues to use job/step state and assignment metadata.

A malicious model can still read its own inference configuration, contact reachable services, create background processes, encode data beyond scanner coverage or write files accessible to its Unix account. Prompt instructions and MCP deny rules are not a sandbox. A compromised hosted worker with Docker/root privileges could tamper with pre-upload checks; the fresh publisher protects final Git publication but cannot retract an earlier artifact or network disclosure. Consequently the operational review must verify worker egress, provider-key scope, absence of production credentials and the isolation of untrusted validation. The code does not establish a general data-loss-prevention guarantee. Do not approve public operation solely because Gitleaks passes.

## Prompt transport and key rotation

Prompts are not job outputs or step environment values: GitHub renders those values in logs. The hosted preparer encrypts each prompt with OpenSSL CMS and AES-256-CBC to the public `AGENT_PROMPT_CERT`, uploads only the encrypted envelope for one day, and passes its SHA256 digest. The image-owned helper checks that digest before decryption. Artifact integrity, trusted workflow admission and the separate digest provide integrity for this CBC envelope; CBC alone does not authenticate ciphertext.

The private recipient key belongs on each inference profile's read-only configuration mount at `/etc/opencode/prompt-transport.pem`. It decrypts prompts; it cannot mint GitHub tokens. Do not place that key in GitHub variables, repository contents or artifacts. The public certificate may be a repository variable. Keep the key and plaintext transient files private. The key must also be backed up privately if historical encrypted prompts are needed; it is not required for patch-only recovery.

The audit created a certificate and private key under the operator's private configuration directory and configured the public certificate variable. **Install the private key on the actual fleet and deploy the tested image before enabling automation.** The command examples below assume the operator is on the Docker host and `runtime` contains its existing profiles:

```bash
# Source contains only the privately transferred recipient key, never a repository file.
PROMPT_KEY_SOURCE=/secure/operator/prompt-transport/private.pem
test -r "$PROMPT_KEY_SOURCE"
find runtime -path '*/opencode/opencode.json' -type f -print0 |
  while IFS= read -r -d '' config; do
    sudo install -o root -g 1001 -m 0440 "$PROMPT_KEY_SOURCE" "$(dirname "$config")/prompt-transport.pem"
  done
# Parent configuration directories must restrict host access. GID 1001
# permits the runner to read the key inside its read-only bind mount.
# Publish the public certificate only:
gh variable set AGENT_PROMPT_CERT --repo mrmap-community/mrmap-agent < /secure/operator/prompt-transport/certificate.pem
```

Rotate with automation disabled and jobs drained: distribute the new private key to all profiles, then update the public certificate. Old encrypted envelopes become unreadable with only the new key; retain the old key privately for the one-day envelope retention if needed. No recipient key is required by hosted product-test jobs or the publishing job.

## Registrar and image rollout

Keep the registrar App distinct from the controller App. Organization registration requests only `organization_self_hosted_runners: write`; repository fallback requests administration write scoped to `mrmap-agent`. The organization permission is organization-wide and cannot itself be narrowed to one group; protect the registrar key accordingly. Remove the registrar App's legacy administration grant after repository fallback is no longer needed, using its App settings and accepting the changed installation permissions.

The root-only registrar listens on a mode-0600 Unix socket inside a mode-0700 directory and also checks Linux peer credentials. Never expose it over TCP. Runner bootstrap is privileged only to drop UID/groups; the job process runs as UID 1001 with no effective/permitted capabilities. No Docker socket or registrar key is mounted into jobs. Each runner has separate cache/data volumes. Do not give runners Docker group membership, sudo or host credential stores.

Registration specifies `--runnergroup mrmap-production`, never `--replace`. Deregistration accepts only an exact container-generated name from the selected group (or selected repository in fallback mode), and refuses busy **or online** runners. GitHub may not mark a freshly stopped runner offline immediately; leave that registration for deliberate operator cleanup rather than deleting an active runner. Never delete a runner by pool label or prefix alone.

Keep organization registration explicit in the production Compose environment. Repository mode exists for compatibility and is unsuitable for public production. Rebuild and deploy by the tested image digest, drain jobs before replacing containers, recheck group membership, then run one smoke per actual runner. Root-owned scanner files are part of the image; updating Git alone does not update a running container. The maintenance host's trusted checkout must also receive the new candidate validator. Preserve the active Grounded server during deployment.

## Grounded lifecycle and recovery

The existing lifecycle from PR #20 remains: an exclusive admission gate drains inference, verifies immutable artifact digest and provenance, stages a separate volume, probes read-only retrieval, switches atomically, retains the previous service, and recovers interrupted transactions. It does not expose a Docker socket to inference jobs.

Candidates must originate in the canonical evaluation workflow on main from a successful scheduled/manual run. Fork/PR/feature sources, expired artifacts, wrong digest, wrong files, unsafe tar members, duplicates and oversized payloads are rejected. The manifest requires `publication-policy.txt` with `mrmap-publication-v2-license`; exports predating license hardening cannot be imported by the hardened validator. Restricted W3C/OGC sources are rewritten to attributed short excerpts or schema signatures before scraping (`docker/grounded-docs/license_policy.py`), and the exported index is re-validated against the pristine publisher sources before upload. Rebuild the index after merging. Existing retained volumes remain available for rollback; do not delete the live or previous index to satisfy a publication cleanup.

The export directory is scanned before uploading, including archive contents and provenance files. Public availability of upstream documentation does **not** by itself establish redistribution rights. Record the exact source revisions and applicable licenses, preserve required attribution, and approve redistribution of every included documentation source before making historical or new plaintext indices public. No local configuration or credentials belong in the index.

Recovery uses immutable run/attempt/issue artifact names, validates the source repository, workflow path, branch, event, completed status and artifact identity, and compares the current authorized task. It runs without a local model for the initial patch. Its repaired candidate is scanned again. A ZIP held on an operator's disk cannot satisfy `actions/download-artifact`; deletion of the GitHub artifact removes that recovery route. Finish/restart the affected task before deleting its artifacts.

## Ordered transition and administrative commands

Publication remains **NO-GO** until all audit blockers are resolved. Preserve these gates in order; do not make the repository public to experiment with protection settings while Actions remain enabled.

1. Complete code review and local validation of both stacked PRs. Prefer resolving billing, passing private CI and merging #27 then #28 before changing visibility. If public visibility is needed to obtain hosted CI, keep both PRs unmerged and use only the disconnected staging path below. Billing-failed checks never authorize a merge.
2. Install recipient keys, the tested runner image and trusted maintenance code. Verify required controller variables, environment secret, provider credential scope, host isolation and documentation redistribution rights. Keep both automation flags false.
3. Archive and review historical data, finish or explicitly abandon the three pending agent PR recovery paths, preserve the active/rollback indices, and obtain approval for the frozen cleanup manifest. Revoke/rotate a historical credential if private inspection confirms exposure. Delete only the approved IDs.
4. Disable repository Actions and disconnect group repository access during the transition. Verify zero active/queued runs. Keep runner processes and the Grounded server available. Group public access remains false.
5. Obtain explicit visibility-change approval. Change visibility with Actions still disabled. Immediately install branch protection and recheck environment branch policy, organization-secret exclusion, restricted group repository/workflow lists and private vulnerability reporting.
6. Re-enable Actions while both groups remain disconnected. If the PRs are still unmerged, rerun #27’s hosted checks and merge only after they pass; retarget #28 to main, wait for its current-head checks and merge only after they pass. Then run hosted CI on exact current main and inspect conclusions/annotations. If any protection step fails, keep Actions disabled. No inference is needed for hosted CI.
7. Only after hosted CI passes, reconnect each group to only the controller repository and enable public access for that group. Verify selected-workflow restrictions survived. Test external/feature/reusable admission safely by inspecting rejected jobs; never temporarily widen group access.
8. Run one bounded smoke per production runner, then a single explicit authorized issue. Keep scheduled inference and Grounded deployment disabled. Verify scans, artifact integrity, logs, publication and dashboard behavior.
9. Obtain the separate final production-reactivation approval. Enable automation only after that controlled run succeeds; enable automatic Grounded deployment independently after a fresh licensed/scanned index passes activation and rollback acceptance.

The private Free repository returned HTTP 403 for branch protection/rulesets during this audit. Its safe transition state is **Actions disabled plus both runner groups disconnected**, rather than assuming an unavailable rule is active. The following commands are preparation, not authorization to execute the visibility change, irreversible deletion or final reactivation:

```bash
set -euo pipefail
# Quiesce before transition. Preserve runner/server processes.
gh variable set AGENT_ENABLED --repo mrmap-community/mrmap-agent --body false
gh variable set GROUNDED_DEPLOY_ENABLED --repo mrmap-community/mrmap-agent --body false
gh api --method PUT repos/mrmap-community/mrmap-agent/actions/permissions -F enabled=false
for group in 4 3; do
  gh api --method PATCH "orgs/mrmap-community/actions/runner-groups/$group" -f visibility=selected -F allows_public_repositories=false
  gh api --method PUT "orgs/mrmap-community/actions/runner-groups/$group/repositories" --input docs/runner-group-disconnected.json
  test "$(gh api "orgs/mrmap-community/actions/runner-groups/$group/repositories" --jq .total_count)" -eq 0
done
# Each active state must be empty immediately before visibility changes.
for status in queued in_progress waiting pending requested; do
  test "$(gh api "repos/mrmap-community/mrmap-agent/actions/runs?status=$status" --jq .total_count)" -eq 0
done
```

Stop here until privacy review, the frozen cleanup and explicit visibility approval are complete. Then:

```bash
set -euo pipefail
# APPROVAL REQUIRED: visibility change.
gh repo edit mrmap-community/mrmap-agent --visibility public --accept-visibility-change-consequences

# Actions are still disabled. The protection requires human approval and
# passing, non-path-filtered checks. No admin bypass or force pushes.
gh api --method PUT repos/mrmap-community/mrmap-agent/branches/main/protection --input docs/main-protection.json
gh api --method PUT repos/mrmap-community/mrmap-agent/environments/agent-github --input docs/agent-environment.json
# Existing exact branch policy must still be main; do not create a wildcard.
gh api repos/mrmap-community/mrmap-agent/environments/agent-github/deployment-branch-policies
gh api --method PUT repos/mrmap-community/mrmap-agent/actions/permissions/fork-pr-contributor-approval -f approval_policy=all_external_contributors
gh api --method PUT repos/mrmap-community/mrmap-agent/private-vulnerability-reporting

```

Confirm protection and organization-secret exclusion before starting the hosted-only validation stage:

```bash
set -euo pipefail
# Enable hosted CI first, with both groups disconnected and automation false.
gh api --method PUT repos/mrmap-community/mrmap-agent/actions/permissions -F enabled=true
gh workflow run controller-tests.yml --repo mrmap-community/mrmap-agent --ref main
# If no workflow_dispatch is available, use the normal main/PR trigger instead.
# If publication was needed to unblock CI before the code could be merged:
# rerun only the reviewed failed PR check runs, using actual current-head IDs.
gh pr checks 27 --repo mrmap-community/mrmap-agent
gh pr checks 28 --repo mrmap-community/mrmap-agent
# gh run rerun "$REVIEWED_PR_RUN_ID" --repo mrmap-community/mrmap-agent
# Merge #27 only after its checks pass, then retarget #28 and validate it:
# gh pr edit 28 --repo mrmap-community/mrmap-agent --base main
# Merge #28 only after its current-head checks pass; all groups remain disconnected.
# Check the actual run IDs and conclusions before proceeding.

```

Stop until the actual hosted runs have completed successfully and both reviewed PRs are merged. Only then restore reviewed runner access:

```bash
set -euo pipefail
# Restore only reviewed access after protection and hosted CI pass.
for group in 4 3; do
  gh api --method PUT "orgs/mrmap-community/actions/runner-groups/$group/repositories" --input docs/runner-group-controller.json
  gh api --method PATCH "orgs/mrmap-community/actions/runner-groups/$group" -F allows_public_repositories=true
done
gh workflow run smoke.yml --repo mrmap-community/mrmap-agent --ref main -f pool=mrmap-agent -f tool_diagnostics=true
# Supply an actually approved issue number for the single controlled run.
gh workflow run agent.yml --repo mrmap-community/mrmap-agent --ref main -f issue="$APPROVED_ISSUE"

```

Wait for the controlled issue run to finish and review its evidence. The following is a separate, explicitly approved production step:

```bash
set -euo pipefail
# APPROVAL REQUIRED, only after the controlled test and all release gates:
gh variable set AGENT_ENABLED --repo mrmap-community/mrmap-agent --body true
# Independent acceptance and approval required for automated host deployment:
gh variable set GROUNDED_DEPLOY_ENABLED --repo mrmap-community/mrmap-agent --body true
```

Do not change retention during the initial audit: shortening it can irreversibly expire evidence. After approved cleanup, set an agreed retention (for example 14 days) with `gh api --method PUT repos/mrmap-community/mrmap-agent/actions/permissions/artifact-and-log-retention -F days=14`. Keep a private local archive independently; artifact-specific retention remains 1/3/7 days.

## Authoritative references

- [GitHub runner groups, including directly defined reusable-workflow jobs](https://docs.github.com/en/enterprise-cloud@latest/actions/how-tos/manage-runners/self-hosted-runners/manage-access)
- [Supported runs-on syntax](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#jobsjob_idruns-on)
- [Environment availability and deployment branches](https://docs.github.com/en/actions/how-tos/deploy/configure-and-manage-deployments/manage-environments)
- [Branch protection availability](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-protected-branches/about-protected-branches)
- [Gitleaks scanning, decoding and archive handling](https://github.com/gitleaks/gitleaks/tree/v8.30.0)
- [GitHub secret scopes and logging limits](https://docs.github.com/en/actions/reference/security/secrets)
