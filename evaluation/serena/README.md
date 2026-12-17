# Offline Serena evaluation

Run **Offline Serena evaluation** in Actions after merging, or open a PR changing
the probe. Only GitHub-hosted Linux workers are used. No KKS or OTA configuration
is needed. No Docker image is published.

The preparation steps fetch pinned public Serena and MrMap revisions, install
Serena from its frozen uv lock and prepare the language servers. Those steps
need network access. The disposable container then starts without networking,
with usage reporting and the dashboard disabled. Only two public files and
the probe are mounted read-only. The probe creates a temporary project inside
the container and rejects any advertised tools beyond the two navigation tools.
Never mount a production checkout, credentials, or the Docker socket.

## Reading the summary

- The first round includes first use of the language servers. Rounds two and
  three repeat the same queries and can benefit from caching.
- The textual baseline counts bytes from a line-numbered grep and a complete
  file read separately. The timing covers both. Grep alone can be sufficient
  when a matching line is all the caller needs.
- MCP bytes count the text results of a definition with body and a references
  lookup. The server must return a known part of the body and expected caller
  names. The check does not require the absence of other references.
- The two fixed examples exercise same-file references. No project dependencies,
  production MCP client, model, editing operations or secrets are involved.
  Byte counts exclude tool schemas and instructions. They do not measure billed
  tokens, PR quality, time saved in a real agent session or repository-wide recall.

The open-source LSP backend uses Serena 2.1.0, Pyright 1.1.403 and the
Serena-pinned TypeScript 5.9.3 / typescript-language-server 5.1.3 pair.
Review licensing and dependency
integrity separately before considering distribution of a runner image.
