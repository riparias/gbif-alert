# Development setup and notes

## Technological backbone
- [Python](https://www.python.org/) 3.13+, [(Geo)Django](https://www.djangoproject.com/) 5.2, [PostgreSQL](https://www.postgresql.org/), [PostGIS](https://postgis.net/) 3.1+, [Redis](https://redis.io/) (or [Valkey](https://valkey.io/)), [TypeScript](https://www.typescriptlang.org/) and [Vue.js v3](https://vuejs.org/)
- UI components: [PrimeVue](https://primevue.org/) v4
- [uv](https://docs.astral.sh/uv/) is used to manage dependencies (use `uv add`, `uv sync`, ... instead of pip).

## Dev environment configuration
- Python>=3.13, PostGIS>=3.1, Redis (or Valkey) and `npm` are required
- Use [uv](https://docs.astral.sh/uv/) to create an isolated virtualenv and install dependencies (`uv sync`)
- Configure the app via environment variables. Copy `.env.example` at the project root to `.env` and fill in the values:
   ```
   cp .env.example .env
   $EDITOR .env
   ```
   For dev, you typically want:
   ```
   DEBUG=True
   SECRET_KEY=anything-not-empty
   DJANGO_ALLOWED_HOSTS=localhost,127.0.0.1
   SITE_BASE_URL=http://localhost:8000
   SITE_NAME=GBIF Alert (dev)
   DATABASE_URL=postgis://gbif:gbif@localhost:5432/gbif_alert_dev
   RQ_REDIS_URL=redis://localhost:6379/0
   ```
- For settings that cannot be expressed as env vars (e.g. a custom `PREDICATE_BUILDER` callable), copy `djangoproject/local_settings.template.py` to `djangoproject/local_settings.py` and edit. This file is gitignored and imported as an escape hatch after the env-driven settings.
- Django is pointed at `djangoproject.settings` (the canonical entry point - it loads `.env`, then reads env vars, then imports `local_settings.py` as the escape hatch).

## Adding a new environment-driven setting

When you make `settings.py` read a new environment variable, you must also
forward it in **both** compose files (`docker-compose.yml` and
`docker-compose.dokploy.yml`), in the shared `x-app-env` anchor.

Why: Dokploy's Environment tab and a plain `.env` only feed compose's
*interpolation* context - a variable reaches a container **only if the anchor
references it** (`MY_VAR: ${MY_VAR:-default}`). A setting read by `settings.py`
but missing from the anchor is silently dropped: it stays at its unset default
in every Docker/Dokploy deploy, and no error is raised. This is exactly how the
GBIF download bounding box shipped broken - the code read the four
`GBIF_DOWNLOAD_{LAT,LON}_{MIN,MAX}` vars, but the anchor never forwarded them,
so the box vanished from the download predicate while country/year (which *were*
in the anchor) kept working.

Rules of thumb when adding one:

- Match the compose default to the `settings.py` default
  (`DJANGO_LOG_LEVEL: ${DJANGO_LOG_LEVEL:-INFO}`). An unset var interpolates to
  an **empty string**, not "absent" - so `${VAR:-}` forces `VAR=""` in the
  container. Only use `${VAR:-}` when `settings.py` treats `""` the same as
  unset.
- If the setting has a *dynamic* default that must stay unset to work (e.g. the
  HTTPS-hardening flags default to `str(not DEBUG)` and auto-enable in
  production), do **not** forward it - injecting `""` would read as `False` and
  disable it. Add it instead to `NOT_FORWARDED` in
  `dashboard/tests/test_compose_env_coverage.py` with a one-line reason.

`dashboard/tests/test_compose_env_coverage.py` enforces this: it parses every
env var `settings.py` reads and fails CI if one is neither forwarded by both
anchors nor allow-listed. So "forgot to update the anchor" is a red test, not a
silent production regression.

## Testing / typing
This project provides the following tools to ensure the application and code stays in a decent state:

### Running all tests (`pytest`)

All tests - Django unit tests, API tests, and Playwright browser tests - run via a single command:

```
$ pytest
```

pytest is configured in `pyproject.toml` (`testpaths = ["dashboard/tests"]`). The command automatically runs `npm run vite-build` before the tests start, so the Playwright tests always have an up-to-date frontend bundle.

To run a single test file:

```
$ pytest dashboard/tests/models/test_alert.py
```

To run a single test:

```
$ pytest dashboard/tests/models/test_alert.py::test_has_unseen_observations_true
```

> **Note:** tests run with `DJANGO_SETTINGS_MODULE=djangoproject.settings` (configured in `pyproject.toml` under `[tool.pytest.ini_options]`). Safe test env defaults (DB URL, GBIF creds, etc.) are provided via the `pytest-env` plugin in the same section, so a clean checkout can run tests without any local `.env`. Your own `.env` (if present) takes precedence.

### Typing

Python can be checked with `$ mypy .`, the frontend (TypeScript and Vue single-file
components) with `$ npm run typecheck` (vue-tsc; Vite strips types without checking
them, so this is the only static check the frontend gets).

Those should be run frequently on the developer's machines, but will also be executed by GitHub actions each time the code is pushed to GitHub (see the CI-CD section)

## CI-CD

We make use of GitHub Actions when possible. They're currently used to:

- Run Django tests, `mypy` and the frontend type check on every push
- Automatically deploy the `devel` branches to the respective server when code is pushed (see `Working with 
  branches` below) 

## Working with branches

While deployment in production is currently manually run, it's crucial to keep it in an "always 
deployable" state and code should **never** be committed directly to the `main` branch.

The current workflow is:

1) New features and bug fixes are implemented in their own specific branches (created from `main`). 
2) After being checked locally and deemed satisfactory, the new branch is merged to `devel`
3) `devel` is pushed to GitHub: the updated version can be tested on the development server and shared with stakeholders.
4) after everything is confirmed ok, the `devel` branch is merged to `main`
5) `main` is pushed to GitHub
6) a release is published by tagging `v*` (see "How to release a new version" below); production rolls forward by bumping `GBIF_ALERT_TAG` to the new image (see INSTALL.md "Upgrades")

