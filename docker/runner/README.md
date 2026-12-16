# Docker runner fleet

A single Compose runner service scales horizontally. The registrar holds a
dedicated GitHub App key and calls only repository runner endpoints. Its
root-only Unix socket is not exposed over TCP; the root bootstrap switches to
the unprivileged runner user for registration and every job. Do not enable
privileged mode, mount the Docker socket, enable sudo, or give agent jobs
publishing/administration credentials. GitHub-hosted jobs still validate patches.

Production runs eight replicas. Every new image requires a host admission directory before registration, including pilot profiles. Provision it and follow the eight-runner migration in the [Grounded Docs production runbook](../grounded-docs/RUNBOOK.md). The five-runner Supervisor cutover below records the earlier migration.

## One-time provisioning

- Create a dedicated GitHub App installed ONLY on the private repository
  mrmap-community/mrmap-agent; Repository permissions: Administration: read &
  write (required by GitHub for runner registration/removal), Metadata: read.
  No contents, PR or organization write permission. Do not reuse the existing
  controller or publishing app. Administration is powerful; protect the key.
- Generate a private key, record App client ID and installation ID. Keep the key
  in runtime/registrar.pem (root-owned 0400 on a conventional rootful Docker
  host, registrar only). The registrar drops all capabilities, so its mapped
  UID must own and be able to read the key; check UID mapping on rootless or
  user-namespace-remapped hosts. The host is trusted.
- Copy .env.example to .env, set IDs and the tested published image digest.
  Do not put secret values in Git. For a private GHCR image authenticate the
  Docker host with a packages-read credential; do not mount it into runners.
- Create runtime/opencode/ from the effective **delegated** /etc/opencode
  configuration (including local agent instructions), and runtime/opencode-user.json
  from one representative runner's user config. Compare all five legacy
  profiles first; preserve build/repair/compaction model settings and
  instructions. Do not blindly copy the host administrator's config, auth
  stores, GitHub login, credential-bearing MCPs or shell history. Disable
  credential-bearing GitHub/Postgres/SonarQube and other privileged MCPs in
  every merged configuration layer. Preserve documentation MCPs and project
  skills. Remove unnecessary absolute /home/runner01 paths; use /home/runner
  or /etc/opencode. Keep version updates disabled in the shared config.
- Create runtime/runner.env (can be empty) with only required vLLM/provider and
  proxy settings. Inference credentials must be scoped to inference; agent
  jobs can read them. Host config must be readable by the image's runner UID,
  but never world-readable if secret-bearing. Preserve host-only permissions.
- Bind sources are resolved on the Docker daemon host, not necessarily the
  Docker client environment. Verify paths and vLLM/DNS/proxy access from the new
  network. No incoming network connections are required.

## Pilot

Start one runner with the default pool mrmap-agent-pilot. The production
workflows require mrmap-agent; the pilot does not carry that label.

~~~sh
docker compose pull
docker compose up -d --scale runner=1
docker compose ps
docker compose logs runner
~~~

Find the unique name/label (mrmap-runner-docker- plus the default container
hostname) in the logs and in repository Settings > Actions > Runners. Run
Test Agent Setup with pool mrmap-agent-pilot, runner_labels a JSON array
containing that name, first with mcp_rollout false then true. The default
["opencode"] tests one available runner; to test all N use the unique labels
for each replica, not N copies of the common label. Legacy labels runner01
through runner05 still work in the production pool.

Before production, verify no privileged MCP or authenticated gh CLI is
visible, OpenCode model/profile context settings and instructions match the existing installation,
documentation MCP/skills smoke passes, and the runner user cannot access
the registrar socket, key, Docker daemon or sudo. Verify two replicas have
different names/cache/state. Test normal restart, down, scale-up and stale
registration recovery. The draft must not be merged based on mocks alone.

## Cutover and daily operation

After a successful pilot and explicit operator approval, pause dispatch by
setting AGENT_ENABLED=false. Also stop manual dispatches and wait for all
active AND queued/waiting controller work to finish or explicitly cancel
queued work. Existing batch runs can still enqueue matrix jobs. Verify each
runner is idle in GitHub Settings and all relevant workflow runs are drained;
Compose itself is not job-aware. Do not stop or recreate busy runners.

