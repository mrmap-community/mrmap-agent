# syntax=docker/dockerfile:1
# Donor stages only: neither Debian nor the full GitHub runner image is shipped.
FROM node:24.24.0-bookworm-slim AS node
FROM ghcr.io/actions/actions-runner:2.339.1@sha256:c42d2486c3e48af611257202bf1616cceaa916d5b56d5a1c84a5a138d206e84f AS github-runner

# Same glibc/.NET runtime base as the upstream GitHub runner. Do not copy
# Docker CLI, buildx, Kubernetes hooks or upstream sudo/administration tools.
# Digest-pinned for reproducible rebuilds; bump deliberately together with
# the apt snapshot refresh, never implicitly.
FROM mcr.microsoft.com/dotnet/runtime-deps:8.0.34-noble@sha256:7745316518f2abec3e133889558c2e8d4b616d3ca138db4c5b8c0914a0af3919
ARG OPENCODE_VERSION=2.7.0
# Match the pinned MCP versions in MrMap develop's opencode.json: bump
# both sides together (develop's scripts/mcp-setup.sh installs the same).
ARG ORMLENS_VERSION=1.19.0
ARG PLAYWRIGHT_MCP_VERSION=0.0.88
ENV DEBIAN_FRONTEND=noninteractive \
    HOME=/home/runner \
    ImageOS=ubuntu24 \
    RUNNER_MANUALLY_TRAP_SIG=1 \
    ACTIONS_RUNNER_PRINT_LOG_TO_STDOUT=1 \
    RUNNER_TOOL_CACHE=/opt/hostedtoolcache \
    PLAYWRIGHT_BROWSERS_PATH=/opt/mrmap-browsers \
    PLAYWRIGHT_MCP_BROWSER=chromium \
    ACTIONS_RUNNER_RETURN_VERSION_DEPRECATED_EXIT_CODE=1
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
RUN ln -sf /usr/local/lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
 && ln -sf /usr/local/lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
 && apt-get update \
 && apt-get install -y --no-install-recommends bash passwd python3 python3-pip python3-venv python3-yaml python3-lxml openssl git jq curl ripgrep ca-certificates libatomic1 unzip tar gzip xz-utils \
      gettext patch diffutils file findutils procps make shellcheck \
 && rm -rf /var/lib/apt/lists/* \
 && npm install --global "@opencode/cli@${OPENCODE_VERSION}" \
 && HOME=/root opencode --version \
 && useradd --uid 1001 --user-group --home-dir /home/runner --shell /bin/bash runner \
 && install -d -o root -g runner -m 1775 /home/runner \
 && install -d -o runner -g runner /home/runner/.cache /home/runner/.local/share/opencode /home/runner/.config/opencode /home/runner/_work /home/runner/_diag \
 && chown runner:runner /home/runner/.local /home/runner/.local/share /home/runner/.config \
 && install -d -o runner -g runner /opt/hostedtoolcache \
 && install -d -m 0700 /run/mrmap-registrar
# Stable k6 CLI, pinned release and upstream asset digest (amd64 fleet).
RUN test "$(dpkg --print-architecture)" = amd64 \
 && curl --fail --silent --show-error --location --retry 3 https://github.com/grafana/k6/releases/download/v2.4.0/k6-v2.4.0-linux-amd64.tar.gz -o /tmp/k6.tar.gz \
 && echo '5a5ecf23529ccf93135bc7e5b0c1cd5126ecf5f2672e22eed1556a0ab74abb87  /tmp/k6.tar.gz' | sha256sum -c - \
 && tar -xzf /tmp/k6.tar.gz -C /usr/local/bin --strip-components=1 k6-v2.4.0-linux-amd64/k6 \
 && rm /tmp/k6.tar.gz \
 && k6 version
# Stable gh CLI, pinned release and upstream checksum (amd64 fleet), same
# pattern as k6: the Ubuntu snapshot ships gh 2.45 (2025) while the agent
# drives PRs and the API with it and upstream is at 2.108.
RUN test "$(dpkg --print-architecture)" = amd64 \
 && curl --fail --silent --show-error --location --retry 3 https://github.com/cli/cli/releases/download/v2.108.0/gh_2.108.0_linux_amd64.tar.gz -o /tmp/gh.tar.gz \
 && echo '09e70fd99387e52be0194131aafbac111d3404970ccc0a936f77654bba5f691e  /tmp/gh.tar.gz' | sha256sum -c - \
 && tar -xzf /tmp/gh.tar.gz --strip-components=2 -C /usr/local/bin gh_2.108.0_linux_amd64/bin/gh \
 && rm /tmp/gh.tar.gz \
 && gh --version | head -1 | grep -F "2.108.0"
# Static ORM analysis and browser MCP use the same paths/versions as MrMap.
# Browser binaries live in shared immutable image layers, not a per-runner cache.
RUN python3 -m venv /home/runner/.venvs/orm-lens \
 && /home/runner/.venvs/orm-lens/bin/pip install --no-cache-dir "orm-lens[mcp]==${ORMLENS_VERSION}" \
 && npm install --global --no-audit --no-fund "@playwright/mcp@${PLAYWRIGHT_MCP_VERSION}" \
 && pwcli="$(node -p "require('path').join(require('path').dirname(require.resolve('playwright/package.json',{paths:[process.argv[1]]})),'cli.js')" "$(npm root -g)/@playwright/mcp")" \
 && node "$pwcli" install --with-deps chromium \
 && chmod -R a+rX /opt/mrmap-browsers \
 && chown -R runner:runner /home/runner/.cache /home/runner/.local /home/runner/.config \
 && rm -rf /var/lib/apt/lists/* /root/.npm /home/runner/.npm
COPY --from=github-runner /home/runner/bin /home/runner/bin
COPY --from=github-runner /home/runner/externals /home/runner/externals
COPY --from=github-runner /home/runner/config.sh /home/runner/run.sh /home/runner/run-helper.sh.template /home/runner/env.sh /home/runner/safe_sleep.sh /home/runner/
# COPY preserves donor permissions. Explicitly protect runner binaries and
# launcher scripts against modification by the job user.
RUN chown -R root:root /home/runner/bin /home/runner/externals /home/runner/.venvs \
      /home/runner/config.sh /home/runner/run.sh /home/runner/run-helper.sh.template /home/runner/env.sh /home/runner/safe_sleep.sh \
 && chmod -R go-w /home/runner/bin /home/runner/externals /home/runner/.venvs \
      /home/runner/config.sh /home/runner/run.sh /home/runner/run-helper.sh.template /home/runner/env.sh /home/runner/safe_sleep.sh
RUN install -d -o root -g root -m 0755 /opt/mrmap-runner
COPY --chown=0:0 --chmod=0644 fleet.py /opt/mrmap-runner/fleet.py
RUN chmod 0755 /opt /opt/mrmap-runner && chmod 0644 /opt/mrmap-runner/fleet.py
COPY --chown=0:0 --chmod=0755 gate /opt/mrmap-runner/gate
RUN mv /home/runner/bin/Runner.Worker /home/runner/bin/Runner.Worker.real \
 && printf '%s\n' '#!/bin/bash' 'exec /opt/mrmap-runner/gate worker "$@"' > /home/runner/bin/Runner.Worker \
 && mv /usr/local/bin/opencode /usr/local/bin/opencode.real \
 && printf '%s\n' '#!/bin/bash' 'exec /opt/mrmap-runner/gate opencode "$@"' > /usr/local/bin/opencode \
 && chmod 0755 /home/runner/bin/Runner.Worker /usr/local/bin/opencode
RUN install -d -o root -g root -m 0755 /opt/mrmap-security
COPY --chown=0:0 --chmod=0644 publication.py publication.toml prompt_transport.py /opt/mrmap-security/
RUN python3 -I /opt/mrmap-security/publication.py install \
 && chown -R root:root /opt/mrmap-security \
 && chmod -R go-w /opt/mrmap-security
# Same Serena revision and language servers as the offline reference probe.
RUN export HOME=/root && git init -q /opt/serena \
 && git -C /opt/serena fetch --depth=1 --no-tags https://github.com/oraios/serena.git 5e4f5cd173c7ff3eed37ee3f1de6c266b937c5dc \
 && git -C /opt/serena checkout --detach FETCH_HEAD \
 && python3 -m venv /opt/serena-build \
 && /opt/serena-build/bin/pip install --no-cache-dir uv==0.14.0 \
 && npm install --global --ignore-scripts --no-audit --no-fund pyright@1.1.414 \
 && cd /opt/serena \
 && HOME=/root /opt/serena-build/bin/uv sync --frozen --no-dev --python /usr/bin/python3 \
 && HOME=/root SERENA_HOME=/opt/serena-seed .venv/bin/serena download-ls-dependencies typescript \
 && test -d /opt/serena-seed/language_servers/static \
 && rm -rf .git /opt/serena-build /root/.cache/uv \
 && chmod -R go-w /opt/serena /opt/serena-seed
COPY --chown=0:0 --chmod=0644 serena_pilot.py /opt/mrmap-runner/serena_pilot.py
# Opt-in OTA memory integration (docs/memory-integration.md): read-only gate
# and the fixed factory identity plugin. Both inert until the operator sets
# MEMORY_RUNNERS and provisions the dedicated token file and system denies.
COPY --chown=0:0 --chmod=0644 memory_gate.py /opt/mrmap-runner/memory_gate.py
RUN install -d -o root -g root -m 0755 /opt/mrmap-plugins/ota-sitzung-fabrik
COPY --chown=0:0 --chmod=0644 plugins/ota-sitzung-fabrik/index.js /opt/mrmap-plugins/ota-sitzung-fabrik/index.js
WORKDIR /home/runner
ENTRYPOINT ["/usr/bin/python3", "-I", "/opt/mrmap-runner/fleet.py", "runner"]