For small, non-risky changes, steps 1-3 can be avoided by committing directly to the `devel` branch.

## Dependencies

We try to frequently update dependencies. Process is:

- Backend: `$ uv lock --upgrade`
- Frontend: `$ npm-check -u`
- Run unit tests (+ a few manual checks?)
- Commit changes (should include `package.json`, `package-lock.json` and `uv.lock`)

## Frontend-backend integration

The frontend is a Vue 3 single-page application managed by Vite. All pages are served
by the `spa_shell` Django view; Vue Router handles client-side routing.

Frontend source lives in `./assets/frontend/`. The main entry point is `main.ts`.

- npm is used to manage JS dependencies (**npm install** should be run once)
- **During development**, run `npm run vite-dev` to start the Vite dev server (required for HMR)
- **When deploying**, use `npm run vite-build` to produce hashed assets in `./static_global/vite`

### API v2 (Django Ninja)

The new API lives at `/api/v2/` and is built with [Django Ninja](https://django-ninja.dev/).
It is being introduced incrementally as part of the frontend migration.

Django Ninja auto-generates interactive API documentation from the endpoint definitions and
response schemas. While the dev server is running, these are available at:

- **Interactive docs (Swagger UI):** http://localhost:8000/api/v2/docs
- **OpenAPI JSON schema:** http://localhost:8000/api/v2/openapi.json

The OpenAPI JSON schema is also used to generate TypeScript types for the new frontend
via `openapi-typescript`. Run after any API change:

```
$ npm run generate-types
```

This exports the schema from Django (no server required) into `openapi-schema.json`
(gitignored), then generates `assets/frontend/types/api.ts` (committed).
Re-run and commit `api.ts` whenever an endpoint or schema changes.

Endpoints are defined in `dashboard/api_v2.py`; response schemas in `dashboard/api_v2_schemas.py`.

## Code formatting

We use `black` (for Python code) and `prettier` (for JS/TS/Vue/CSS) to automatically and consistently format the source code.
Please configure your favorite editor/IDE to format on save.

Prettier's settings live in `.prettierrc.json` (4-space indent, 100-column lines - chosen to
match the code that was already there). Do not run bare `prettier` on the repository: it would
also reformat Markdown, JSON and the GitHub workflow files, which are not in scope. Use the npm
scripts, which target `assets/frontend/` only:

