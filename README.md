# mrmap-agent

## Event-driven dispatch

MrMap's trusted relay sends the constant `mrmap-agent-wakeup` repository dispatch
event to this repository. It carries no task, branch, revision or authorization.
Both MrMap Agent and Agent status listen to it on the default branch. The
existing discovery logic independently checks approved issues, dependencies,
reviews, current head, CI completion and retry limits; a wakeup never bypasses
those checks or the AGENT_ENABLED / AGENT_STATUS_SYNC switches.

Batch wakeups share the existing mrmap-dispatch concurrency group with the
hourly catch-up scan. GitHub may replace a pending scan with a newer wakeup:
this is intentional, because every scan reads current state for all approved
issues rather than processing a specific payload. Active runs are not
cancelled. Manual single-issue dispatch and the per-issue task lock are
unchanged. A batch that is already running can delay the next scan.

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
5. Rollback: disable the relay variable and restore the old schedules if needed.

No runner network or inbound webhook changes are required.

## Agent Control Center

Open the [runner dashboard](https://github.com/mrmap-community/mrmap-agent/issues/10)
for the current assignments, issue titles, elapsed job time and direct job logs.
The dashboard includes other active tasks, approved issues without visible active
runs and issues with failure/pause labels. It is an operational snapshot, not an
eligibility check or a live log stream.

The dedicated [Agent Control Center workflow](https://github.com/mrmap-community/mrmap-agent/actions/workflows/dashboard.yml)
refreshes the single issue on agent workflow events, wakeups and every 15
minutes, best effort; it also supports a manual refresh. It runs on GitHub-hosted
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


## Docker runner fleet (pilot)

See [Docker deployment and migration](docker/runner/README.md). The existing
Supervisor fleet remains supported during the migration; Docker runners use the
same production labels only after an explicitly approved cutover.
