# Technical review agent

The review agent is a second, independent agent role in this controller. It
performs a technical code review of pull requests that the build agent opened
in `mrmap-community/mrmap`, publishes the result as a native pull request
review, and hands confirmed findings back to the existing correction loop
until the change is technically clean and ready for human review.

It reuses the existing architecture end to end: the same dispatcher, wakeup
relay, admission fences, encrypted prompt transport, Docker runner fleet and
dashboard. There is no polling, no database and no additional service.

The role is disabled by default. Nothing runs until a maintainer sets the
repository variable `AGENT_REVIEW_ENABLED=true`, and turning the global
`AGENT_ENABLED` off disables the reviewer as well.

## Why a second GitHub identity

GitHub rejects a review from the author of a pull request
(`422 Can not approve/request changes on your own pull request`; verified
empirically with the deployed `mrmap-opencode[bot]` identity). All agent PRs
are authored by the build App, so the reviewer needs its own GitHub App
installation with `Pull requests: write`, `Statuses: write` and `Issues: write`
(the last one only to post the pause notice). The reviewer identity is
configured with `AGENT_REVIEW_BOT_LOGIN` and must be added to
`AGENT_REVIEWERS` so that the correction agent reacts to its
`CHANGES_REQUESTED` reviews.

## Components

| Path | Role |
| --- | --- |
| `automation/review.py` | Candidate selection, dispatch, admission fence, prompt preparation, result validation and publication |
| `prompts/review-v1.md` | Versioned reviewer prompt; defines the `REVIEW_OUTPUT` JSON contract |
| `.github/workflows/review.yml` | Reusable worker: `prepare` (hosted, App token) → `work` (self-hosted fleet, no credentials) → `publish` (hosted, App token) |
| `.github/workflows/review-work.yml` | Dispatch wrapper carrying the run identity `Review PR #N [key] issue #N retry=R` |
| `automation/agent.py` | Dispatcher wires `review.reservations()` / `review.dispatch_scan()` after build dispatch |
| `automation/status.py` | Derives `review_state()` and overlays the four review labels |
| `automation/dashboard.py` | Review board rows and the per-PR review table |

## Lifecycle

A PR becomes a review candidate only when it is open, non-draft, produced by
the permitted build identity against a permitted base, its issue is open and
carries `agent: approved` without `agent: paused`, and all required CI checks
and workflow runs for the head SHA completed successfully. Each candidate is
identified by a 64-hex candidate key over PR, issue, head SHA and issue
revision, so a head commit is reviewed exactly once and every new commit
starts exactly one new cycle.

```mermaid
sequenceDiagram
    participant H as Maintainer
    participant M as mrmap (GitHub)
    participant D as Dispatcher (agent.yml)
    participant W as review-work.yml → review.yml
    participant R as Docker runner (no token)
    participant P as publish job (agent-github)

    H->>M: applies "agent: approved"
    M-->>D: wakeup relay / 15-min catch-up
    D->>D: review.candidate(): green CI, unreviewed head, cycle budget
    D->>W: workflow_dispatch(pr, issue, candidate_key, retry_of)
    W->>W: per-PR concurrency lock + admission fence (second check)
    W->>M: prepare: revalidate, encrypt prompt (review-v1.md)
    W->>R: work: OpenCode review with encrypted prompt, no GitHub credential
    R->>R: schema-validate review.json, gitleaks scan, clean-tree check
    R-->>P: encrypted prompt + scanned review.json artifact
    P->>M: re-check head SHA and pause label, then post native review
    P->>M: "MrMap Technical Review" commit status + labels
    M-->>D: review events wake the dispatcher
    D->>W: correction build task (review_ids from AGENT_REVIEWERS)
    Note over M,H: new commit → re-review; pass → ready for human review;<br/>repeated findings or exhausted cycles → pause for a human
```

Publication uses only the native review APIs: `REQUEST_CHANGES` with inline
comments for blocking findings (P0/P1), `COMMENT` for advisory notes
(P2/P3/pass), and the commit status context `MrMap Technical Review`
(success/failure) for machine-readable state. Plain issue comments are never
used as a substitute for a review.

## Human gate

The technical pass never replaces the human approval:

- `AGENT_REVIEW_APPROVE` defaults to `false`. A passing review posts a
  `COMMENT` review plus a successful status check; it never posts `APPROVE`.
  The `develop/**` ruleset in mrmap requires exactly one approving review, and
  CODEOWNERS only covers `.github/**`, so an automated `APPROVE` could
  satisfy that gate — it is therefore opt-in only and must stay off for
  `develop/**` protection.
- Nothing merges, closes or labels anything as merged; the reviewer token has
  no contents write permission and no merge path exists in its workflows.
- The reviewer never edits code. Findings are handed to the existing build
  agent through `agent.review_ids()` (reviewer login in `AGENT_REVIEWERS`,
  deduplicated by `MrMap-Review: <id>` commit trailers).

## Race freedom and loop protection

