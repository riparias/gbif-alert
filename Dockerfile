# syntax=docker/dockerfile:1.7

# ============================================================================
# Stage 1: frontend build
# ============================================================================

FROM node:22-bookworm-slim AS frontend
WORKDIR /build

# Install npm deps (separate layer for cache-friendliness).
# `--include=optional` works around npm/cli#4828, where platform-specific
# native bindings (rolldown, esbuild, etc.) listed as optional deps are
# sometimes skipped when the lock file was generated on a different host.
COPY package.json package-lock.json ./
RUN --mount=type=cache,target=/root/.npm npm ci --include=optional

# Build the Vite bundle. Output goes to /build/static_global/vite/.
COPY assets/ assets/
COPY vite.config.ts tsconfig*.json ./
RUN npm run vite-build

# ============================================================================
# Stage 2: final runtime image
# ============================================================================

FROM python:3.14-slim AS app

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    DJANGO_SETTINGS_MODULE=djangoproject.settings \
    PATH="/app/.venv/bin:$PATH"

# Runtime system deps:
#  - libgdal-dev: GeoDjango bindings link against it; the runtime needs
#    the shared library (the headers come along, slightly oversized).
#  - gettext: needed by `manage.py compilemessages` at build time.
#  - curl: handy for ad-hoc healthchecks; small.
RUN apt-get update && apt-get install -y --no-install-recommends \
        libgdal-dev \
        gettext \
        curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# uv binary from the official distroless image (pinned).
COPY --from=ghcr.io/astral-sh/uv:0.9.26 /uv /uvx /bin/

# Python deps in a cache-friendly layer (invalidates only when
# pyproject.toml or uv.lock changes). --no-install-project: the app is
# package-mode=false. --no-dev: runtime image excludes dev deps.
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-install-project --no-dev

# Application source.
COPY . .

# Built frontend assets from Stage 1 (overlays whatever was in the source).
COPY --from=frontend /build/static_global/vite ./static_global/vite

# Build-time Django steps. Dummy env vars so settings.py loads without
# raising ImproperlyConfigured.
RUN SECRET_KEY=build-only \
    DATABASE_URL=sqlite:///tmp/build.sqlite3 \
    DJANGO_ALLOWED_HOSTS=localhost \
    SITE_BASE_URL=http://localhost \
    SITE_NAME=build \
    python manage.py collectstatic --noinput && \
    SECRET_KEY=build-only \
    DATABASE_URL=sqlite:///tmp/build.sqlite3 \
    DJANGO_ALLOWED_HOSTS=localhost \
    SITE_BASE_URL=http://localhost \
    SITE_NAME=build \
    python manage.py compilemessages

# Stamp the build version. Read at runtime by the footer via
# dashboard.utils.human_readable_git_version_number(). Empty (a plain local
# build with no --build-arg) writes an empty file, which the resolver treats
# as absent and falls through - no regression. CI passes the real value:
# release.yml -> the tag, image.yml -> `git describe --always --tags`.
ARG VERSION=""
RUN printf '%s' "$VERSION" > VERSION

# Non-root user.
RUN groupadd --system app && \
    useradd --system --gid app --home-dir /app --shell /usr/sbin/nologin app && \
    chown -R app:app /app
USER app

EXPOSE 8000

# Shell-form CMD so ${GUNICORN_WORKERS:-3} is expanded at runtime. tini
# (provided by `init: true` in compose, or `--init` for `docker run`) is
# PID 1 for clean signal handling.
#
# Self-heal any maintenance flag stranded by an interrupted import (e.g. a
# redeploy that SIGKILLed the import) before serving. Non-fatal (`;`, the command
# always exits 0) so a transient cache hiccup never blocks startup. Only the web
# service uses this default CMD; rqworker/migrate override `command:`. `exec`
# keeps gunicorn as the signalled process under tini.
#
# --limit-request-line raises gunicorn's 4094-byte default to its maximum. The
# filter params are compactly encoded (see dashboard/id_lists.py) so this is
# headroom rather than the fix: an instance whose alerts select many hundreds
# of species should still fit well under 4094.
#
# gthread workers rather than the default sync ones: a sync worker that spends
# longer than --timeout (30 s) on one request is killed mid-response, and a
# large alert feed export (CSV/GeoJSON, streamed) can take that long. The client
# then gets HTTP 200 and a silently truncated file. A gthread worker's main loop
# keeps reporting to the arbiter while its threads serve long requests.
CMD python manage.py clear_stale_import_maintenance; \
    exec gunicorn djangoproject.wsgi \
        --bind 0.0.0.0:8000 \
        --workers ${GUNICORN_WORKERS:-3} \
        --worker-class gthread \
        --threads 4 \
        --limit-request-line 8190 \
        --access-logfile - \
        --error-logfile -