Stop only the legacy Supervisor runner processes after recording their
configuration; leave legacy accounts and state intact as a rollback option.
Set RUNNER_POOL=mrmap-agent in .env, then recreate the Docker fleet:

~~~sh
docker compose up -d --scale runner=5
docker compose ps
docker compose logs -f runner
~~~

Verify registration, then manually dispatch one approved MrMap issue and check
patch/validation/repair/publish end-to-end before re-enabling automatic dispatch.
Scale up with docker compose up -d --scale runner=X. For scale-down, image or
configuration changes, drain first as above. Explicitly repeat --scale runner=X
on up; the Compose default is ONE pilot instance, not the previous fleet size.
AGENT_PARALLEL limits matrix concurrency; AGENT_BATCH limits discovered tasks
(default 10, controller caps at 20). Adjust these only after measuring the
configured inference endpoints; increasing containers alone may not increase throughput.

The dashboard reports active assignments without pretending to know total
registered capacity; Project 3 stores the new runner name in its text field.
The five legacy runner issue labels are retained only for reconciliation,
not expanded into unbounded labels for Docker identities.

## State, updates and rollback

Each replica owns anonymous cache and OpenCode data volumes. They survive
ordinary restart and Compose recreation, but down/scale-down may orphan them;
anonymous volumes are not automatically attached to a later up. Record IDs
with docker inspect, back up relevant state separately and avoid down -v.
The Git cache is rebuildable. Runner registration is rebuilt for the same
container hostname on start; a replacement has a new name. The registrar
normally deletes the exact idle registration on stop; if termination is
abrupt or GitHub reports busy, manually inspect offline stale entries and
delete only confirmed inactive Docker runners. Never delete legacy entries
as part of automated cleanup.

Image CI builds on GitHub-hosted runners and publishes commit SHA tags from
main only. Pin the resulting digest in .env. To update, drain and use
docker compose pull followed by docker compose up -d --scale runner=X.
Runner auto-update is disabled: keep the base digest current within GitHub's
supported update window. OpenCode and Node versions are pinned in Dockerfile. The final image uses the
same Ubuntu/.NET runtime-deps family as the official runner and copies only its
runner binaries, bundled action runtimes and required scripts. Node Bookworm is
a donor stage only. Docker CLI, buildx, Kubernetes hooks and sudo are not shipped.
CI records local uncompressed image size and checks the runner executable.
Update centrally after regression tests. The .NET runtime base tag, Node image
tag, apt dependencies and transitive npm resolution still need digest/lock
review for full bit-for-bit reproducibility. Runtime config is read-only to jobs; changes
require controlled restart. Persist/backup runtime config and credentials
securely, not in GHCR.

Rollback: disable dispatch, drain the fleet, stop Docker runners with
docker compose stop runner, restart the unchanged legacy Supervisor workers,
verify registration and restore the old concurrency/dispatch settings. The
existing production workflow routing and trusted patch boundary are unchanged.


## Development tooling contract

The runner is a development/analysis worker, not a second application stack.
It includes Git, gh (unauthenticated), Bash, curl, jq, ripgrep, standard
filesystem/process/archive tools, Python 3 with pip/venv, PyYAML/lxml, Node/npm/npx,
gettext, make, shellcheck, the pinned ORM Lens MCP virtualenv at
~/.venvs/orm-lens, the pinned Playwright MCP package and Chromium with
its OS dependencies. Browser files are shared through immutable image layers;
the MCP defaults to Chromium via PLAYWRIGHT_MCP_BROWSER. The delegated project
MCP allowlist contains only ORM Lens and Playwright; the read-only, exact-version
Grounded Docs server is supplied by the host. Context7 and MUI MCP are retired.
Before a new production rollout, drain workloads, remove any retired server entries
from local user/system overrides without touching credentials or the Grounded Docs
server, and apply the additional named denies from the system-policy example.
Merge both `grounded_docs_fetch_url` denies from the example into the mounted
system profile (permission plus tool policy). Do not replace credentials or the
Grounded Docs server entry. Updating this repository alone cannot update a bind
mount. A connected server can still advertise six tools, but the model-facing
catalog must exclude `fetch_url`. The five native OpenCode 2.5.1 automation
entries are recognized only in inventory. Calling them fails the smoke check.
Run `smoke.yml` with `mcp_rollout=true` on each runner. Tool diagnostics can
also run in the same dispatch. The three checks report only exit codes and time:

- Catalog: the loopback provider checks direct tools on every request.
  With OpenCode 2.5.1 Code Mode, it requests two read-only inventories using
  the built-in paginated `search` inside `execute`. It waits three seconds
  before the first call for MCP startup. No discovered function is invoked.
  A forbidden tool fails either snapshot. The final snapshot must include both
  docs functions, ORM Lens and Playwright. No request is forwarded or logged.
  Codes 11–17 mean disallowed tool, missing docs tools, missing ORM/Playwright,
  policy/config drift, unsupported provider/no tool request, CLI failure, or
  incomplete/invalid Code Mode evidence. The inventory is a startup snapshot.
- Docs: the active index is queried directly for pinned Django, MUI and
  React Admin versions. Codes 20/21/22 mean initialization, version or search
  mismatch. This check can run even if inventory fails.
- Integration: after both checks pass, the real model must complete version
  lookup and search for each pin and load the react-admin skill. Codes 31–36
  mean CLI/event error, unexpected direct tool, incomplete call, missing/wrong skill,
  version/order mismatch or incomplete coverage. The CLI's structured
  `state.metadata.metadata.toolCalls` records are checked for nested calls.
  Only the first completed execute after skill loading and before any lookup
  may report an unknown tool or unexpected-token syntax error with an explicit
  empty call list. It contributes no evidence. All pinned lookups and searches
  must still succeed. Repeated errors and failed nested calls fail the check.
  Completed local `read`, `grep` and `glob` calls are optional at any point.
  They cannot replace a lookup, a versioned search or the skill. Validation
  continues through the final event. Codes 37/38/39 flag an edit or write,
  a shell call, or another unexpected nested call. These are post-run checks,
  not access grants or preventative controls. Neither JavaScript source nor
  prose counts as evidence of a docs call.

Timeouts return 40 or 124. Code 41 indicates a probe exception (including
unexpected JSON, file or transport errors). Diagnose locally without publishing
raw data. Missing indexed
versions fall back to installed source/tests for ordinary tasks, not another MCP.

MrMap's backend and frontend production-matching toolchains (currently
Python 3.15/Alpine with GDAL/GEOS/PostGIS and Node 26/Alpine) and full Django,
Behave, Vitest, migration/lint and translation validation still run in the
existing trusted GitHub-hosted Docker jobs. Do not equate the agent's Python
or Node version with the project's runtime; project dependencies are not
globally installed in the runner. No host Docker socket, authenticated gh,
database credentials or publishing keys. The agent can run offline scripts,
static analysis and browser checks against explicitly reachable test targets.
A fully local MrMap stack would need separately isolated infrastructure and
is outside this fleet's security boundary.

Keep the MCP version pins synchronized with MrMap's opencode.json and validate
the actual effective legacy tool inventory/config before cutover. CI tests
command availability, Python venv and package imports, ORM Lens installation,
the Playwright MCP CLI and launching a real headless browser as runner.


## Multiple independent model profiles

No rebuild and no additional Compose YAML is required. Each pool uses its own
Compose project, configuration directory, private registrar socket and
anonymous runner volumes. A registrar instance per project intentionally
keeps lifecycle operations independent; the same dedicated App key may be
mounted into each registrar, never the workers.

For each profile copy `compose.env.example`, `runner.env.example` and
`opencode-user.json.example` from `docker/runner/profile/` into
`runtime/<profile>/` (remove the `.example` suffix), and create its
opencode/ system config directory containing the reviewed common instructions
and security settings. Set the profile name, config directory, image digest
and registrar IDs in compose.env; set LLM_BASE_URL, exact served model ID,
scoped LLM_API_KEY and model selectors in runner.env. The example uses native
OpenCode {env:...} string substitution and a stable local/coder catalog ID.
Use your actual model limits in opencode-user.json (numeric context/output
fields are not string substitutions). For an unauthenticated endpoint omit
apiKey in JSON. Advanced provider/model/agent/compaction configuration remains
fully customizable through the per-profile JSON or system configuration.
Review system config precedence; do not retain conflicting managed provider
or model definitions. Never put secrets into Git or the registrar env file.

