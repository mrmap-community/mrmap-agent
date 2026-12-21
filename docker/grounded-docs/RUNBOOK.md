# Grounded Docs production runbook

## Admission and recovery

```mermaid
flowchart LR
    Listener[Registered listener] --> Worker[Worker executable]
    Worker --> Shared[Shared flock for job lifetime]
    Manual[Manual opencode CLI] --> Shared
    Shared --> Ready{Pending transaction?}
    Ready -->|No| Jobs[Concurrent execution]
    Ready -->|Yes| Refuse[Exit before execution]
    Maintenance[Host state-directory lock] --> Import[Verify and import offline]
    Import --> Exclusive[Try exclusive flock]
    Exclusive -->|Busy| Defer[Exit 75]
    Exclusive -->|Acquired| Switch[Verify fleet, recover or switch]
```

Both locks are Linux flock locks on a local persistent filesystem. A fixed root-owned directory contains a single-link, read-only gate inode. The runner mounts the entire directory read-only and checks the device and inode against its root-owned identity file. Never replace, move, back up over, or recreate this directory or gate while any client is attached. The separate exclusive lock on the state directory serializes import, recovery and retention. Preserve the state directory inode too. Eight shared holders can run simultaneously. The worker takes its lock before executing job steps, including jobs from old workflow revisions, review rework, repair and conflict resolution. Manual sessions use the installed opencode executable. The kernel releases an open-file-description lock when its last descriptor closes. The host passes lock descriptors to in-flight Docker commands.

An arriving worker waits during exclusive maintenance. GitHub's listener has an IPC startup timeout, so a newly assigned job can need a retry if admission takes too long. An admitted worker continues to completion. A killed maintenance process leaves a durable pending marker if production might be changing. Job admission then fails until recovery finishes. The host verifies the accepted number of running clients (root-owned, read-only $base/fleet, set during fleet acceptance), accepted image IDs and the read-only gate bind on the private network under exclusive access. An operator must control Docker, host root, runner registration, network membership, image provenance and updates. Only ordinary workflow workers and the wrapped CLI may initiate queries. A deliberately hostile process with host access, a direct HTTP client outside a job, or an operator bypassing the entry points is outside this coordination model.

```mermaid
stateDiagram-v2
    [*] --> Prepared: validated import
    Prepared --> Pending: journal old ID and transaction token
    Pending --> Testing: create candidate, park old, start candidate
    Testing --> Committed: smoke passes, atomically replace history
    Testing --> Restoring: failure
    Pending --> Restoring: restart before commit
    Restoring --> Restoring: restart during rollback
    Restoring --> Ready: restore exact old ID and probe
    Committed --> Ready: clear pending marker
    Ready --> Prepared: next candidate
```

The journal and history are fsynced before continuing. Recovery uses immutable container IDs and the transaction label if create completed before the ID was recorded. A previous service stays stopped with its original mount and configuration. Cleanup after the gate opens removes only retired managed containers and unreferenced recorded import volumes. A legacy adopted container and its volume remain operator-owned. Failed/import-only or deferred candidates can be reused until a later successful maintenance pass collects them. Stopped containers count as volume references. Every invocation recovers pending production state before a new activation. There is no background recovery daemon.

## Provision the protected host

Use a rootful Linux Docker host with persistent local storage, Python 3.11+, Bash, util-linux flock, Docker CLI, GitHub CLI and jq. Use the same Docker daemon for all clients and maintenance. Review and merge through normal branch protection, then install from the accepted main commit. Run administrative commands from that trusted checkout. Keep the existing deployment variable disabled throughout migration.

```bash
repo=mrmap-community/mrmap-agent
base=/var/lib/mrmap-grounded
app=/opt/mrmap-grounded-docs
gh variable set GROUNDED_DEPLOY_ENABLED -R "$repo" --body false
id mrmap-maint >/dev/null 2>&1 || sudo useradd --create-home --shell /bin/bash mrmap-maint
sudo usermod -aG docker mrmap-maint
sudo install -d -o root -g root -m 0755 "$app"
sudo install -o root -g root -m 0644 docker/grounded-docs/{activate.sh,import.sh,import-probe.sh,smoke.sh,hardened.json,candidate.py,lifecycle.py,gate} "$app/"
# First provisioning only. An existing base requires inspection.
sudo mkdir -m 0755 "$base" && (
  set -e
  sudo install -d -o mrmap-maint -m 0755 "$base/state"
  sudo install -o root -g root -m 0444 /dev/null "$base/gate"
  stat -c '%d:%i' "$base/gate" | sudo tee "$base/identity" >/dev/null
  sudo chmod 0444 "$base/identity"
)
sudo -u mrmap-maint bash "$app/gate" check
```

