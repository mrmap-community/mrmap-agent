# syntax=docker/dockerfile:1
FROM node:24.24.0-bookworm-slim AS node
FROM ghcr.io/actions/actions-runner:2.339.0@sha256:10b27a808cadac719f97ba54e0aad3f97de2809fae33a9d7c0e7173147952359
USER root
ARG OPENCODE_VERSION=2.2.5
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
RUN ln -sf /usr/local/lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
 && ln -sf /usr/local/lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
 && apt-get update \
 && apt-get install -y --no-install-recommends python3 openssl git gh jq curl ripgrep ca-certificates libatomic1 \
 && rm -rf /var/lib/apt/lists/* \
 && npm install --global "@opencode/cli@${OPENCODE_VERSION}" \
 && opencode --version \
 && usermod -G '' runner \
 && chown -R root:root /home/runner \
 && chmod -R go-w /home/runner \
 && chown root:runner /home/runner \
 && chmod 1775 /home/runner \
 && install -d -o runner -g runner /home/runner/.cache /home/runner/.local/share/opencode /home/runner/.config/opencode /home/runner/_work /home/runner/_diag \
 && chown runner:runner /home/runner/.local /home/runner/.local/share /home/runner/.config \
 && install -d -o runner -g runner /opt/hostedtoolcache \
 && chown -R runner:runner /opt/hostedtoolcache \
 && install -d -m 0700 /run/mrmap-registrar
COPY fleet.py /opt/mrmap-runner/fleet.py
ENV HOME=/home/runner \
    RUNNER_TOOL_CACHE=/opt/hostedtoolcache \
    ACTIONS_RUNNER_RETURN_VERSION_DEPRECATED_EXIT_CODE=1
WORKDIR /home/runner
ENTRYPOINT ["/usr/bin/python3", "-I", "/opt/mrmap-runner/fleet.py", "runner"]
