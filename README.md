# mrmap-agent

MrMap's GitHub-native controller orchestrates OpenCode coding agents, CI
feedback and issue status reconciliation. The agents use remote LLM inference
and a self-hosted, versioned documentation index.

## Architecture

See the [UML 2.5.1 architecture and lifecycle diagrams](docs/architecture/README.md) for the full issue-to-human-review workflow, GitHub Actions references, and a separate view of planned recovery improvements.

```mermaid
flowchart TD
    MR["MrMap repository<br/>Issues · PRs · CI"] -->|Wakeup / discovery| GH
    GH["GitHub Actions<br/>Controller · dispatch · status"] -->|Approved jobs| Fleet
    GH --> Dashboard["Agent Control Center<br/>Current assignments and job links"]
    Fleet -->|Patches / PRs| MR
    MR -->|CI and review feedback| GH
    subgraph Host["Self-hosted Docker infrastructure"]
        Fleet["OpenCode fleet<br/>8 coding runners"]
        MCP["Grounded Docs MCP<br/>Read-only active index"]
        Fleet -->|Versioned documentation queries| MCP
        Maintenance["Protected maintenance runner<br/>Requires operator acceptance"]
        Maintenance -.->|Validated index switch / rollback| MCP
    end
    Fleet -->|Inference API| LLM["Remote vLLM inference<br/>Dedicated Spark infrastructure"]
    Eval["GitHub Actions<br/>Documentation build and validation"] -->|Trusted artifact / manual activation| MCP
    Eval -.->|Deployment after acceptance| Maintenance
    Fleet -.->|Per-job MCP and cache metrics planned| Dashboard
```

Solid connections describe the deployed architecture. Enabling the maintenance workflow requires operator acceptance. Per-job observability is planned. The documentation artifact is
currently activated manually by an operator on the Docker host, not directly
by a GitHub-hosted runner.

### Grounded documentation

The production deployment uses a shared, read-only Grounded Docs MCP server
on an internal Docker network. All eight Docker coding runners have been
connected and a standalone OpenCode session on a production runner has
successfully resolved an exact OGC WMS version and retrieved source material.
Routine use in dispatched jobs remains to be measured.

Agents should inspect local code and dependency versions first, resolve exact
documentation versions before searching, and cite the retrieved sources.
Arbitrary URL fetching is denied by the OpenCode policy. The MCP server does
not require a paid external documentation API.

See [Grounded Docs deployment files](docker/grounded-docs/) and the
[Compose network overlay](compose.grounded-docs.yaml). Include the overlay
when recreating the connected Docker fleet.

### Next steps

- Make the network overlay part of the standard fleet deployment.
- Establish a dedicated, protected maintenance runner, separate from coding jobs.
- Accept the lifecycle on the host before enabling automatic deployment.
- Extend the Agent Control Center with per-job MCP usage, tool errors,
  token consumption and prefix-cache metrics.
- Measure CI outcomes and repair rates in regular agent jobs.

## Bounded native dispatch

MrMap's trusted relay sends the constant `mrmap-agent-wakeup` repository dispatch
event to this repository. It carries no task, branch, revision or authorization.
To avoid exhausting the installation's API quota during relay bursts, the
controller coalesces these changes through the existing 15-minute native
schedule. Manual dispatch remains available. Discovery still independently
checks approved issues, dependencies, reviews, current head, CI completion,
retry limits and the AGENT_ENABLED switch.

The short dispatcher shares the existing `mrmap-dispatch` concurrency group
with manual discovery and the scheduled catch-up scan. A scan starts independent
`MrMap Agent task` workflows via the native GitHub workflow-dispatch API and
then releases the group; it never waits for the workers. Each issue run's
successful completion is configured to wake discovery again; failed and cancelled runs are
reconciled on the scheduled scan. Every scan reads current state.
No active worker is cancelled. The existing per-issue lock in `task.yml`
covers preparation, coding, validation and publication, including recovery.

`AGENT_PARALLEL` is the maximum number of distinct active automatic issue
reservations across runs (including queued and hosted validation work; default
1). `AGENT_BATCH` limits new dispatches per scan (default 10, maximum 20).
`AGENT_CI_REPAIR_BUDGET` is the number of consecutive repair commits the agent
may push for one CI episode before it stops and posts an escalation comment on
the issue (default 8); any regular commit on the branch restarts the budget.
A trusted independent diagnosis changes the exact-head candidate identity so
an earlier blind attempt cannot consume the diagnosis. A write-capable
collaborator can deliberately reopen an escalated head after a tool or
strategy improvement by removing and reapplying `agent: approved` after the
bot's exact-head escalation. This is bounded by the existing attempt and
storm limits: neither a standing approval nor an escalation for a different
head grants another repair. Do not push an empty commit to reset budgets.
Explicit artifact recovery retains its separate human entry point and is
included in capacity observations. Native self-hosted runner scheduling still
determines actual online capacity. No new queue, PAT or runner is needed.
Only the hosted dispatcher uses the controller's `actions: write` token to
admit workers; the MrMap App retains its previous scope.