Create the organization runner group `mrmap-maintenance`. Allow only this repository and the selected workflow `mrmap-community/mrmap-agent/.github/workflows/grounded-deploy.yml@refs/heads/main`. Restrict edits to main through branch protection and required review. A runner label alone grants no isolation. If your organization cannot enforce selected-workflow access, leave deployment disabled. The maintenance OS account has Docker-equivalent host privileges. Never run PR code, repository checkout steps or general-purpose jobs on it. The deployment job receives only actions-read and contents-read. The registrar and its App permissions stay on the coding fleet as documented separately. [GitHub runner group access](https://docs.github.com/en/actions/how-tos/manage-runners/self-hosted-runners/manage-access)

On the host, register a **separate organization runner** in that group. Use an organization admin session only to obtain a short-lived registration token. The following installs the current released x64 runner as a service. Start with a fresh maintenance account and directory.

```bash
set -euo pipefail
org=mrmap-community
runner_dir=/home/mrmap-maint/actions-runner
sudo -u mrmap-maint mkdir -m 0700 "$runner_dir"
release=$(gh release view -R actions/runner --json tagName --jq .tagName)
asset=actions-runner-linux-x64-${release#v}.tar.gz
tmp=$(mktemp -d)
gh release download "$release" -R actions/runner --pattern "$asset" --dir "$tmp"
digest=$(gh api "repos/actions/runner/releases/tags/$release" --jq ".assets[] | select(.name==\"$asset\") | .digest")
[[ "$digest" =~ ^sha256:[a-f0-9]{64}$ ]]
(cd "$tmp"; echo "${digest#sha256:}  $asset" | sha256sum -c -)
sudo -u mrmap-maint tar xz -C "$runner_dir" < "$tmp/$asset"
rm -r "$tmp"
token=$(gh api --method POST "orgs/$org/actions/runners/registration-token" --jq .token)
sudo -u mrmap-maint env ACTIONS_RUNNER_INPUT_TOKEN="$token" bash -c 'cd "$1"; shift; exec ./config.sh "$@"' sh "$runner_dir" \
  --unattended --url "https://github.com/$org" --runnergroup mrmap-maintenance \
  --name grounded-maintenance-host --labels grounded-maintenance --no-default-labels
unset token
sudo bash -ec 'cd "$1"; ./svc.sh install mrmap-maint; ./svc.sh start' sh "$runner_dir"
```

## Migrate and accept the clients

Freeze manual submissions and automated dispatch, including retries, smoke and repair workflows. Let queued, waiting and running work drain. Confirm the freeze with all operators before touching the fleet. Inspect repository Actions and each existing Compose project. Capture replica counts, image digests, config directories, profile, pool and the original deployment settings. Keep the network, active MCP and index in place. Disable or disconnect every legacy/Supervisor or ad hoc client that could access it. Only roll out from an accepted main runner-image build.

```bash
gh variable set AGENT_ENABLED -R "$repo" --body false
gh run list -R "$repo" --limit 100 --json workflowName,status,url \
  --jq '.[] | select(.status!="completed")'
gh api --paginate "repos/$repo/actions/runners" --jq '.runners[]|[.name,.status,.busy]|@tsv'
docker network inspect mrmap-grounded-production --format '{{json .Containers}}' | jq
docker ps --filter label=com.docker.compose.service=runner \
  --format '{{.ID}} {{.Label "com.docker.compose.project"}} {{.Image}}'
```

For each existing project set RUNNER_IMAGE in its deployment env file to the reviewed GHCR digest. Preserve its other settings, then run the following with the project's actual name, env file and existing count. Counts across projects must total eight. Use the existing Compose working directory so relative paths resolve correctly.

```bash
: "${PROJECT:?existing Compose project}" "${PROFILE_ENV:?existing env file}" "${REPLICAS:?existing count}"
compose=(docker compose --env-file "$PROFILE_ENV" -p "$PROJECT" -f compose.yaml -f compose.grounded-docs.yaml)
"${compose[@]}" config --quiet
"${compose[@]}" pull runner
"${compose[@]}" up -d --no-deps --scale "runner=$REPLICAS" runner
"${compose[@]}" ps
```

Inspect the production baseline and the eight container IDs on the network. Confirm the only service answering `grounded-docs` is the known-good read-only container, with an internal-only network, a read-only index mount and no published port. The isolated first activation also supports a pre-created internal network with eight migrated clients and a root-approved baseline containing the single word `empty`. For the existing production service use its exact ID as below.

```bash
set -euo pipefail
server=mrmap-grounded-production
docker inspect "$server" | jq '.[0] | {Id,Mounts,NetworkSettings,Args}'
docker network inspect "$server" | jq -e '.[0].Internal'
sudo -u mrmap-maint bash "$app/smoke.sh" "$server"
docker inspect -f '{{.Id}}' "$server" | sudo tee "$base/baseline" >/dev/null
mapfile -t clients < <(docker network inspect "$server" | jq -r --arg server "$server" \
  '.[0].Containers|to_entries[]|select(.value.Name!=$server)|.key')
test "${#clients[@]}" -eq 8
for id in "${clients[@]}"; do
  docker inspect "$id" | jq -e --arg b "$base" '.[0] | (.Mounts|any(.Source==$b and .Destination==$b and .RW==false)) and (.Mounts|all(.Destination!="/var/run/docker.sock"))'
  docker exec --user 1001 "$id" /opt/mrmap-runner/gate check
  docker exec --user 1001 "$id" opencode --version
  docker inspect -f '{{.Image}} {{.Config.Image}}' "$id"
done
# Match each reported image against the reviewed digest before recording IDs.
docker inspect -f '{{.Image}}' "${clients[@]}" | sort -u | sudo tee "$base/images" >/dev/null
sudo install -o root -g root -m 0444 "$base/identity" "$base/accepted"
```

Dispatch a smoke job per unique runner label and exercise normal, review/repair, conflict and manual paths. Confirm each obtains the shared lock with `lslocks` on the host and verify a competing exclusive lock exits 75. Check each provider's model selection and actual versioned MCP retrieval. Resume the previous dispatch settings after acceptance.

## Initial activation and automatic deployment

Request a manual evaluation on trusted main. Wait for successful restored-index validation. Use its numeric run ID. For host CLI import or activation, supply a short-lived read-only repository token to the maintenance account. Read it without echo and avoid shell tracing.

```bash
gh workflow run grounded-docs-eval.yml -R "$repo" --ref main
gh run list -R "$repo" --workflow grounded-docs-eval.yml --branch main --limit 5
: "${RUN_ID:?successful evaluation run ID}"
gh run watch "$RUN_ID" -R "$repo" --exit-status
read -rs -p 'Repository actions-read token: ' GH_TOKEN; echo
export GH_TOKEN
sudo --preserve-env=GH_TOKEN -u mrmap-maint bash "$app/import.sh" "$RUN_ID"
sudo --preserve-env=GH_TOKEN -u mrmap-maint bash "$app/activate.sh" "$RUN_ID"
unset GH_TOKEN
sudo -u mrmap-maint cat "$base/state/history.json" | jq
docker inspect -f '{{.Id}} {{.State.Running}} {{json .Mounts}}' "$server"
```

After review of the host tests, runner group restrictions, successful activation and rollback exercise, enable the variable explicitly. An unchanged scheduled evaluation publishes a pointer to the validated source run, allowing a deferred deployment to retry. Expired candidates require a fresh evaluation. To retry immediately, dispatch the deployment workflow with the source run ID.

```bash
gh variable set GROUNDED_DEPLOY_ENABLED -R "$repo" --body true
gh workflow run grounded-deploy.yml -R "$repo" --ref main -f run_id="$RUN_ID"
```

## Failure recovery and manual rollback

```bash
gh variable set GROUNDED_DEPLOY_ENABLED -R "$repo" --body false
sudo -u mrmap-maint bash "$app/activate.sh" recover
previous=$(sudo -u mrmap-maint jq -er .previous "$base/state/history.json")
sudo -u mrmap-maint bash "$app/activate.sh" rollback "$previous"
sudo -u mrmap-maint jq . "$base/state/history.json"
```

Exit 75 indicates contention. Retry when jobs finish. If the service changed and pending.json exists, restore the maintenance runner, verify the same lock namespace and run `recover`. Recovery can also run on the next deployment. An unsuccessful restoration or smoke keeps admission closed. Inspect the journal, history, container IDs, mount references, network aliases and container logs. Restore host configuration, network membership or availability of the recorded container before retrying. Never clear a pending marker to admit work. A pre-migration `mrmap-grounded-production-rollback` container or unexpected ID needs operator reconciliation with the previously known-good service before baseline adoption. Keep a backup of the index and host state for disk loss, which exceeds process-crash recovery.

Download, manifest and staging failures leave the active service available. Retry the same trusted run after correcting credentials, disk capacity or registry access. Inspect a colliding unmanaged volume with `docker volume inspect NAME` and `docker ps -a --filter volume=NAME`. The importer allocates a separate managed volume when a legacy volume already has the candidate name. If a previously recorded volume changes ownership, it refuses reuse or deletion. Production smoke failures restore the old ID and probe it. For image downgrade or namespace repair, disable deployment, drain the fleet, revoke the acceptance file, and repeat migration verification before reenabling. Never stop a busy client as part of deployment.
