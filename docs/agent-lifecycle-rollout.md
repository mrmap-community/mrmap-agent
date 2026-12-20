# Agent lifecycle: staged rollout, backlog outcomes and rollback

Parent: [mrmap-agent#68](https://github.com/mrmap-community/mrmap-agent/issues/68)
(self-healing agent lifecycle). This document is the integration and rollout
record for the four work packages (#69–#72); it complements
[`public-operation.md`](public-operation.md) and
[`review-agent.md`](review-agent.md).

## The loop this verifies

`agent: approved` issue → build worker → CI → repair or recovery →
independent review → correction cycles → **human** readiness and merge.
Every stop condition is either automatic bounded recovery or a visible
human decision. Nothing here merges, approves or fabricates labels; the
human merge gate, approval authorization, exact-SHA publication checks and
required CI are untouched.

## Work packages

| Package | Scope | PR |
| --- | --- | --- |
| #69 | status: reconcile stale failed runs with current head evidence (#69) | [#73](https://github.com/mrmap-community/mrmap-agent/pull/73) |
| #70 | dispatch: transient vs deterministic failure classes, bounded retries, repair prioritization | [#74](https://github.com/mrmap-community/mrmap-agent/pull/74) |
| #71 | review: independent diagnosis after stalled repair or review cycles | [#75](https://github.com/mrmap-community/mrmap-agent/pull/75) |
| #72 | this integration test (`automation/test_lifecycle.py`) and rollout record | (stacked on #75) |

## Shared recovery contract (GitHub-native markers only)

All cross-role signalling is plain issue/PR comments; there is no auxiliary
service. Markers are inert for anything that does not parse them, which
makes them safe to deploy in any order.

| Marker | Written by | Read by |
| --- | --- | --- |
| `<!-- mrmap-ci-escalation {sha} -->` | build agent (`escalate_ci`) | dedup of escalations |
| `<!-- mrmap-diagnosis-request {pr} {sha} -->` | build agent escalation, reviewer pause/budget stalls | review plane (diagnosis candidate) |
| `<!-- mrmap-diagnosis {pr} {sha} {key} -->` | reviewer diagnosis publish | review plane (dedup), build agent (one bounded repair for the exact head) |
| `<!-- mrmap-review-automated-pause {pr} {sha} -->` | reviewer `pause()` only | review plane (distinguishes automated pause from a human pause) |
| `<!-- mrmap-automated-pause -->` | build agent `pause()` | humans and dashboards (machine-made pause is visible on the issue) |
| `MrMap-Review-Commit: {sha}` + `MrMap-Review-Meta` | reviewer publish | exactly-once fences, repeated-findings detection |

An explicit human `agent: paused` without these markers is absolute: both
planes stop. `agent.pause()` replaces the label set, so the reviewer's own
pause removes `agent: approved`; the diagnosis gate accepts the pause
marker's provenance for the exact stalled head only (#75).

## Staged rollout

1. **Before production:** `controller-tests.yml` runs the full controller
   unittest suite (now including `test_lifecycle.py`) and the reusable
   workflow input contracts on every PR; `smoke.yml` covers runner health.
2. **Per-plane switches** (repository variables, all default-safe):
   - `AGENT_ENABLED` — build plane master switch.
   - `AGENT_CI_REPAIR` — CI repair tasks.
   - `AGENT_REVIEW_ENABLED` — reviewer plane (including diagnosis).
   - `AGENT_TRANSIENT_RETRIES` (default 3) / `AGENT_RETRY_BACKOFF_MINUTES`
     (default 30 × streak) — #70 bounded recovery.
   - `AGENT_REVIEW_MAX_CYCLES` (default 3), `AGENT_REVIEW_PARALLEL`
     (default 1) — reviewer plane.
   - `AGENT_DIAGNOSIS_MAX_PER_PR` (default 2, hard cap 4) — #71 plan budget.
3. **Observe** one discovery/status cycle (`gh run list --repo
   mrmap-community/mrmap-agent --workflow "Discover agent work"` and
   `status.yml`) after each variable change; the status board must agree
   with the marker comments on the issues.
4. **Production backlog verification** (below) is part of rollout
   completion; #68 stays open until every approved issue progresses
   autonomously or has a documented genuine blocker.

## Rollback

Each plane is independently reversible without touching the others:

- Switch the plane's variable off (`AGENT_ENABLED`, `AGENT_REVIEW_ENABLED`,
  `AGENT_CI_REPAIR`) — workers stop dispatching; running workers finish
  behind their existing fences.
- Revert the corresponding PR; markers left on issues are inert comments.
- No schema, no external state, no migrations exist to unwind.

## Production backlog outcomes (snapshot 2026-12-19/20, verified in logs)

| Case | Evidence | Outcome under #69–#71 |
| --- | --- | --- |
| mrmap#742/#743 | `agent: ci failed`; runs 50398414068/50331027623 died in the `work` stage | deterministic class → repair budget, then escalation **plus** diagnosis request (#74/#75), bounded plans only |
| mrmap#1887/#2000 | died in `prepare` with `RuntimeError: GitHub API 403` (runs 50523238555/50412991587) | transient class → bounded automatic retries with backoff, no pause, no human noise (#74) |
| mrmap#1537 / PR 2008 | three marked reviews (2× changes, 1× pass), then a new unreviewable head `97761a96` | review-budget stall now posts a diagnosis request and is bounded per PR (#75) |
| mrmap#1692 | `agent: paused` applied twice by the bot with **zero** issue comments | legacy ambiguous pause: needs human review, not blanket removal; new pauses are self-documenting via `mrmap-automated-pause` (#75) |
| mrmap#1981 | `agent: paused`, genuine external dependency | stays paused — explicit human pause, hard stop by design |

## Human view vs readiness logic

The board phase (`status.py resolve_phase/apply_review`) derives phases only
from native evidence: task records reconciled against current-head CI
(#69), permitted non-draft PRs and native review state. Project labels are a
presentation surface updated from those phases; readiness never flows the
other way, and no path in this loop sets a readiness label without a
permitted PR, completed required CI and no blocking review state.

## Coordination

- #51 (independent technical review role): diagnosis runs inside the same
  reviewer identity, workflow chain and credential isolation — one App,
  one publish job, read-only model sandbox; no new privileges.
- #26 (runner throughput/unattended stalls): runner and platform failures
  classify as transient (`prepare`/`refresh`/`preflight`/`publish`/
  `recovery` stages) and self-heal within the caps; persistent streaks
  escalate with run links instead of pausing silently.
