# Security policy

Report suspected vulnerabilities privately through the repository's **Security → Report a vulnerability** interface when enabled. Until private reporting is enabled, contact an organization owner through an existing private channel. Do not put credentials, prompts, configuration dumps, private URLs or raw agent logs in issues or pull requests.

Only the current default branch is maintained. Keep production automation disabled until every gate in [Public operation](docs/public-operation.md) is satisfied. A passing secret scan is evidence about the scanner's rules and inspected bytes, not a guarantee against disclosure or prompt injection.

The controller, inference workers, hosted validation workers and host maintenance runner have different privileges. Changes to workflows, scanner policy, runner images or host maintenance code require human review. See the [security architecture and operating procedure](docs/public-operation.md) and [publication audit](docs/public-operation-audit-2026-12-15.md).
