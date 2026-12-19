# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

GBIF Alert is a Django-based early alert system for invasive species using GBIF data. It monitors species and notifies users of new occurrences via email. The primary production instance is LIFE RIPARIAS Early Alert (https://alert.riparias.be).

## Tech Stack

- **Backend:** Python 3.13+ (Docker image and CI use 3.14), Django 5.2 (GeoDjango), PostgreSQL/PostGIS 3.1+, Redis/Valkey (django-rq)
- **Frontend:** TypeScript, Vue.js 3, PrimeVue (Aura preset), Vue Router, Pinia, OpenLayers (maps), D3.js (charts)
- **Build tools:** uv (Python), npm + Vite (frontend)

## Commands

### Django Settings
The settings module is always `djangoproject.settings` (the `manage.py`/`wsgi`/`asgi`
default) - just run `python manage.py <command>`, no `DJANGO_SETTINGS_MODULE` override
needed. It loads `.env` from the project root, reads env vars (see `.env.example`), then
imports an optional `djangoproject/local_settings.py` as an escape hatch on top.

On macOS, GeoDjango needs explicit library paths - set `GDAL_LIBRARY_PATH` and
`GEOS_LIBRARY_PATH` in `.env` (or `local_settings.py`). With Homebrew these are
typically:

    GDAL_LIBRARY_PATH=/opt/homebrew/lib/libgdal.dylib
    GEOS_LIBRARY_PATH=/opt/homebrew/lib/libgeos_c.dylib

### Setup
```bash
uv sync                 # Install Python dependencies
npm install             # Install frontend dependencies
```

### Development
```bash
npm run vite-dev                           # Start Vite dev server (HMR)
uv run python manage.py runserver        # Start Django dev server
uv run python manage.py rqworker default # Start Redis queue worker
```

### Testing & Type Checking
```bash
uv run pytest                                       # Run all tests (builds the Vite bundle first)
uv run pytest dashboard/tests/models                # Run specific test directory
uv run pytest dashboard/tests/commands/test_import_observations_logic.py # Import tests
uv run mypy .                                       # Type checking (Python)
npm run typecheck                                   # Type checking (TypeScript + Vue, via vue-tsc)
```

### Code Formatting
```bash
black .       # Format Python code (always run after changes)
prettier      # Format JS/TS/Vue code (configure editor for format-on-save)
```

### Translations
```bash
uv run python manage.py makemessages --ignore="node_modules/*" -l fr -l nl -l nb  # Update PO files
uv run python manage.py compilemessages --ignore=.venv --ignore=node_modules  # Compile MO files
```

### Key Management Commands
```bash
uv run python manage.py import_observations              # Import GBIF occurrence data
uv run python manage.py send_alert_notifications_email   # Send notification emails
uv run python manage.py refresh_materialized_views       # Refresh DB materialized views
uv run python manage.py migrate_new_seen_unseen          # Update seen/unseen status
uv run python manage.py load_area <path> --name-field <f> # Import public areas from a file
```

### Production Build
```bash
npm run vite-build      # Build optimized frontend bundle
```

### Regenerate TypeScript types (after any API change)
```bash
npm run generate-types  # Exports OpenAPI schema, writes assets/frontend/types/api.ts
```

## Architecture

### Django Apps
- **`dashboard/`** — Main app containing all core logic: models, views, templates, management commands, and tests
- **`page_fragments/`** — Small app for admin-editable page content blocks (uses `templatetags` for rendering)
- **`djangoproject/`** — Django project settings (`settings.py`), env-driven with an optional `local_settings.py` escape hatch (template: `local_settings.template.py`)

### Configuration System
Each GBIF Alert instance is configured via environment variables (see `.env.example`): `settings.py` builds the `GBIF_ALERT` dict (site name, palette, enabled languages, GBIF download credentials, map defaults) from them. Settings that can't be expressed as env vars - notably the `PREDICATE_BUILDER` callable that defines the GBIF search query - go in an optional `local_settings.py`, imported on top of the env-driven config. This is how different instances target different species/regions.

### Frontend-Backend Integration
Single-page application: all pages are served by the `spa_shell` Django view, which injects a `gbif-alert-nav-config` JSON block (site name, enabled languages, auth state) and loads the Vite bundle. Vue Router (history mode) handles client-side routing. Pinia manages shared state (active filters). A Django catch-all pattern in `djangoproject/urls.py` forwards unmatched paths to the SPA shell.

The API layer is Django Ninja at `/api/v2/`. Schemas live in `dashboard/api_v2_schemas.py`. TypeScript types are auto-generated from the OpenAPI spec via `npm run generate-types` and committed to `assets/frontend/types/api.ts`.

Frontend source lives entirely in `assets/frontend/` (Vite-managed). The old `assets/ts/` directory has been removed.

### Views Organization (`dashboard/views/`)
- `pages.py` — `spa_shell` view + legacy page stubs
- `maps.py` — Map tile endpoints (still used by the SPA map components)
- `api_v2.py` — Django Ninja v2 API (main API for the SPA)
- `public_api.py` — Legacy public REST API (WFS + some endpoints; partially superseded by v2)

### Observation Import Pipeline (`import_observations` command)
This is the most critical and performance-sensitive process. It:
1. Triggers a GBIF download based on the configured predicate
2. Processes the Darwin Core Archive file
3. Loads observations into the database in a single transaction
4. Deletes observations from previous imports to avoid duplicates
5. Runs in maintenance mode (site unavailable during import)

This pipeline is performance-sensitive: batch database operations to avoid N+1 queries.

### Observation Identity
Observations are identified across imports by `stable_id` - a SHA1 hash of `occurrence_id` + `dataset_key`. When an observation is re-imported, the new record inherits from the one it replaces: `initial_data_import` (via `_set_initial_data_import`, so "first seen" survives), its comments (repointed in `_batch_insert_observations`), and its seen/unseen status (see below). The replaced record is resolved for a whole chunk at a time in a single query (`fetch_existing_by_stable_id`); this is the import's hottest path, so do not reintroduce a per-observation lookup.

### Seen/Unseen Status
`ObservationUnseen` records track which observations each user hasn't seen. An observation is "unseen" if it matches a user's alert AND is newer than their notification delay setting. The `migrate_unseen_observations()` function updates these during import.

### Internationalization
- Backend/templates: Standard Django i18n (`gettext`, `trans` template tag). Supported locales: English, French, Dutch, Norwegian Bokmal, European Portuguese, German.
- Vue components: `vue-i18n` with translations in `assets/frontend/translations.ts` (keep keys alphabetically sorted)
- Database content: Translated via `django-modeltranslation` in Django Admin

### Background Tasks
Redis + django-rq handles long-running tasks (e.g., "mark all observations as seen"). Run a worker with `python manage.py rqworker default`.

### GIS/WFS
The app provides an OGC Web Feature Service endpoint at `/api/wfs/observations` via `django-gisserver`.

## Branching & Deployment
- Never commit directly to `main`
- Feature branches → merge to `devel` (auto-builds + redeploys the devel instance from the GHCR image; the demo instance is bumped manually to stable releases) → merge to `main` → tag `v*` to publish a release image; production rolls forward by bumping `GBIF_ALERT_TAG` (see INSTALL.md "Upgrades")
- CI runs Django tests + mypy + the frontend type check on every push (GitHub Actions)

## Versioning
The footer version is stamped into the Docker image at build time (`release.yml` uses the git tag; `image.yml` uses `git describe`), so no manual `VERSION` edit is needed - see CONTRIBUTING.md "How to release a new version". Bumping `pyproject.toml` is optional metadata only (`package.json` no longer carries a version).

## Code Style
- Python: `black` formatting, imports at top of file (stdlib → third-party → local), avoid local imports unless circular dependency
- JS/TS/Vue: `prettier` formatting