- The dispatcher reserves PRs and issues of all active review runs
  (`review.reservations()`) and excludes them from build dispatch, and vice
  versa; a per-PR `concurrency` lock plus the admission fence inside
  `review-work.yml` re-verify the candidate key and reject duplicate or stale
  runs, including after failures (explicit maintainer retry only).
- Before publishing, the hosted job re-reads the PR: if the head SHA changed
  or the issue gained `agent: paused`, the result is discarded.
- Loop guard: any reviewer-marked review at the current head SHA suppresses a
  new candidate; the number of marked reviews counts cycles and is capped by
  `AGENT_REVIEW_MAX_CYCLES` (default 3). If a review repeats the same finding
  fingerprints as a previous cycle, or the budget is exhausted, the issue is
  paused (`agent: paused`) with a comment explaining how a human resumes.

## Marker contract

State is derived from native GitHub data, not from hidden bookkeeping:

- Review body: `MrMap-Review-Commit: <40-hex sha>` plus
  `<!-- MrMap-Review-Meta: {json} -->` (verdict, model, cycles, per-priority
  counts, fingerprints).
- Inline comments: `<!-- MrMap-Finding: <16-hex fingerprint> -->` for
  deduplication and repetition detection.
- Commit status context: `MrMap Technical Review`.
- Presentation labels (derived, never authoritative):
  `agent: changes requested`, `agent: technical review passed`,
  `agent: ready for human review`, `agent: review failed`; pausing reuses the
  existing `agent: paused`.

## Model output containment

No GitHub credential ever reaches OpenCode: the `work` job has
`permissions: {}`, no environment, and refuses to start if `gh auth token`
succeeds or a code-generation credential is present. The prompt is delivered
as an encrypted envelope (same transport as build tasks) and scanned by the
publication gate; the model's `review.json` is schema-validated (verdict,
priority, path inside the diff, line ≥ 1), clamped toward safety (blocking
findings force `changes`), gitleaks-scanned, and @mentions are neutralized
before anything is published. Malformed or failed model runs post only a
failed status check — never a review.

## Configuration

Repository variables (mrmap-agent):

| Variable | Default | Meaning |
| --- | --- | --- |
| `AGENT_REVIEW_ENABLED` | unset (off) | Master switch for the reviewer role |
| `AGENT_REVIEW_BOT_LOGIN` | `mrmap-review-bot[bot]` | Reviewer App login used for marker filtering |
| `AGENT_REVIEWERS` | unset | Comma-separated reviewer logins; also feeds the correction handover |
| `AGENT_REVIEW_PARALLEL` | `1` | Concurrent review workers (max 4) |
| `AGENT_REVIEW_MAX_CYCLES` | `3` | Review/correction cycles before pausing |
| `AGENT_REVIEW_APPROVE` | `false` | Allow an automated `APPROVE` on pass (keep `false` for protected branches) |
| `AGENT_REVIEW_MODEL` | falls back to `AGENT_MODEL` | Reviewer model (`provider/model`) |
| `AGENT_REVIEW_RUNNER_LABELS` | fleet default | JSON runner label set for the `work` job |
| `AGENT_REVIEW_TIMEOUT` | `60` | Minutes for the model call (5–240) |

Environment `agent-github` secrets/variables: `APP_REVIEW_CLIENT_ID`
(variable) and `APP_REVIEW_PRIVATE_KEY` (secret) for the second App.
Runner profile: `MRMAP_RUNNER_REVIEW_MODEL` overrides the reviewer model per
runner, mirroring `MRMAP_RUNNER_MODEL`.

## Activation

1. Create a second GitHub App (e.g. `mrmap-review-bot`) with repository
   permissions `Contents: read`, `Issues: write`, `Pull requests: write`,
   `Statuses: write`, `Actions: read`, no webhook; generate a private key.
2. Install it on `mrmap-community/mrmap` (repository selection).
3. In mrmap-agent: add `APP_REVIEW_CLIENT_ID` and `APP_REVIEW_PRIVATE_KEY` to
   the `agent-github` environment.
4. Add `.github/workflows/review.yml@refs/heads/main` and
   `.github/workflows/review-work.yml@refs/heads/main` to the workflow
   restrictions of the `mrmap-production` runner group.
5. Set `AGENT_REVIEWERS` to include the reviewer login (e.g.
   `mrmap-review-bot[bot]`) and set `AGENT_REVIEW_ENABLED=true`.

## Deactivation and rollback

- Immediately: `AGENT_REVIEW_ENABLED=false` (stops dispatch and manual
  requests; in-flight admission checks fail closed) or the global
  `AGENT_ENABLED=false`.
- Rollback: revert this branch; the reviewer leaves only native reviews,
  status checks and derived labels behind. The four presentation labels are
  cosmetic and can be deleted; `agent: paused` is shared with the build agent.

## Known limitations

- The reviewer reads the checkout and the diff only; it cannot execute the
  application, so runtime-only defects may be missed.
- Review quality is bounded by the configured model; the human approval gate
  remains the final authority by design.
- Paused candidates require a maintainer to remove `agent: paused` and reapply
  `agent: approved` to resume; an unchanged candidate additionally needs an
  explicit retry dispatch.