Copy `docker/runner/profile/opencode-system.json.example` to
`runtime/<profile>/opencode/opencode.json` (merge its rules if that file
already exists). This OpenCode V2 system config is mounted read-only and
denies GitHub, Postgres, SonarQube, Context7 and MUI MCP plus the MUI Recipes
`generateReactCode` tool. Its explicit tool permission hides the codegen
tool while the policy denies invocation. Use Grounded Docs for MUI. Do not configure `MUI_RECIPES_API_KEY` in delegated profiles.
The mounted system directory must be traversable by UID 1001 and the
secret-free policy and instructions readable (directory 0755, files 0644).
Verify inside each runner as UID 1001; never relax credential-file modes.
Production Docker work and both repair paths fail closed if the required
system policy rules are missing, unreadable or writable by the job user.
A matching file is a configuration check, not proof of enforcement.
These policies are defense in depth, not an OS/network sandbox. Drain the
pool before changing configuration and validate the actual tool catalog in
a new smoke session. Apply equivalent rules to any remaining legacy workers.
Smoke checks are integration evidence, not an independent security attestation. Persistent workers share the runner account, local
session/cache state and inference credentials between jobs on that worker.
Use only trusted, maintainer-approved tasks and controlled workflow access;
do not schedule untrusted PR workflows or treat the worker as an adversarial
multi-tenant sandbox. Restrict its network access to needed services.

Start e.g. five provider-a and three provider-b runners (pilot by default):

~~~sh
docker compose -p mrmap-provider-a --env-file runtime/provider-a/compose.env up -d --scale runner=5
docker compose -p mrmap-provider-b --env-file runtime/provider-b/compose.env up -d --scale runner=3
~~~

For each project use the same -p and --env-file on every command, including
logs, ps, updates and shutdown. Drain before scaling down or changing config.
No fixed number of profiles or replicas is required. Keep secrets in
host-only runner.env files; env values are visible to the agent processes
and Docker administrators. Restrict inference credentials and network access.

All production pools have the normal routing labels and GitHub assigns
available workers; the controller does not implement weighted or guaranteed
model routing. The label mrmap-profile-<name> permits targeting a profile
in smoke tests (use runner_labels ["mrmap-profile-provider-a"] for one runner).
A separate pilot pool cannot take production jobs. Smoke role selection tests
build and repair individually. Model selection precedence per workflow:
MRMAP_RUNNER_BUILD_MODEL or MRMAP_RUNNER_REPAIR_MODEL, then MRMAP_RUNNER_MODEL,
then legacy repository defaults. Logs print profile and selected catalog ID,
not credentials. Agent submodels, compaction and variants remain controlled
by the profile's OpenCode config. GitHub's AGENT_PARALLEL/AGENT_BATCH still
limit aggregate dispatch. Separate model-aware scheduling and model
benchmarks are not implemented by this change.

Before enabling each profile, validate the actual endpoint /v1/models,
tools capability, selected model and limits in OpenCode, and run a real
isolated LLM/MCP smoke. The template is not proof every endpoint supports
tool calls or the configured context length.

### Optional reasoning profile

For an OpenAI-compatible endpoint that accepts `reasoning_effort`, use
[the reasoning example](profile/opencode-user-reasoning.json.example) as
`runtime/<profile>/opencode-user.json` in place of the generic example.
For an existing deployment, merge the relevant settings and preserve local
instructions and security policies. Keep the system config described above.

All four aliases use the same served model. Set these selectors in the
profile's local `runner.env` so repair jobs use their own limits:

```dotenv
MRMAP_RUNNER_MODEL=local/build
MRMAP_RUNNER_BUILD_MODEL=local/build
MRMAP_RUNNER_REPAIR_MODEL=local/repair
```

OpenCode selects the compaction and explore aliases via `agents`. The
example sets `body.reasoning_effort` to `medium` for build and repair and
`low` for compaction and explore. It leaves sampling to the endpoint.
Adjust token limits to the served model before use.

