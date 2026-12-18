# ARGUS application image (task 01A). Air-gapped build: nothing is fetched from a public index.
# Every package comes from the operator-supplied directory passed as the named build context "supply":
#
#   docker build --build-context supply=/opt/argus-supply -t argus:<version> .     (see deploy/build.sh)
#
#   supply/wheels/runtime/  Python wheels pinned by deploy/requirements-runtime.txt (hashes from uv.lock)
#   supply/npm/             npm cache for `npm ci --offline` (integrity from frontend/package-lock.json)
#
# Base images are loaded beforehand with `docker load -i` (docs/ops/deploy.md). No "# syntax=" line on
# purpose: that would pull a BuildKit frontend image from a public registry.

ARG PYTHON_IMAGE=python:3.13-slim-trixie
ARG NODE_IMAGE=node:24-slim

# --- frontend build stage: React assets only ------------------------------------------------------
FROM ${NODE_IMAGE} AS frontend
WORKDIR /src/frontend
ENV NPM_CONFIG_UPDATE_NOTIFIER=false NPM_CONFIG_FUND=false NPM_CONFIG_AUDIT=false
COPY frontend/package.json frontend/package-lock.json ./
RUN --mount=type=bind,from=supply,source=npm,target=/supply/npm,rw \
    npm ci --offline --cache /supply/npm
COPY frontend/ ./
RUN npm run build

# --- backend build stage: hygiene gate, hash-checked wheel install --------------------------------
FROM ${PYTHON_IMAGE} AS backend
ENV PIP_NO_INDEX=1 PIP_DISABLE_PIP_VERSION_CHECK=1 PYTHONDONTWRITEBYTECODE=1
# The build context is already filtered by .dockerignore; the scan blocks credentials, workplace-style
# data and session memory from reaching the image.
COPY . /src
RUN cd /src/backend/src && python -m argus.evaluation.hygiene /src
RUN --mount=type=bind,from=supply,source=wheels/runtime,target=/supply/wheels \
    python -m venv /opt/argus/venv \
 && /opt/argus/venv/bin/pip install --no-index --find-links /supply/wheels --require-hashes --only-binary=:all: \
      -r /src/deploy/requirements-runtime.txt \
 && /opt/argus/venv/bin/pip uninstall -y pip
# Install the argus package itself without a build backend: copy the sources and record name/version so
# importlib.metadata (GET /api/v1/version) reports the real version.
RUN site="$(/opt/argus/venv/bin/python -c 'import sysconfig; print(sysconfig.get_path("purelib"))')" \
 && cp -r /src/backend/src/argus "$site/argus" \
 && find "$site/argus" -name __pycache__ -prune -exec rm -rf {} + \
 && version="$(python -c 'import tomllib; print(tomllib.load(open("/src/backend/pyproject.toml","rb"))["project"]["version"])')" \
 && mkdir "$site/argus-$version.dist-info" \
 && printf 'Metadata-Version: 2.1\nName: argus\nVersion: %s\n' "$version" > "$site/argus-$version.dist-info/METADATA" \
 && /opt/argus/venv/bin/python -m compileall -q "$site/argus"

# --- runtime image: no compilers, no package manager for Python, non-root, read-only root compatible -
FROM ${PYTHON_IMAGE}
ARG ARGUS_VERSION=unset
ARG INVENTORY_SHA256=unset
LABEL org.opencontainers.image.title="ARGUS" \
      org.opencontainers.image.version="${ARGUS_VERSION}" \
      org.argus.inventory.sha256="${INVENTORY_SHA256}"

RUN python -m pip uninstall -y pip \
 && groupadd --system --gid 10001 argus \
 && useradd --system --uid 10001 --gid argus --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin argus \
 && mkdir -p /var/argus/config /var/argus/secrets /var/argus/findings /var/argus/state /var/argus/scratch \
 && chown argus:argus /var/argus/findings /var/argus/state /var/argus/scratch

COPY --from=backend /opt/argus/venv /opt/argus/venv
COPY --from=frontend /src/frontend/dist /opt/argus/frontend
COPY deploy/inventory/inventory.json /opt/argus/inventory.json

ENV PATH=/opt/argus/venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    ARGUS_FRONTEND_DIST=/opt/argus/frontend

# Mount points (docs/ops/deploy.md). Declared, not VOLUME'd: anonymous volumes would hide missing mounts.
USER argus:argus
WORKDIR /opt/argus
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD ["python", "-c", "import sys, urllib.request as u; sys.exit(0 if u.build_opener(u.ProxyHandler({})).open('http://127.0.0.1:8000/api/v1/health', timeout=4).status == 200 else 1)"]
CMD ["uvicorn", "argus.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", \
     "--no-server-header", "--no-access-log"]
