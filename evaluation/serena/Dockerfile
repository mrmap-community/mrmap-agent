FROM node:24.24.0-bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends python3 python3-venv git ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && python3 -m venv /opt/tools \
    && /opt/tools/bin/pip install --no-cache-dir uv==0.9.18 \
    && npm install --global --ignore-scripts --no-audit --no-fund pyright@1.1.403
RUN npm install --global --no-audit --no-fund @opencode/cli@2.5.1
ENV SERENA_USAGE_REPORTING=false
ENV PATH="/opt/tools/bin:/opt/serena/.venv/bin:${PATH}" HOME=/home/node
COPY --chown=node:node . /opt/serena/
WORKDIR /opt/serena
USER node
RUN uv sync --frozen --no-dev --python /usr/bin/python3 \
    && serena download-ls-dependencies typescript \
    && pyright --version \
    && uv cache clean
ENV UV_OFFLINE=1 npm_config_offline=true
WORKDIR /home/node
ENTRYPOINT ["python3", "-I", "-u", "/probe.py"]