With OpenCode 2.5.1, a local mock received the expected effort for each
explicitly selected alias. Verify backend support separately. Keep the
endpoint, model ID and scoped key in the local environment. Avoid posting
debug dumps, authorization headers or request bodies.

## Isolated eight-worker development benchmark

The existing Test Agent Setup workflow also accepts development_load=true
and load_profile=<profile>. This always routes to mrmap-agent-pilot,
ignores the production queue and AGENT_PARALLEL, and runs eight distinct
Python repair exercises concurrently (maximum eight jobs). Use eight idle
pilot workers with the selected profile label. The fixed public MrMap
revision is exported into separate disposable repositories; each exercise
removes one existing function body, proves the original tests pass and the
regression fails, then asks OpenCode to reconstruct the implementation.
The final gate requires a successful agent exit, the unchanged baseline
commit, exactly the intended source-file change and a passing original test
suite. Nothing is pushed to MrMap and no publishing job or app token is used.

~~~sh
gh workflow run smoke.yml --repo mrmap-community/mrmap-agent \
  --ref infra/docker-runner-fleet -f development_load=true -f load_profile=provider-a
~~~

Compare success counts, elapsed times, individual lifetime memory peaks and
host cgroup deltas (memory.events, memory.pressure, swap) before and after the
run. The test exercises real source-code edits with deterministic acceptance,
but the seeded regressions are not current production issues. The standalone
Python tooling does not exercise the complete Django/React dependency stacks,
sustained browser sessions or force compaction. These results are a pilot
capacity signal, not a proof of maximum resource requirements.

## Automatic update preparation

The stable GHCR tag is a discovery channel, not a Compose deployment pin.
Main image CI transfers the exact locally tested image to the publishing job;
publication must not rebuild it. Resolve stable to a digest before deployment.
An outdated main run does not advance stable. If main advances during an image
build, dispatch the image workflow on current main to refresh the channel.

Automatic host replacement is deliberately not enabled yet. The current
bootstrap forwards SIGTERM to the listener process group; stopping a busy
container can interrupt its job. A GitHub busy=false observation alone is
not a drain protocol. Before enabling automatic updates, prove on the pilot
pool that job acceptance can be stopped atomically and that accepted jobs
finish before container replacement. Preserve anonymous state volumes and
previous image digest; verify registration and smoke results before advancing.
Keep host update privileges separate from agent containers. Do not mount the
Docker socket or expose registry/registrar credentials to jobs. Until the
pilot proves safe draining, use the existing manual drain procedure.


## Protected organization registration

Production uses `RUNNER_REGISTRATION_SCOPE=organization` in both registrar and
runner environments. The GitHub App needs organization self-hosted-runners write;
its installation token requests only that permission. The compatibility default
`repository` uses administration write restricted to this controller repository.
Do not use repository registration for public production.

Create `mrmap-production` with selected repository access limited to
`mrmap-community/mrmap-agent` and selected workflow definitions limited to
`.github/workflows/{task,preflight,smoke}.yml@refs/heads/main` (three explicit
entries, not a wildcard). Keep public access off until the separate publication
security gates are satisfied. Registration explicitly names this group; the
registrar cleans only group ID 4 and verifies the exact generated container name.
There is no `--replace`: a collision fails instead of replacing another runner.
Cleanup refuses busy or online runners; a not-yet-offline registration is left
for operator inspection. The root socket and Linux peer-UID check remain the
only registrar transport; do not share the registrar key with runners.

Task inference uses a fixed `runs-on.group` mapping. Recovery has its own hosted
job and never selects a group through a user-supplied expression. Runner-group
workflow restrictions apply to directly defined jobs, including reusable
workflows; both caller context and callee definition must be trusted.

Before rollout, compare both configured group name and ID with GitHub, verify
selected repositories/workflows, build the image, run registrar/UID-drop probes,
and test one deliberately isolated pilot. The live audited fleet has four
production replicas as of 2026-12-15; scale is an operator setting. For rollback,
drain workloads first and keep automation disabled. Restore a tested image and
registration scope only while the repository is private; never recreate
unprotected repository runners for an already public controller.
