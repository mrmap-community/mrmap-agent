# Self-hosted dispatcher watchdog

GitHub's cron remains the primary timer, and native workflow completion remains
configured. The watchdog is an independent fallback, not an Actions runner:
it polls every five minutes and requests only `agent.yml` on `main` when no
dispatcher has been created for at least 20 minutes and no dispatcher is active.
It never selects issues, starts workers directly, sets retry inputs, changes
labels or repairs GitHub settings. The existing dispatcher concurrency lock,
approval gates, storm protection and worker admission remain authoritative.

## Provision once per fleet (not once per runner profile)

1. Create a **dedicated GitHub App** installed on **only** the private controller
   repository `mrmap-community/mrmap-agent`. Repository permissions:
   **Actions: read/write**, **Variables: read-only**, mandatory Metadata: read.
   No Contents, Administration, Issues or Pull requests write permissions.
   Do not grant the App branch/ruleset bypass or reuse the runner registrar,
   publisher, reviewer or relay App. Actions write is repository-wide at GitHub;
   the watchdog code restricts its own requests to the dispatcher workflow.
2. Generate its private key and store it on a trusted host in
   `runtime/watchdog.pem` owned by the container's mapped root UID, mode 0600.
   Record the App client ID and installation ID. Do not mount the secret into any
   runner service. The watchdog uses short-lived installation tokens.
3. Ensure `AGENT_ENABLED` is a repository Actions variable (not only an
   organization/environment variable). Missing, unreadable or non-true values
   prevent dispatch. The existing workflow also rechecks the pause gate.
4. From the trusted, reviewed main checkout, copy the example and fill values
   using the existing tested runner image digest (Python and OpenSSL are already
   present). Keep the checkout and configuration inaccessible to agent jobs.

```sh
cp docker/watchdog/watchdog.env.example runtime/watchdog.env
chmod 600 runtime/watchdog.env
docker compose --env-file runtime/watchdog.env -f compose.watchdog.yaml config --quiet
docker compose --env-file runtime/watchdog.env -f compose.watchdog.yaml up -d
docker compose --env-file runtime/watchdog.env -f compose.watchdog.yaml logs -f watchdog
```

The default is **observe**, with no mutation. With automation enabled and no
dispatcher for 20 minutes the log should say `would dispatch (observe only)`.
After verifying this, set `WATCHDOG_MODE=dispatch` in the same env file and
re-run the up command. Check Actions for a new `Discover agent work` run on
main triggered by the dedicated App, then confirm normal worker admissions.
Disable with `docker compose --env-file runtime/watchdog.env -f
compose.watchdog.yaml stop watchdog` (one line) or set `AGENT_ENABLED=false`
to stop automated admission throughout the factory.

## Failure behavior

The watchdog checks all active dispatcher statuses, backs off on rate limiting,
and records an attempt in a dedicated Docker volume **before** sending a single
POST. A timeout or restart does not cause immediate replay; it checks history
again after the 20-minute cooldown. A successful response means GitHub accepted
the wakeup, not that workers ran. Do not delete the state volume during normal
restarts. An API outage, disabled workflow, full queue or unhealthy runner fleet
cannot be fixed by the watchdog. It does not cancel stuck runs or bypass pauses.
Run one instance globally; if a GitHub schedule fires concurrently, the existing
`mrmap-dispatch` concurrency and candidate locks serialize/deduplicate discovery.