```bash
$ npm run format         # format the frontend in place
$ npm run format-check   # check only - this is what CI runs
```

CI fails on unformatted frontend files. The one-time formatting pass that introduced these rules
is listed in `.git-blame-ignore-revs`; run
`git config blame.ignoreRevsFile .git-blame-ignore-revs` once so `git blame` skips it.

## Observation import mechanism

The observation data shown in the webapp can be automatically updated by running the `import_observations` management 
command. This one will trigger a GBIF Download for our search of interest (based on the predicate builder function from the config file) and 
load the corresponding observations into the database. At the end of the process, observations from previous data 
imports are deleted, to avoid duplicates.

The data import history is recorded with the DataImport model, and shown to the user on the "about" page.

=> For a given observation, Django-managed IDs are therefore not stable. A hashing mechanism (based on `occurrenceId` 
and `DatasetKey`) to allow recognizing a given observation is implemented (`stable_id` field on Observation).

### Verification status mapping

An observation's `verified` flag comes from its `identificationVerificationStatus`, looked up in
`dashboard/verification_status_classification.json` (values not in that file count as unverified).
The `Verification status mapping` GitHub Action keeps it current: every Monday it runs
`scripts/update_verification_status_mapping.py`, which lists every value in GBIF with a SQL download,
classifies the new ones with simple rules and opens a pull request against `devel`.

To review such a PR: check every value proposed as verified, and skim the unverified ones for missed
verified values (often non-English). Change a verdict by editing the JSON on the PR branch, and if it
contradicts the rules, add an exception in the script too (a test keeps both in sync). No new PR is
opened while one is still open. The script also runs locally, e.g. with `--download-key` to reuse a
download or `--continent EUROPE` to narrow the scope.

## Areas import mechanism

The application allows storing Areas (multipolygons) in the database for observation filtering and to display as map 
overlays. Each area can be either user-specific, either public. For now, there are 
3 ways to load a new area in the system:

- Administrators can use the Admin section to hand-drawn the area over an OSM background
- Administrators with a shell access The custom `load_area` management command can be used to directly import complex polygons from a file 
  source (shapefile, GeoJSON, ...)
