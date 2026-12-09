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
3. Enable AGENT_EVENT_DISPATCH_ENABLED in the MrMap agent-dispatch environment.
   Run the relay manually from develop to verify receipt, then verify an
   approved issue / CI completion triggers discovery and status without a cron.
4. Keep AGENT_ENABLED, AGENT_CI_REPAIR and AGENT_STATUS_SYNC configured as before.
   The schedules at minute 17 and 23 each hour are catch-up only.
5. Rollback: disable the relay variable and restore the old schedules if needed.

No runner network or inbound webhook changes are required.