An optional [self-hosted dispatcher watchdog](docker/watchdog/README.md)
provides independent wakeups if GitHub's scheduled and completion events
are delayed or missing. It runs once per fleet as a separate Compose project,
with a dedicated, controller-only App and observe-only mode by default.
It only requests the same dispatcher without retry inputs; all admission
rules remain in the existing workflow.

Admission reads native workflow run history, including pending runs before
jobs appear, and confirms the returned run ID is visible before releasing
the dispatcher lock. It never blindly retries an ambiguous POST. The
existing candidate policy is unchanged. The worker revalidates the candidate
fingerprint and earlier run records under the per-issue lock before OpenCode.
For a deliberate retry, resolve the failure, remove `agent: paused` if present,
then remove and reapply `agent: approved` as a collaborator with write access.
A standing approval or a pause removal alone cannot retry unchanged work.
The latest authorized approval must be strictly newer than the last matching
worker run's creation time. Equal timestamps fail closed. Multiple approvals
before dispatch coalesce into one request. If all slots are busy, a later
scan can still pick it up. A new matching worker record consumes the request
even if the worker fails. The manual **MrMap Agent** issue input remains
available. Both paths require an eligible candidate and a free admission
slot. Do not invoke the internal worker workflow directly. An API error
fails closed; native locks, candidate revalidation and the existing publication
checks remain the final fences. The scheduled scan is the recovery path for
missed events. Deleting run records removes their historical retry evidence.

A deliberately rejected implementation is different from retrying a failed
run. Maintainers may approve **one fresh generation** by editing the exact
`RESTART_APPROVALS` mapping in `automation/agent.py` through a reviewed
controller PR. The rejected PR IDs and original branch must match the complete
original-branch history, every rejected PR must still be closed and unmerged,
the original branch must be absent, and no unrelated GitHub closing reference
may exist. The replacement uses a new branch at the current authorized target,
never the rejected patch. A closed or orphaned replacement is blocked again;
the mapping is not a permanent permission to restart arbitrary work. Existing
issue approval, dependencies, per-issue lock, preflight, publication checks
and human merge gates still apply. Keep rejected PRs as review history.

### Deployment

1. Configure the MrMap relay (see its workflow header) with a dedicated GitHub
   App installed only on mrmap-agent, with Contents: write and no additional
   repository permissions beyond mandatory metadata read. Repository dispatch
   requires Contents: write. Do not grant the relay App branch protection bypass.
2. Merge the controller change to main, then the relay change to MrMap develop.
3. Enable the MrMap repository variable AGENT_EVENT_DISPATCH_ENABLED.
   Run the relay manually from develop to verify receipt, then verify an
   approved issue / CI completion triggers discovery and status without a cron.
4. Keep AGENT_ENABLED, AGENT_CI_REPAIR and AGENT_STATUS_SYNC configured as before.
   The schedules at minute 17 and 23 each hour are catch-up only.
5. Continuous-dispatch rollout: wait for all old matrix/manual runs to drain
   before merging; keep the relay and existing switches unchanged. Run the
   dispatcher once from main. While issue A is active, approve an independent
   issue B with an available slot and verify a distinct worker run starts;
   approve/retrigger A repeatedly and verify no second OpenCode execution.
   Verify a completed worker wakes discovery, a full cap admits no new work,
   an unchanged failed candidate does not loop, and a human retry still
   respects candidate checks. Check the dashboard and existing review/CI gates.
6. Rollback: disable AGENT_ENABLED, drain independent task and recovery runs,
   revert the controller PR, then re-enable the previous configuration.
   Do not cancel active coding jobs or revert while independent runs remain.

No runner network or inbound webhook changes are required.

## Agent Control Center