- Users can upload their own areas via the web interface (development in progress

An operator (superuser) can also create a shared area directly over the API, without shell
access: POST GeoJSON to `/api/v2/areas/` with `"shared": true`, or upload a file to
`/api/v2/areas/from-file/` with the `shared` form field set. Both routes are restricted to
superusers for shared areas, and area names must be unique among shared areas.

### How to use the `load_area` command to import a new public Area

Run `$ python manage.py load_area <path/to/file> --name-field <attribute>`. Each feature of the file's first
layer becomes a public area, named after `<attribute>`. Any format GDAL reads works (shapefile, GeoJSON,
GeoPackage, ...); the geometry is reprojected automatically. Files that need more (tags, computed names,
filtering) are better loaded through the API above, or with a small custom script.

Instance-specific area data is not kept in this repository. The RIPARIAS areas and the custom scripts that
loaded them are archived in [riparias/early-alert-webapp](https://github.com/riparias/early-alert-webapp).


## Users

The web application handle three categories of users:

- Anonymous users can access the website and visualize the observation data via the dashboard. For Django, they are 
  unauthenticated.
- Registered "normal" users can do all what can anonymous users can do + create and configure their alerts. Those users can 
  sign up directly thanks to a specific form (an e-mail address is required because it is needed for e-mail 
  notifications). For Django, they are regular users without any specific group or permission (**not** 
  staff, **not** superuser)
- Admins can do all that registered users can do + access the admin interface to configure the web application. For 
  Django, they have the **staff** and **superuser** flags set. Admins can be created by different means, for example 
  being upgraded to this status by an existing Admin after registering as a normal user, or via Django's 
  `createsuperuser` management command.
  
## Use of Redis

Redis/Valkey is a hard local-dev dependency. It's used for two things:

1. With [django-rq](https://github.com/rq/django-rq) to manage queues for long-running tasks (as of 2023-08: mark all observations as seen).
2. As Django's cache backend, which `django-maintenance-mode` uses to share the maintenance flag across processes (gunicorn workers, the rqworker container, the `import_observations` command, and `manage.py maintenance_mode on/off` from your terminal).

Install a Redis or Valkey instance on your development machine and make sure it's listening on the default `localhost:6379`. On macOS the easiest path is `brew install valkey && brew services start valkey`. The Django settings default to `redis://localhost:6379/0` for both the cache and the RQ broker, so no env vars are needed for the standard setup; override `RQ_REDIS_URL` (and optionally `CACHE_URL`) in your `.env` if you run it elsewhere or want to isolate the cache on a different Redis DB.

Then run a worker for the default queue with `$ python manage.py rqworker default`, and another for the admin's management commands with `$ python manage.py rqworker admin`. On macOS, prefix the admin worker with `OBJC_DISABLE_INITIALIZE_FORK_SAFETY=YES`: its jobs make HTTP calls in a forked process, which macOS otherwise kills ("Work-horse terminated unexpectedly"). Linux, and so the Docker images, are not affected.

If you skip this step:

- `manage.py runserver` will still render pages because `CacheBackend` swallows cache errors and falls back to "not in maintenance mode", but every request logs a warning and `manage.py maintenance_mode on` silently no-ops.
- RQ features (queued jobs, scheduled imports run via `rqworker`) won't work at all.

## Maintenance mode

We make use of [django-maintenance-mode](https://github.com/fabiocaccamo/django-maintenance-mode), configured with its `CacheBackend` so the flag is shared across all processes through the Django cache (see above).

Maintenance mode will be set during each (observation) data import (data would be inconsistent at this stage, so we don't
want to let users access the website, nor send e-mail notifications).

This tool can also be used to manually activate maintenance mode during complex maintenance tasks, look at 
[django-maintenance-mode documentation](https://github.com/fabiocaccamo/django-maintenance-mode).

If the cache is misconfigured or unreachable in production, `CacheBackend` logs a warning and returns `MAINTENANCE_MODE_STATE_BACKEND_FALLBACK_VALUE` (set to `False` in `settings.py`) - so a Valkey outage degrades to "site stays up, maintenance toggle silently no-ops" rather than 5xx-ing every request.

## Internationalization (i18n)

- For template-based / backend translations, we use the standard Django i18n tools (see [Django documentation](https://docs.djangoproject.com/en/4.1/topics/i18n/)) 
- For Vue components, we use https://vue-i18n.intlify.dev/ instead.
- Data-related translations that should be provided directly in the database via Django Admin: page fragments, vernacular names, ...

### How to update translations: Django
- In code, use the appropriate `gettext` functions (e.g. `_()`, `gettext()`, `ngettext()`, etc.), the `trans` template tag, etc.
- Update PO files with `$ python manage.py makemessages --ignore="node_modules/*" -l fr -l nl -l nb`
- Fill in the translations in the PO files
- Compile the PO files to MO with `$ python manage.py compilemessages --ignore=.venv --ignore=node_modules`

### How to update translations: Vue
- Update the `messages` object in assets/frontend/translations.ts. Please keep the keys in alphabetical order.

### How to add a new language

A new language is a code change, released like any other, because the interface texts live in the codebase. Every
instance gets it, and each one opts in with `ENABLED_LANGUAGES`. Norwegian Bokmal (`nb`) was added this way.

1. **Pick the language code.** Prefer a code Django ships a translation for (look for
   `django/conf/locale/<code>/` in the Django package): the Django admin, form errors and date formats then come
   translated for free. That is why Norwegian is `nb` and not `no`.
2. **Declare it.** Add `("<code>", _("<English name>"))` to `LANGUAGES` in `djangoproject/settings.py`.
3. **Create the migrations.** Run `uv run python manage.py makemigrations` and commit the result. It adds the language's
   column to every translated model field (see each app's `translation.py`: species vernacular names, alert template
   names and descriptions, page fragments), and to the choices of the user's language setting.
4. **Translate the backend texts.** Run
   `uv run python manage.py makemessages --ignore="node_modules/*" -l <code>`, which creates the PO files under
   `dashboard/locale/<code>/` and `djangoproject/locale/<code>/`. Translate them, the notification email included. Then
   check with `uv run python manage.py compilemessages --ignore=.venv --ignore=node_modules` (the compiled MO files are
   not committed: CI and the Docker image build them). An untranslated text shows in English.
5. **Translate the Vue texts.** Add a `<code>: { ... }` block to `assets/frontend/translations.ts` with every key of the
   `en` block, in the same alphabetical order. A missing key shows the English text.
6. **EU emblem (optional).** On an instance showing the EU funding acknowledgement, the emblem is an image with the
   wording typeset in it. Add `eu-funded-<code>.png` and `eu-funded-<code>-negative.png` to
   `static_global/eu-funding/` (see `PROVENANCE.md` there for the source), otherwise the English one is shown.
7. **Document it.** List the code in `.env.example` (the `ENABLED_LANGUAGES` comment) and in `INSTALL.md` (the
   supported languages and the `ENABLED_LANGUAGES` setting), and add a `CHANGELOG.md` entry.

The API, the Vue components, the map tiles, the WFS service and the notification email take their language list from
`LANGUAGES`: they need no change.

Once the release is deployed, each instance that wants the language:

- adds the code to its `ENABLED_LANGUAGES`;
- fills in the translated content in the Django admin: species vernacular names (one field per language, also importable
  from CSV/XLSX with a `vernacular_name_<code>` column, or through the API's `vernacularNames`), alert templates and page
  fragments. Nothing is filled in automatically. Until it is, page fragments and alert templates show their English
  text, and species show their scientific name.

## How to release a new version

Releases are built and published automatically by `.github/workflows/release.yml`
when a `v*` tag is pushed: the image is pushed to GHCR
(`ghcr.io/riparias/gbif-alert`) and stamped with the tag, which the footer
displays. No manual `VERSION` file edit is needed.

The recommended flow uses `scripts/prepare-release.sh`, which handles the
mechanical, error-prone parts (version normalization, the `pyproject.toml` +
`uv.lock` bump, the `CITATION.cff` bump for stable releases, and a
`CHANGELOG.md`/tag sanity check) and then prints the git
commands for you to run. It never commits, tags, or pushes - you do.

### Releasing

1. Make sure all tests pass and `mypy` and `npm run typecheck` report no errors.
2. Write the `CHANGELOG.md` entry for the new version. The script checks that a
   matching top entry exists, but does not write it for you. The entry also
   becomes the GitHub release notes.
3. Run the helper with the version you are releasing (any of `2.0.0-rc1`,
   `2.0.0rc1`, `v2.0.0-rc1`):
   ```
   $ ./scripts/prepare-release.sh 2.0.0-rc1
   ```
   It bumps `pyproject.toml` + `uv.lock`, verifies they are in sync, and prints
   the exact `git add` / `commit` / `tag` / `push` commands. For a stable
   release it also sets `version` and `date-released` in `CITATION.cff` (the
   date comes from the `CHANGELOG.md` heading, so write it as
   `# 2.0.0 (YYYY-MM-DD)`).
4. Run those printed commands, minding the branch rule:
   - **Stable release** (`v2.0.0`): merge `devel` to `main` *before* tagging.
   - **Pre-release / RC** (`v2.0.0-rc1`): stay on `devel`; do *not* merge to
     `main` (a candidate is promoted to `main` only once the final version is
     cut). The tag can sit on either branch - `release.yml` triggers on the
     tag, not the branch.
5. Bump `GBIF_ALERT_TAG` on each instance (see INSTALL.md "Upgrades") to roll
   the new image out.

Pushing the tag triggers `release.yml`, which builds and pushes
`ghcr.io/riparias/gbif-alert:<version>` stamped with the tag. A stable tag also
moves `:latest` and the floating `:2.0` tag, and creates the GitHub release
(with the `CHANGELOG.md` section as notes), which Zenodo archives under a new
DOI - so a stable release needs no manual step on GitHub or Zenodo. A
pre-release tag (`v2.0.0-rc1`) publishes only `:2.0.0-rc1`, leaves `:latest`
untouched and creates no GitHub release (and thus no DOI). The footer version
is auto-stamped: release images show the tag (`v2.0.0`); `devel`/`main` images
show a `git describe` string (e.g. `v1.0.0-42-gabc123`).

### What the helper does (releasing by hand)

`prepare-release.sh` just wraps the steps below; run them directly if you prefer
a manual release or want to understand the moving parts. The version has two
forms that must agree: the **git tag** is SemVer (`v2.0.0-rc1`, *with* the
hyphen) and the **`pyproject.toml`** version is PEP 440 (`2.0.0rc1`, *no*
hyphen).

1. Set the `pyproject.toml` version to the PEP 440 form and refresh the lock in
   one step: `uv version 2.0.0rc1` (this updates both `pyproject.toml` and
   `uv.lock`). The version is not load-bearing for the footer, which reads the
   git tag, but `uv.lock` pins it too - skip the lock refresh and the Docker
   build's `uv sync --frozen` fails on the mismatch.
2. For a stable release only, set `version` (`2.0.0`) and `date-released` in
   `CITATION.cff`. Pre-releases get no DOI, so the citation keeps naming the
   last stable version.
3. Commit `CHANGELOG.md`, `pyproject.toml`, `uv.lock`, and `CITATION.cff`.
4. Tag with the SemVer form and push the branch and the tag:
   ```
   $ git tag v2.0.0-rc1
   $ git push origin devel        # or main, for a stable release
   $ git push origin v2.0.0-rc1
   ```

## How to link to a GBIF alert instance with specific filters

The index page (`/`) reads filters from URL query parameters. All parameters are optional and can be combined.

| Parameter               | Type                              | Example                      |
|-------------------------|-----------------------------------|------------------------------|
| `speciesIds`            | id list                           | `speciesIds=2,14,15`         |
| `datasetIds`            | id list                           | `datasetIds=5`               |
| `basisOfRecordIds`      | id list                           | `basisOfRecordIds=1`         |
| `areaIds`               | id list, or `none`                | `areaIds=1`                  |
| `initialDataImportIds`  | id list                           | `initialDataImportIds=3`     |
| `startDate` / `endDate` | date string                       | `startDate=2024-01-01`       |
| `status`                | `viewed` / `notViewed` / `all`    | `status=all`                 |
| `verifiedFilter`        | `verified` / `unverified` / `all` | `verifiedFilter=verified`    |
| `areaFilterMode`        | `inside` / `approaching` / `both` | `areaFilterMode=approaching` |
| `approachingDistanceKm` | float                             | `approachingDistanceKm=5.0`  |

### Id lists

An id list accepts two interchangeable spellings, which may be mixed:

- **repeated:** `speciesIds=2&speciesIds=14&speciesIds=15`
- **compact:** `speciesIds=2,14,15`, where consecutive ids may be collapsed into
  an inclusive range - `speciesIds=2-15,42`

Prefer the compact form for a long selection: one parameter per id runs into the
web server's request-line limit at a few hundred ids. The app writes the compact
form itself, so a URL copied from the address bar is already compact. See
`dashboard/id_lists.py`.

### Parameters with a non-obvious default

- **`areaIds`** - an instance may pre-select an area
  (`Area.is_default_home_filter`). Omitting `areaIds` applies that default, so a
  link that wants *no* area filter has to say `areaIds=none` explicitly.
- **`status`** - the default depends on the visitor. Signed in, the page shows
  unseen observations unless the link says `status=all` or `status=viewed`.
  Signed out, there is no status filter unless the link asks for one.

Examples:

- `https://alert.riparias.be/?speciesIds=2,14,15`
- `https://alert.riparias.be/?speciesIds=2&areaIds=1`
- `https://alert.riparias.be/?speciesIds=2-15,42&status=all&areaIds=none`

> These are the index page's parameters, which are those of API v2. The internal
> endpoints behind the map layers take the same filters under bracketed names,
> and spell one of them differently (`datasetsIds[]`, not `datasetIds`).
