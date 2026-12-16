# One image for api, worker-light and worker-browser (the command picks the role).
# Includes: Python deps (uv), Scrapling's Chromium (patchright) with its system libs, Node 22 + api-anything.
# Base images are args so CI can pull the same official images from a mirror (Docker Hub rate limits).
ARG PYTHON_IMAGE=python:3.12-slim-bookworm
ARG NODE_IMAGE=node:22-bookworm-slim

FROM ${NODE_IMAGE} AS node

FROM ${PYTHON_IMAGE}
ARG API_ANYTHING_VERSION=0.7.0

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH=/opt/venv/bin:$PATH \
    PLAYWRIGHT_BROWSERS_PATH=/opt/browsers \
    CARSTAT_HOME=/data

# Node (api-anything server) from the official image
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
 && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
 && npm install -g "api-anything@${API_ANYTHING_VERSION}" \
 && npm cache clean --force

RUN apt-get update \
 && apt-get install -y --no-install-recommends git ca-certificates tini \
 && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /usr/local/bin/uv

WORKDIR /app
# deps first (cached layer), then the project
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project
# Chromium for Scrapling's browser/stealth routes + its system libraries
RUN python -m patchright install --with-deps chromium \
 && rm -rf /var/lib/apt/lists/*

COPY carstat ./carstat
RUN uv sync --frozen --no-dev

RUN useradd --create-home --uid 1000 carstat \
 && mkdir -p /data && chown -R carstat /data /opt/browsers
USER carstat
VOLUME ["/data"]
EXPOSE 8000

ENTRYPOINT ["tini", "--", "carstat"]
CMD ["api", "--host", "0.0.0.0"]
