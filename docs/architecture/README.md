# MrMap agent factory – UML architecture and workflow

These diagrams document the GitHub-native controller and the end-to-end MrMap
issue lifecycle using [OMG UML 2.5.1](https://www.omg.org/spec/UML/2.5.1).
The diagrams are in German; the descriptions and workflow index below identify
the corresponding implementation in both repositories.

**Snapshot:** 2026-12-21.
Controller: [mrmap-agent @ 38c7a1aa](https://github.com/mrmap-community/mrmap-agent/commit/38c7a1aafd25ddf7e54db5e5bf023fd59d27b428).
Product: [mrmap @ 5080aa36](https://github.com/mrmap-community/mrmap/commit/5080aa36d752253f70438cd328048caaad06400c).

The first seven views describe the code at those revisions, not a live health
check or a guarantee of runner capacity or current production configuration.
View 8 is explicitly a **target state**, not a claim that the follow-up fixes
have shipped. Product release/deployment and vulnerability-monitoring workflows
are outside the agent lifecycle. The human approval and merge gate remains
mandatory.

## Downloads and editing

- [PDF – all nine pages with direct commit-pinned source and workflow links](mrmap-agent-uml.pdf)
- [Editable diagrams.net source – all nine pages](mrmap-agent-uml.drawio)
  (open the downloaded file with [diagrams.net](https://app.diagrams.net/)).

The PDF is the vector reference; the images below are page exports for direct
GitHub browsing. The diagrams follow UML 2.5.1 notation but are not an
XMI-validated UML model.

## 1. System context and components

Repository boundaries, trusted hosted orchestration and publication, isolated
self-hosted model execution, the Grounded Docs MCP and Project 3. Runner
availability and physical inference topology are not inferred from the code.

![UML component diagram: GitHub repositories, dispatcher, workers, CI and infrastructure](diagram-1.png)

Related: [controller README](../../README.md),
[dispatcher](../../.github/workflows/agent.yml),
[build wrapper](../../.github/workflows/agent-work.yml),
[review wrapper](../../.github/workflows/review-work.yml),
[status](../../.github/workflows/status.yml),
[dashboard](../../.github/workflows/dashboard.yml).

## 2. End-to-end activity

Issue approval, dispatch, implementation, current-head CI, independent technical
review, bounded repair/diagnosis and the human decision. Events trigger a new
scan; they do not carry authorization.

![UML activity diagram: end-to-end issue lifecycle](diagram-2.png)

Related: [lifecycle and rollout](../agent-lifecycle-rollout.md),
[dispatcher](../../.github/workflows/agent.yml),
[task workflow](../../.github/workflows/task.yml),
[review workflow](../../.github/workflows/review.yml),
[ready for human review](https://github.com/orgs/mrmap-community/projects/3/views/13).

## 3. Dispatcher and runner reservations

Serialized discovery, native run-history and candidate-key checks, work
admission, separate review slots and the scheduled recovery path. Unknown
active review identities must not result in duplicate work.

![UML activity diagram: dispatcher, reservations and refill](diagram-3.png)

Related: [agent.yml](../../.github/workflows/agent.yml),
[agent.py](../../automation/agent.py), [review.py](../../automation/review.py),
[dispatcher follow-up #86](https://github.com/mrmap-community/mrmap-agent/issues/86).

## 4. Build worker and preflight

Prepare, work or explicit artifact recovery, refresh, hosted preflight,
one repair and recheck when eligible, and trusted publication. The controller
validates the candidate and tested tree; workers do not hold GitHub write
credentials. The product CI runs on the published head. Conflict repair is
represented as a distinct eligible task kind.

![UML activity diagram: build worker, preflight, repair and publish](diagram-4.png)

Related: [agent-work.yml](../../.github/workflows/agent-work.yml),
[task.yml](../../.github/workflows/task.yml),
[merge conflict logic](../../automation/merge_conflict.py),
[CI and conflict follow-up #85](https://github.com/mrmap-community/mrmap-agent/issues/85).
The [preflight.yml reusable workflow](../../.github/workflows/preflight.yml)
also exists at this snapshot; the active task workflow defines preflight and
recheck directly as jobs rather than invoking it.

## 5. Technical review and independent diagnosis

Independent reviewer identity, encrypted prompt transport, output validation,
native exact-head review and technical status. Diagnosis is advisory; it does
not constitute a technical pass or human approval.

![UML sequence diagram: independent review and diagnosis](diagram-5.png)

Related: [review-work.yml](../../.github/workflows/review-work.yml),
[review.yml](../../.github/workflows/review.yml),
[review implementation](../../automation/review.py),
[review role](../review-agent.md), [review prompt](../../prompts/review-v1.md).

## 6. Issue states and project projection

The controller reconciles run, CI and native review evidence to issue labels
and project fields. An explicit human pause or withdrawn approval takes
precedence. A previous technical pass is not proof of readiness for a changed
head. Project visibility is not an authorization source.

![UML state diagram: issue status and GitHub project projection](diagram-6.png)

Related: [status.yml](../../.github/workflows/status.yml),
[status.py](../../automation/status.py),
[dashboard.yml](../../.github/workflows/dashboard.yml),
[Control Center #10](https://github.com/mrmap-community/mrmap-agent/issues/10),
[Project 3 – View 13](https://github.com/orgs/mrmap-community/projects/3/views/13).

## 7. Deployment, maintenance and quality

Runner image, controller tests, setup/smoke tests and index evaluation /
deployment. Maintenance uses its own runner group and exclusive admission;
the actual rollout and availability require operator verification.

![UML deployment diagram: runner infrastructure and maintenance workflows](diagram-7.png)

Related: [controller-tests.yml](../../.github/workflows/controller-tests.yml),
[runner-image.yml](../../.github/workflows/runner-image.yml),
[smoke.yml](../../.github/workflows/smoke.yml),
[serena-eval.yml](../../.github/workflows/serena-eval.yml),
[grounded-docs-eval.yml](../../.github/workflows/grounded-docs-eval.yml),
[grounded-deploy.yml](../../.github/workflows/grounded-deploy.yml),
[grounded-activation-test.yml](../../.github/workflows/grounded-activation-test.yml),
[test-app.yml](../../.github/workflows/test-app.yml),
[runner deployment](../../docker/runner/README.md),
[Grounded Docs runbook](../../docker/grounded-docs/RUNBOOK.md).

## 8. Planned target state: robust failure recovery

This is a handoff and acceptance model, not an assertion that the fixes below
are deployed. Separate PRs, regression tests and independent review are
required. Do not weaken CI, security, admission, or human approval gates.

![UML activity diagram: planned safe review, dispatcher and CI recovery](diagram-8.png)

Tracking: [parent #68](https://github.com/mrmap-community/mrmap-agent/issues/68),
[review output #84](https://github.com/mrmap-community/mrmap-agent/issues/84),
[dispatcher #86](https://github.com/mrmap-community/mrmap-agent/issues/86),
[review retry #87](https://github.com/mrmap-community/mrmap-agent/issues/87),
[CI/conflicts #85](https://github.com/mrmap-community/mrmap-agent/issues/85),
[status #69](https://github.com/mrmap-community/mrmap-agent/issues/69),
[end-to-end acceptance #72](https://github.com/mrmap-community/mrmap-agent/issues/72).

## 9. Workflow register

![Workflow register and sources](diagram-9.png)

The PDF provides commit-pinned links. The following links to workflow files are
useful for comparing the snapshot with the latest version.

### Controller repository: mrmap-agent

| Workflow | Role |
| --- | --- |
| [agent.yml](../../.github/workflows/agent.yml) | Event-driven discovery and dispatch |
| [agent-work.yml](../../.github/workflows/agent-work.yml) | Build dispatch wrapper |
| [task.yml](../../.github/workflows/task.yml) | Build, preflight, bounded repair and publication |
| [review-work.yml](../../.github/workflows/review-work.yml) | Review/diagnosis dispatch wrapper |
| [review.yml](../../.github/workflows/review.yml) | Review/diagnosis preparation, execution and native publication |
| [status.yml](../../.github/workflows/status.yml) | Issue and Project 3 reconciliation |
| [dashboard.yml](../../.github/workflows/dashboard.yml) | Control Center |
| [controller-tests.yml](../../.github/workflows/controller-tests.yml) | Regression tests and workflow security contracts |
| [preflight.yml](../../.github/workflows/preflight.yml) | Reusable validator/repair workflow |
| [runner-image.yml](../../.github/workflows/runner-image.yml) | Runner image test and publish |
| [smoke.yml](../../.github/workflows/smoke.yml) | Manual setup checks and benchmarks |
| [serena-eval.yml](../../.github/workflows/serena-eval.yml) | Offline navigation evaluation |
| [grounded-docs-eval.yml](../../.github/workflows/grounded-docs-eval.yml) | Index evaluation and artifact |
| [grounded-deploy.yml](../../.github/workflows/grounded-deploy.yml) | Trusted opt-in index deployment |
| [grounded-activation-test.yml](../../.github/workflows/grounded-activation-test.yml) | Activation and rollback tests |
| [test-app.yml](../../.github/workflows/test-app.yml) | GitHub App connectivity test |

### Product repository: mrmap

| Workflow | Role |
| --- | --- |
| [agent-event-relay.yml](https://github.com/mrmap-community/mrmap/blob/develop/.github/workflows/agent-event-relay.yml) | Trusted cross-repository wakeup |
| [agent-review-signal.yml](https://github.com/mrmap-community/mrmap/blob/develop/.github/workflows/agent-review-signal.yml) | Unprivileged review signal |
| [quality-assurance.yml](https://github.com/mrmap-community/mrmap/blob/develop/.github/workflows/quality-assurance.yml) | Product quality checks |
| [release-gates.yml](https://github.com/mrmap-community/mrmap/blob/develop/.github/workflows/release-gates.yml) | Contract and release gates |
| [pr-classification.yml](https://github.com/mrmap-community/mrmap/blob/develop/.github/workflows/pr-classification.yml) | PR classification |
| [docs.yml](https://github.com/mrmap-community/mrmap/blob/develop/.github/workflows/docs.yml) | Documentation build |
| [script-tests.yml](https://github.com/mrmap-community/mrmap/blob/develop/.github/workflows/script-tests.yml) | Repository tooling tests |
| [branch-policy.yml](https://github.com/mrmap-community/mrmap/blob/develop/.github/workflows/branch-policy.yml) | Master PR branch policy |
| [dev-images.yml](https://github.com/mrmap-community/mrmap/blob/develop/.github/workflows/dev-images.yml) | Development image workflows |

## Maintaining the diagrams

When a lifecycle contract, workflow topology, or trust boundary changes,
update the corresponding pages in the editable source, export the PDF with
links and all page images, and update the snapshot revisions above. Re-check
workflow links and distinguish proposed design from verified implementation.
The existing [review role](../review-agent.md) and
[lifecycle rollout record](../agent-lifecycle-rollout.md) contain further
implementation and operational details.