Open the [runner dashboard](https://github.com/mrmap-community/mrmap-agent/issues/10)
for the current assignments, issue titles, elapsed job time and direct job logs.
The dashboard includes other active tasks, approved issues without visible active
runs and issues with failure/pause labels. It is an operational snapshot, not an
eligibility check or a live log stream.

The dedicated [Agent Control Center workflow](https://github.com/mrmap-community/mrmap-agent/actions/workflows/dashboard.yml)
refreshes the single issue every 15 minutes, best effort; it also supports a
manual refresh. Status synchronization also runs every 15 minutes (staggered).
The observers no longer fan out from relay or workflow events. It runs on GitHub-hosted
infrastructure, not on the self-hosted agents. The existing hourly
reconciliation remains unchanged. This private repository's scheduled runs
consume GitHub-hosted Actions minutes; disable the dashboard workflow if needed.

The controller token can read jobs and update the dashboard issue, but does not
have runner administration privileges. The dashboard therefore lists observed active runner assignments only; use the
linked runner settings for total capacity, idle and online status. The dashboard does not request new secrets
or administration permissions. The GitHub App reads MrMap issues only.
Pinning is attempted on deployment and manual refresh; if the token cannot pin
the issue, a maintainer can pin it from the issue UI.

For a separate issue-oriented view in [Project 3](https://github.com/orgs/mrmap-community/projects/3),
create a table view named Agent Dashboard, show Title, Agent Status, Agent Runner
and Agent Run, and filter for the active Agent Status options. Agent Run points
to the actual job during an active step, or the enclosing run otherwise.


## Docker runner fleet

See [Docker deployment and migration](docker/runner/README.md). The Docker fleet is the deployed configuration described above. The legacy
Supervisor migration instructions remain available for reference.

## Technical review agent

A second, independent agent identity performs technical reviews of agent pull
requests on the same dispatcher, fleet and prompt transport: it publishes
native reviews (`REQUEST_CHANGES` with inline findings, `COMMENT` on pass)
plus a `MrMap Technical Review` status check, hands confirmed findings to the
existing correction loop, and pauses for a human when findings repeat or the
cycle budget runs out; each such stall also requests a bounded independent
diagnosis instead of pausing silently (see below). No GitHub credential reaches the reviewer model, no
automated approval is posted by default, and the human approval gate is never
replaced. After a recorded review correction (`MrMap-Review: <id>`), the next
independent technical review verifies each eligible open inline conversation
from the configured reviewers against the exact head, including replies and
regression tests. Only explicit, snapshot-matched verification is eligible for
GitHub's native `resolveReviewThread` mutation in the trusted publish job.
Partial, outdated-but-unverified, edited or newly replied-to threads and
unrelated scanner findings remain open. The reviewer's permission and issue
approval/pause gates still apply; resolving a thread never approves or merges
a PR or dismisses a human review. Already-reviewed heads are not automatically
replayed. The role ships disabled; see
[docs/review-agent.md](docs/review-agent.md) for the lifecycle diagram,
configuration and activation steps. The self-healing lifecycle (transient
recovery, stale-status reconciliation and independent diagnosis of stalled
cycles) is specified by [docs/agent-lifecycle-rollout.md](docs/agent-lifecycle-rollout.md),
including its marker contract, staged rollout, rollback and production
backlog outcomes.

## Grounded Docs maintenance

Hosted evaluation fingerprints dependency locks, resolved upstream commits, package and specification content, the build recipe and the server image digest. Scheduled evaluations reuse a matching, unexpired candidate. Manual evaluations rebuild. Deployment is opt-in. The maintenance host independently verifies the successful trusted run and downloaded artifact, stages the candidate, then attempts exclusive access.

```mermaid
flowchart TD
    A[Hosted evaluation on main] --> B{Inputs match validated artifact?}
    B -->|Yes| P[Publish reuse record]
    B -->|No| C[Build, restore and test index]
    C --> D[Publish validated index]
    P --> E[Verify originating run and artifact]
    D --> E
    E --> F{Deployment enabled?}
    F -->|Yes| G[Maintenance host verifies and imports]
    G --> H{Exclusive admission available?}
    H -->|Busy| I[Defer to next evaluation or dispatch]
    H -->|Idle| J[Activate and smoke-test on production network]
    J --> K[Commit or restore, then release gate]
```

```mermaid
flowchart LR
    subgraph GitHubHosted[GitHub-hosted CI]
        PR[PR evaluation]
        Trusted[Protected main evaluation]
        Deploy[Protected main deploy workflow]
    end
    Trusted -->|Run-bound artifact| Deploy
    Deploy -->|Group restricted to workflow and ref| M[Maintenance runner]
    M -->|Local Docker administration| S[Read-only MCP]
    K[Registrar with dedicated App key] -->|Root bootstrap socket| R[Eight coding runners]
    R -->|Private network, no Docker socket| S
    R -->|Inference credential| V[Remote vLLM]
```

The [production runbook](docker/grounded-docs/RUNBOOK.md) covers runner admission, host provisioning, migration, acceptance, retention and recovery.


## Public operation and security

This controller retains separate hosted preparation/publication, local inference,
disposable hosted validation and isolated Grounded maintenance. Public operation
requires the [security and transition gates](docs/public-operation.md). Read the
[publication audit](docs/public-operation-audit-2026-12-15.md) before changing
visibility or enabling automation. Report vulnerabilities according to [SECURITY.md](SECURITY.md).

Controller code is offered under the [MIT license](LICENSE). Existing author
rights and third-party notices remain applicable. The license adds no unverified
copyright-holder claim and does not relicense upstream documentation, container
images, model weights or dependencies. Indexed documentation requires its own
redistribution review.
