# syntax=docker/dockerfile:1.7

ARG PYTHON_IMAGE=python:3.12-slim@sha256:6c4dd321d176d61ea848dc8c73a4f7dbae8f70e0ee48bb411ea2f045b599fa8e
ARG NETSANCTUM_MODULES=default
ARG NETSANCTUM_EXTERNAL_MODULES=""
ARG INSTALL_BROWSER_RUNTIME=0

FROM denoland/deno:bin-2.9.5@sha256:0d1262facd139e815217c001945eb822c7a78584cf660142c34a6b53effec1aa AS deno-bin

# Modules named in NETSANCTUM_EXTERNAL_MODULES as git addresses. Docker caches
# this stage, so pin a version with `#<commit>` (or build with --no-cache) to
# pick up new commits.
FROM ${PYTHON_IMAGE} AS external

ARG NETSANCTUM_EXTERNAL_MODULES
# A new value fetches the repositories again; the builder sets it on every run.
ARG NETSANCTUM_EXTERNAL_REFRESH

COPY scripts/module_build.py /tmp/module_build.py
RUN set -eu; \
    case "${NETSANCTUM_EXTERNAL_MODULES}" in \
      *https://*) apt-get update; apt-get install -y --no-install-recommends git ca-certificates ;; \
    esac; \
    python /tmp/module_build.py fetch \
      --external-modules "${NETSANCTUM_EXTERNAL_MODULES}" --target /external


# Their templates use classes the committed stylesheet does not have.
FROM node:24-slim AS css

WORKDIR /build
COPY package.json package-lock.json ./
RUN npm ci --ignore-scripts
COPY tailwind.config.js ./
COPY app app
COPY static static
COPY --from=external /external/modules app/modules
RUN npm run build:css


FROM ${PYTHON_IMAGE} AS dependencies

ARG NETSANCTUM_MODULES
ARG NETSANCTUM_EXTERNAL_MODULES
ARG INSTALL_BROWSER_RUNTIME

COPY --from=ghcr.io/astral-sh/uv:0.11.18@sha256:78bc42400d77b0678ba95765305c826652ed5431f399257271dda681d0318f03 /uv /uvx /bin/

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=0

WORKDIR /build

COPY pyproject.toml uv.lock module-build.json ./
COPY scripts/module_build.py scripts/module_build.py
COPY --from=deno-bin /deno /tmp/deno
COPY --from=external /external /external

RUN python scripts/module_build.py sync \
      --catalog module-build.json \
      --modules "${NETSANCTUM_MODULES}" \
      --external-modules "${NETSANCTUM_EXTERNAL_MODULES}" \
      --fetched /external \
      --project /build \
      --environment /opt/venv \
      --marker /opt/netsanctum/installed-modules && \
    if [ "${INSTALL_BROWSER_RUNTIME}" = "1" ]; then \
      UV_PROJECT_ENVIRONMENT=/opt/venv uv sync --locked --no-dev --no-install-project --extra browser_runtime --inexact; \
    fi && \
    system_packages="$(python scripts/module_build.py system \
      --catalog module-build.json \
      --modules "${NETSANCTUM_MODULES}" \
      --fetched /external)" && \
    case " ${system_packages} " in \
      *" deno "*) mkdir -p /opt/netsanctum/bin && install -m 0755 /tmp/deno /opt/netsanctum/bin/deno ;; \
    esac && \
    rm /tmp/deno


FROM ${PYTHON_IMAGE} AS runtime

ARG NETSANCTUM_MODULES
ARG NETSANCTUM_EXTERNAL_MODULES
ARG APP_UID=1000
ARG APP_GID=1000
ARG INSTALL_BROWSER_RUNTIME

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/netsanctum/bin:/opt/venv/bin:${PATH}" \
    INSTALLED_MODULES_FILE=/opt/netsanctum/installed-modules \
    REQUIRE_INSTALLED_MODULES_MARKER=1

WORKDIR /app

COPY module-build.json /tmp/netsanctum-build/module-build.json
COPY scripts/module_build.py /tmp/netsanctum-build/module_build.py
COPY --from=external /external/ids /external/system /tmp/netsanctum-build/external/

RUN set -eu; \
    system_packages="$(python /tmp/netsanctum-build/module_build.py system \
      --catalog /tmp/netsanctum-build/module-build.json \
      --modules "${NETSANCTUM_MODULES}" \
      --fetched /tmp/netsanctum-build/external)"; \
    apt_packages=""; \
    case " ${system_packages} " in *" ffmpeg "*) apt_packages="${apt_packages} ffmpeg" ;; esac; \
    case " ${system_packages} " in *" chromium "*) apt_packages="${apt_packages} chromium" ;; esac; \
    case " ${system_packages} " in *" nodejs "*) apt_packages="${apt_packages} nodejs" ;; esac; \
    case " ${system_packages} " in *" xvfb "*) apt_packages="${apt_packages} xvfb" ;; esac; \
    if [ "${INSTALL_BROWSER_RUNTIME}" = "1" ]; then apt_packages="${apt_packages} chromium chromium-sandbox xvfb"; fi; \
    if [ -n "${apt_packages}" ]; then \
      apt-get update; \
      apt-get install -y --no-install-recommends ${apt_packages}; \
    fi; \
    rm -rf /var/lib/apt/lists/* /tmp/netsanctum-build

COPY --from=dependencies /opt/venv /opt/venv
COPY --from=dependencies /opt/netsanctum /opt/netsanctum

COPY . .
COPY --from=external /external/modules app/modules
COPY --from=external /external/static static
COPY --from=css /build/static/tailwind.css static/tailwind.css

RUN mkdir -p /app/storage /app/builder/requests /app/builder/status && \
    python scripts/module_build.py verify && \
    groupadd --gid "${APP_GID}" netsanctum && \
    useradd --uid "${APP_UID}" --gid "${APP_GID}" --home-dir /app --shell /usr/sbin/nologin netsanctum && \
    chown -R netsanctum:netsanctum /app/storage /app/builder/requests

USER netsanctum

EXPOSE 8000

CMD ["sh", "-c", "python -m app.core.migrations upgrade && exec uvicorn app.main:app --host 0.0.0.0 --port 8000"]
