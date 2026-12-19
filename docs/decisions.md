# Decisions

An append-only record of how this codebase got where it is: newest entries at
the bottom, never edited once written. Three lines per entry - anything longer
needed a design document instead.

## 2026-07-27 - Observations map height is measured, not computed in CSS

**What:** The map fills the viewport down to the footer via a composable that
measures its own document offset, with a floor at the old fixed 480px.
**Why:** How far down the page the map starts differs per page and depends on
the welcome text, an operator-editable page fragment of unknowable height.
**Rejected:** `calc(100dvh - Npx)`, which needs that offset as a constant;
and aligning the map to the sidebar, which the short alert detail sidebar would
have made shorter rather than taller.

## 2026-07-28 - Index the observation date and the per-user unseen lookup

**What:** Concurrent btree indexes on `Observation(date, id)` and
`ObservationUnseen(user, observation)`, the unseen filter rewritten to use the
latter, and a `VACUUM ANALYZE` closing `import_observations`.
**Why:** The default list sorted the whole table on every load, and the import
rewrites the table wholesale, so index-only scans did a heap fetch per index
entry (199970 of them, 85ms) until something vacuumed.
**Rejected:** Keeping the `observationunseen__in=<subquery>` form, which
self-joins the unseen table and left the new index at zero scans; and a plain
`CREATE INDEX`, which write-locks `dashboard_observation` for its duration.

## 2026-07-28 - Drop the FK index on ObservationUnseen.user_id

**What:** `db_index=False` on the `user` FK, dropping
`dashboard_observationunseen_user_id_c919a467` concurrently in migration 0038.
**Why:** The `(user_id, observation_id)` index added the same day serves every
lookup a `(user_id)` index can, so the FK index was only write cost on a table
the import rewrites in full.
**Rejected:** Also dropping the `observation_id` FK index, redundant against the
same-day unique constraint on `(observation_id, user_id)` by the same argument -
but it is the table's most-scanned index and the smaller one to walk.

## 2026-07-29 - Read DwCA archives through iter_terms

**What:** Upgraded python-dwca-reader to 0.17.1 and switched the import to the
positional iter_terms API, narrowing the discovery pass to three terms.
**Why:** About 12x faster archive parsing, from dropping a per-open full-file
index scan and a 230-key dict built for every row. Worth roughly 5% of a real
import: parsing was never the bottleneck, database work is.
**Rejected:** Upgrading without adopting iter_terms - it left the largest
proportional gain unclaimed for our 230-column archives.

## 2026-07-29 - One query per observation for the replaced-observation lookup

**What:** `Observation.replaced_observation` now does a single `select_related`
slice instead of two `count()` calls, a row fetch and two foreign-key fetches.
**Why:** It runs once per observation on the import's hot path - five queries
per row meant about five million queries on a million-row re-import. Measured
1.25x on the build step, roughly 8 minutes off a million-row import.
**Rejected:** Also deferring the geometry column - measured slower (6.59s vs
5.86s per 3000 rows), because GeoDjango converts it lazily anyway.

## 2026-07-29 - Resolve replaced observations once per chunk

**What:** `_import_all_observations` now pulls raw rows a chunk at a time and
resolves the chunk's stable ids in one `values_list` query, replacing the
per-row lookup; the flush also lost an off-by-one that made the first batch
carry CHUNK_SIZE + 1 rows.
**Why:** 14.1x on the row-building phase (1760s -> 125s projected at 1M rows),
about 27 minutes off a million-row re-import, and it lands within 13s of the
no-lookup floor. Corrects the 1.25x reported for the previous entry, which was
measured at too few rows per run to amortise the fixed archive-open cost - the
real figure for that step alone is 1.38x.
**Rejected:** Keeping the per-row lookup and only widening the chunk size - the
cost was the round trips and the model instantiation per row, not the batch size.

## 2026-07-30 - Benchmark imports against a clone of a real database

**What:** The end-to-end import benchmark now runs against a clone of a real
database (real observation volume, users, alerts, unseen records) rather than a
purpose-built empty one, via `BENCH_DB_NAME` and
`benchmarks/remap_species_to_archive.py`.
**Why:** The empty-table runs reported 1.3-1.4x for the read-path work and 10
minutes for an import that really takes 57-95. With an empty `Observation`
table the per-observation replaced-observation lookup costs one cheap query
instead of five, and `create_unseen_observations` is a no-op with no users - so
the benchmark was measuring a code path production never takes. Re-measured
realistically, the combined change is 2.75x (72.3 -> 26.2 min) and parsing is
3.0% of the original import, not the dominant cost it had been assumed to be.
**Rejected:** Running against the developer database directly - the archive's
taxon keys match none of its species, so the import would have skipped every row
and then deleted all 1,102,040 observations.
## 2026-07-28 - Map tiles filter seen/unseen on (user_id, observation_id)

**What:** The map SQL's status filter is now `user_id = %s` on the joined unseen
row and a `NOT EXISTS` keyed on `(user_id, observation_id)`, instead of the
`id IN (SELECT id ... WHERE user_id = %s)` subquery.
**Why:** The subquery form self-joined the unseen table by primary key just to
read `user_id`, so map tiles missed the `dashboard_ou_user_obs_idx` win the
observation list already got; the map is the heaviest reader of that filter.
**Rejected:** Leaving the map SQL alone as "the ORM path is what matters" - the
two must stay equivalent, and divergent shapes are how they drift apart.

## 2026-07-28 - Species breakdown results tab

**What:** A read-only "Species" results tab, backed by a new
`/observations/species-breakdown/` aggregate endpoint.
**Why:** The sidebar reported how many species matched a search but gave no
way to find out which ones.
**Rejected:** Folding several charts behind a renamed "Chart" tab - it costs
roughly 2.5x for a chart registry serving two charts, and a pie chart is
unreadable at fifty species.

## 2026-08-17 - Expandable details for older data imports

**What:** Older imports on the about-data page became a PrimeVue Accordion whose
panels expand to the same detail block as the most recent import, extracted into
a shared `DataImportDetails` component.
**Why:** The API already returned full details for every import, so the older
ones were summarized purely by the frontend - the data was there but unreachable.
**Rejected:** Dropping the "Show all data imports" button and always rendering
the collapsed accordion - the page's default should stay "one import, fully
described".

## 2026-08-21 - Instance-configurable default area filter on the home page

**What:** A public area can be flagged `is_default_home_filter` in the Django
admin; the home page then opens with it pre-selected, removable like any other
filter via a new `?areaIds=none` sentinel.
**Why:** Instances downloading a bounding box wider than their area of interest
(to spot approaching species) landed visitors on an unfiltered map of the whole
box.
**Rejected:** An env var naming the area - referencing a database row from
`.env` is brittle across databases and renames; and seeding the store without a
URL sentinel, which loses the default on any shared link and resurrects it after
"clear all".
## 2026-08-19 - EU funding acknowledgement, opt-in per instance

**What:** Repository docs and `CITATION.cff` acknowledge the Horizon Europe
grants unconditionally; the footer emblem ships in the codebase but renders only
when an instance sets `SHOW_EU_FUNDING_ACKNOWLEDGEMENT` (default off).
**Why:** The obligation (Grant Agreement Art. 17) is ours, not every deployer's -
an emblem in a shared template would make unrelated instances claim EU support.
**Rejected:** Deployer-supplied footer HTML - the short acknowledgement is
identical on every EU-funded instance, so a boolean beats pasted markup; and
SVG assets - the Commission ships no SVG, and converting the EPS would re-typeset
an emblem that must not be modified.

## 2026-08-21 - Subdivide area geometries for the observation filter

**What:** Every area is stored pre-chopped by `ST_Subdivide` in a derived
`AreaPart` table, and the `inside` filter joins those pieces instead of
intersecting one geometry unioned per request.
**Why:** The GIST index could only prefilter by the union's bounding box, so
filtering ran an exact point-in-polygon test against huge geometries - 16 s for
a 62-area alert over a million observations. Pieces also removed a crash: the
per-request `ST_Union` raised a GEOS TopologyException on self-intersecting
areas.
**Rejected:** Deduplicating with `EXISTS` or with a two-stage `id IN (...)`
query - both defeat the spatial join, measuring 10-30 s and over 40 minutes
against the chosen form's sub-second. A materialized view refreshed at import
time was also rejected: user-created areas would have no pieces until the next
import, forcing a permanent fallback path.

## 2026-08-26 - Auto-deploy the devel instance, not the demo

**What:** The post-build webhook call in `image.yml` now redeploys the `devel`
instance; the demo instance no longer auto-follows the `devel` branch and is
bumped manually to stable releases.
**Why:** The demo is what outsiders evaluate GBIF Alert on, so it should show a
released version rather than whatever last landed on `devel`.
**Rejected:** Keeping both wired (demo and devel each auto-deploying from
`devel`) - that leaves the demo exposed to unreleased regressions, which is the
problem being fixed.

## 2026-08-26 - Full partial update for species, not a tags-only endpoint

**What:** `PATCH /api/v2/species/{id}/` accepts any subset of the create
payload's fields; `null` means "leave unchanged" and `tags` replaces the whole
set.
**Why:** Adding tags was the trigger, but `species_create` already owns the
validation and camelCase error remapping (now the shared
`_species_validation_errors` helper), so covering every admin-editable field
cost little more than tags alone would have.
**Rejected:** A tags-only endpoint - it would have needed a sibling endpoint for
the first vernacular-name fix. Append-only tag semantics were rejected too:
replacement matches create, and leaves removal possible.

## 2026-08-26 - Dataset names come from the GBIF registry, after the transaction

**What:** Restored the registry lookup that names datasets whose download
carries an empty `dwc:datasetName`; it now runs after the import transaction
commits, and an empty incoming name no longer overwrites a stored one.
**Why:** The workaround for issue #41 was commented out during a GBIF outage and
then deleted outright by the `run_import` refactor, leaving 236 of 272 datasets
unnamed on the OneSTOP instance; naming is cosmetic, so it must not be able to
hold a write transaction open or roll a good import back.
**Rejected:** Doing the lookup inside the transaction, where the old hack lived -
zero blank-name window, but hundreds of blocking HTTP calls on the import's
critical path.

## 2026-09-01 - Filter id lists get a compact query-string encoding

**What:** `speciesIds` and the other id filters now travel as one comma/range
value (`speciesIds=1-350,402`) on the API, the tile endpoints and the index-page
address bar; the repeated-parameter spelling is still accepted everywhere.
**Why:** An alert selecting a few hundred species produced a ~7 KB request line
on every observation and map-tile request, past gunicorn's 4094-byte default, so
the alert page was simply broken on such an instance.
**Rejected:** Sending an `alertId` the server expands - a constant-size URL and
a tighter fit for the reported case, but no help to a visitor who hand-picks the
same species on the index page. Also rejected: raising the gunicorn limit alone,
which moves the ceiling instead of shrinking the request (the limit was raised
too, but as headroom).

## 2026-09-03 - Deduplicate tile output after the tile restriction, not before
**What:** The tile subquery no longer uses DISTINCT; the hexagon and min/max
endpoints count `DISTINCT id`, the point endpoint deduplicates its tile-sized
CTE, and the area parts (plus, outside parts mode, the observations) are
restricted to the tile envelope expanded by two hexagon sizes.
**Why:** DISTINCT inside the subquery blocked subquery pull-up, so every tile of
a 152k-observation alert sorted all its observations and cross-joined them with
the hexagons without an index (0.4 s -> 7 s per tile since v2.5.0, 504s once the
"Not viewed" filter no longer shrank the set).
**Rejected:** An EXISTS semi-join on the parts (25 s per tile: nothing selective
to drive it), and an observation envelope in parts mode (flips the plan to
hexagons-first, 3.4 s versus 19 ms).

## 2026-09-02 - Custom CSS follows PrimeVue semantic tokens instead of fixed colors

**What:** `body` and the map/dialog panels now take their colors from
`--p-text-color` / `--p-content-*` / `--p-highlight-*` rather than hardcoded
values, so the app is readable under `prefers-color-scheme: dark`; sidebar muted
text moved slate-500 -> slate-400 and the green/amber toggle states one shade
darker to clear WCAG AA.
**Why:** PrimeVue's preset emits `color-scheme: dark` on `:root`, which makes the
browser paint the canvas black, while our CSS still declared light-mode colors -
page-fragment text, D3 axis labels and the white map panels became unreadable.
**Rejected:** Setting `darkModeSelector: false` to force the app light - one
line and it fixes the same symptom, but it throws away a dark theme PrimeVue
already renders correctly. Also rejected: a parallel
`@media (prefers-color-scheme: dark)` block of our own, which would duplicate
PrimeVue's switch and drift from it.

## 2026-09-03 - Bulk-delete unseen rows in "mark all as viewed"
**What:** The job selects the ids of the matching observations that are unseen
by the user (one query through the unseen join), then deletes those rows in one
DELETE, instead of calling `mark_as_seen_by` per observation.
**Why:** One DELETE per observation ran for minutes on a 150k-observation alert,
right when the user went back to browsing it (0.16 s now for 2.6k rows).
**Rejected:** `observation__in=<queryset>` in one DELETE - invalid, the area
filter's `.extra()` names the observation table, which Django aliases in a
subquery; chunked id lists (1.5 s) and an unseen-first intersect (0.27 s), both
slower than the join.

## 2026-09-11 - Migrate comments only for replaced observations that have some
**What:** `_batch_insert_observations` asks the comment table which replaced
observations have comments (one query) and re-points only those, and resolves
the replaced rows with `values_list` instead of hydrating full models twice.
**Why:** One UPDATE per replaced observation plus 20k model instantiations per
10k-row chunk, on the full re-import path, for a handful of comments.
**Rejected:** One CASE-WHEN UPDATE mapping every old pk to its new pk - a
10k-branch statement for no gain since comments are rare.
## 2026-09-10 - Evaluate unseen rows per alert, not per user
**What:** `create_unseen_observations` runs `Alert.observations()` per alert on
the import's new observations and unions the ids per user, instead of pooling
every alert's species/datasets/basis-of-record/verified/area filters into one
query per user.
**Why:** The pooled query was a cross product (alert A's species with alert B's
dataset or area) and flagged observations matching no alert as "not viewed".
**Rejected:** A corrected OR-of-alerts pooled query - a second copy of the alert
predicate to keep in sync with the readers, for a per-import saving only.
## 2026-09-04 - Add Norwegian Bokmal (nb) as a UI language
**What:** Fourth locale wired through `LANGUAGES`, both gettext catalogs, the
Vue `translations.ts` block and the alert email; `ENABLED_LANGUAGES` default
left at `en,fr,nl` so instances opt in.
**Why:** A Norwegian team needed the tool demonstrated in their own language,
and the per-instance language machinery already made this a data-only change.
**Rejected:** the generic `no` code - Django ships no catalog for it, so the
admin and form errors would have stayed English; and scaffolding empty
catalogs, which would have shown a half-English UI during the demo.

## 2026-09-09 - Map base layers are admin-editable rows, not settings
**What:** A `MapBaseLayer` model (XYZ or WMS) editable in the Django admin,
seeded by migration with OSM HOT, ESRI Light Gray Canvas and ESRI World Imagery, and
exposed to the SPA through the existing nav-config `map` block.
**Why:** Base layers were hardcoded in the frontend, so an instance could not
offer a national WMS or drop a layer it has no rights to; the seed keeps the
upgrade free for operators who are happy with our choices.
**Rejected:** Env vars / settings (a list of records does not fit an env var,
and it would need a redeploy per change); a separate API endpoint (the nav
config already carries the map setup, and a fetch would delay the first paint);
an `is_default` flag - the first enabled layer by display order is the default,
which is one invariant less to enforce. Stamen Toner was dropped from the
defaults: Stadia Maps returns 401 for any domain not registered with them, so
it only ever loaded on localhost and alert.riparias.be; CartoDB Positron, its
first replacement, is watermarked "API KEY REQUIRED" without an account.

## 2026-09-11 - Page fragments stay unsanitized HTML
**What:** The Markdown page fragments (welcome text, news, about) keep going
through markdownify with raw HTML passthrough and into v-html on the frontend.
**Why:** Only staff write them, in the admin, and they use inline HTML on
purpose; sanitizing would strip that and add a dependency for a threat that
is already "a staff account is compromised".
**Rejected:** nh3/bleach on the API output - flagged as a defense-in-depth
option, not worth its cost today.

## 2026-09-11 - Frontend type check in CI via vue-tsc
**What:** `npm run typecheck` runs `vue-tsc --noEmit -p tsconfig.app.json` with
`skipLibCheck`, and CI runs it before the Vite build.
**Why:** Vite strips types without checking them, so 15k lines of TS/Vue had no
static check at all; the first run found two real (if harmless) errors.
**Rejected:** `tsc -b` over the project references - needs `composite` and
declaration emit for nothing, since no build consumes them; fixing the
third-party .d.ts errors instead of `skipLibCheck` - they live in node_modules
and would return with every upgrade.

## 2026-09-11 - Latest-request-wins fetching for filter-driven views
**What:** A `useLatestRequest` composable (abort previous, ignore superseded,
own loading/error) used by the observations table, histogram and species
breakdown, with an inline "could not be loaded" message and retry.
**Why:** Filter changes fired unguarded fetches; a slow earlier response (area
filters take seconds) painted over the newer one, and non-2xx responses were
silently ignored - the histogram even assigned the error body as its data.
**Rejected:** A fetch library - thirty lines cover the need and there is no
data layer to plug into; toasts for load failures - they vanish while the stale
or empty view stays. The ~25 per-action fetch sites without error feedback are
a separate follow-up (toast per action).

## 2026-09-11 - No forced vendor chunk for PrimeVue
**What:** Removed the `vendor-primevue` manualChunks rule; PrimeVue is split by
route like application code. OpenLayers, d3 and Vue keep their groupings.
**Why:** The shell imports PrimeVue's config/theme, so one forced chunk was a
static dependency of the entry and shipped every widget on every page: eager
JS 299 kB -> 191 kB gzipped, index page unchanged (it uses nearly all of it).
**Rejected:** Tuning the grouping - any single chunk the shell touches is eager
by construction; lazy-loading the map/table on the index page - a separate,
user-visible change.

## 2026-09-14 - Mark-as-viewed job takes the filter payload, not a queryset
**What:** `mark_many_observations_as_seen(filters_json, user_id)` rebuilds its
queryset through the shared `observations_for_filters` at execution time; the
endpoint enqueues `FiltersQuery.model_dump(mode="json")` and the user's pk.
**Why:** A pickled QuerySet is only valid for the Django version that produced
it (a job queued just before a deploy could fail after it), and the pickled
User carried the password hash into Redis.
**Rejected:** Keeping the queryset and accepting the rare failure - the
credential material in the queue alone justified the thirty lines.
## 2026-09-14 - Token last_used_at refreshed at most every five minutes
**What:** ApiTokenAuth only writes last_used_at when the stored value is null
or older than five minutes.
**Why:** It was a write on every authenticated request; the field is a coarse
"is this token still in use" signal on the tokens page, so minute precision
buys nothing.
**Rejected:** Dropping the field - it is the one hint that a leaked token is
being used.

## 2026-09-14 - Context-dependent empty label on the species selector
**What:** `SpeciesFilterModal` takes an `emptyLabel` prop; the alert form shows "No species selected" instead of "All species".
**Why:** an empty species selection means "all" in the explorer but is invalid for an alert, so the shared label misled users (#440).
**Rejected:** a combined "None - select at least one species" label, redundant with the hint already shown above the button.

## 2026-09-18 - No HTML report in admin error emails
**What:** `include_html` is now `False` on the `mail_admins` handler; a regression test asserts a 500 in signin emails no password.
**Why:** the HTML report renders frame locals, so any 500 in an auth request emailed the cleartext password to ADMINS.
**Rejected:** `@sensitive_variables()` on the auth endpoints (reviewer's suggestion) and pydantic `SecretStr` - tested: django-ninja's `Operation.run` and Django's own auth backend frames still leak.

## 2026-09-15 - Backend dependencies updated within existing caps
**What:** `uv lock --upgrade` without touching constraints: Django 5.2.17, sqlparse 0.6.0, django-ninja 1.7, django-rq 4.2, django-vite 3.2 and patch/minor updates.
**Why:** Django 5.2.16/5.2.17 and sqlparse 0.6.0 fix security issues, including a high-severity spatial lookup flaw reachable from the admin.
**Rejected:** raising the django-maintenance-mode cap to 0.23 - it changes the state value format the import relies on, for features we do not use.

## 2026-09-15 - import_observations takes a plain path for --source-dwca
**What:** dropped `argparse.FileType` for `--source-dwca`; `handle()` checks the path exists and raises `CommandError`.
**Why:** `FileType` is deprecated, left the zip open in text mode, and never ran for `call_command` callers.
**Rejected:** a custom argparse `type=` validator - `call_command` kwargs bypass `type=`, so it would not cover programmatic callers.

## 2026-09-17 - Continuous gradient legend for the hexagon map
**What:** `ObservationsMap` shows a min/max-labelled gradient legend (hidden from zoom 13) and an OL `ScaleLine`.
**Why:** the hexagon colors are a continuous log ramp over the fixed-zoom min/max, so a gradient matches them exactly.
**Rejected:** stepped color classes, which would suggest breaks the style does not have.

## 2026-09-17 - Per-dataset verified overrides, iNaturalist verified by default
**What:** `ALWAYS_VERIFIED_DATASET_KEYS` / `NEVER_VERIFIED_DATASET_KEYS` env vars force `verified` at import, bypassing the identificationVerificationStatus classification; iNaturalist research-grade is the ALWAYS default, and the detail panel says when the flag comes from an override.
**Why:** iNaturalist records reach GBIF research-grade only but without a verification status, so they were all shown as unverified (#430).
**Rejected:** writing a synthetic "research grade" status on the observation (invents source data); a hardcoded iNaturalist `if` (other instances have other such datasets).

## 2026-09-17 - Throttle on the real client IP, tight sign-in limit
**What:** `NINJA_NUM_PROXIES` (env, default 1) and a dedicated 5/min per-IP throttle on sign-in/sign-up.
**Why:** unset, ninja keyed throttles on the client-supplied X-Forwarded-For, so rotating it gave unlimited password guesses.
**Rejected:** hard-coding 1 (breaks CDN + proxy setups); reusing `AnonRateThrottle` (shares the "anon" cache bucket).

## 2026-09-22 - Datasets breakdown results tab

**What:** A "Datasets" results tab mirroring the Species one, backed by
`/observations/dataset-breakdown/`; the shared load/stale/debounce logic moved
into a `useFilteredBreakdown` composable.
**Why:** The sidebar counted datasets but never named them; the GROUP BY costs
the same as the species one (about half a second on 720k rows, FK index
already present).
**Rejected:** A second table inside the Species tab - the 2026-07-28 entry
already rejected bundling views behind one tab.

## 2026-09-25 - A user's private areas are deleted with their account

**What:** `Area.owner` is now `on_delete=CASCADE` (was `PROTECT`, migration 0045).
**Why:** `PROTECT` was the 2021 default, never a decision, and made every account
deletion by a user owning an area fail with a 500 (API and admin alike).
**Rejected:** Deleting the areas in the `pre_delete` receiver - `Area.delete()`
raises `HasAlerts` for areas used by the user's own alerts, and the FK already
expresses the ownership.

## 2026-09-25 - User documentation site
**What:** MkDocs site in `documentation/`, published to docs.gbif-alert.org, with screenshots generated from the demo by `documentation/screenshots.py`.
**Why:** Users had no documentation; keeping it in this repo lets a feature PR carry its doc change, and scripted screenshots can be refreshed when the UI changes.
**Rejected:** A section of the Hugo www.gbif-alert.org site (docs would drift from the code), and hand-taken screenshots (they go stale unnoticed).

## 2026-09-25 - Observation drawer shows an error state on failed loads
**What:** Non-OK and network failures set a generic error message; only 404 keeps "not found".
**Why:** A 429 body was rendered as an observation and crashed the drawer.
**Rejected:** A retry button or 429-specific text - closing and reopening the drawer is enough.

## 2026-09-25 - prepare-release.sh bumps CITATION.cff on stable releases
**What:** The release helper sets `version` and `date-released` (from the CHANGELOG heading) in `CITATION.cff`, stable releases only.
**Why:** The citation had already drifted (still 2.7.0 after 2.7.1 shipped); pre-releases get no DOI, so they must not become the cited version.
**Rejected:** A CI check in `release.yml` - it would fail only after the tag is pushed, and the helper covers the normal flow.

## 2026-09-28 - Import error email sent from handle(), download wait configurable
**What:** `import_observations` emails the admins from `handle()` for a failure at any step, naming it; the GBIF download gives up after `GBIF_DOWNLOAD_MAX_WAIT_HOURS` (default 10).
**Why:** Download/preflight/metadata failures sent no email, and the library's 12h wait expired at the 14:00 notification run.
**Rejected:** A shorter default wait (downloads are routinely long), and detecting a killed import at the next run (deferred; the web-start self-heal already clears maintenance).

## 2026-09-29 - Legacy endpoints answer malformed input with 400
**What:** The request-parsing helpers, tile views and legacy `/api/` views raise `BadRequest` on bad input; the data page's `order` is allow-listed and `limit` capped at 1000 (#474).
**Why:** Each malformed request was a 500 that emailed ADMINS, burying the import-failure emails.
**Rejected:** A decorator turning every ValueError/KeyError into 400 - it would also silence real bugs in the views.

## 2026-09-29 - GBIF download can be scoped to a continent via env
**What:** `GBIF_DOWNLOAD_CONTINENT` adds a `CONTINENT` equals clause to the default predicate, validated against GBIF's vocabulary at startup and ANDed with the other filters.
**Why:** Continent-wide instances needed a custom `PREDICATE_BUILDER` in `local_settings.py`, which the env-only Docker deploy avoids.
**Rejected:** `GBIF_REGION` (country-based, puts overseas territories on the wrong continent) and a multi-continent list (no instance needs it yet).

## 2026-09-30 - Import matches taxa monitored above species level
**What:** `species_for_raw` now walks the row's keys from `taxonKey` up to `kingdomKey` and returns the first monitored taxon; the most specific match wins.
**Why:** An instance monitoring a genus had its whole import aborted by the first occurrence identified to a species of that genus.
**Rejected:** Skipping unmatched rows (hides a predicate/species-table mismatch) and attaching an occurrence to every containing taxon (an observation has one species FK).

## 2026-09-30 - --source-dwca accepts a URL; GBIF download URLs are logged
**What:** `--source-dwca` takes an `http(s)://` URL, streamed to a temp file that is deleted like a GBIF download; the log line carrying the download id now gives its page and archive URLs.
**Why:** Re-importing a known GBIF download on another instance meant fetching the archive by hand first, and the log only gave a bare id.
**Rejected:** Logging the URL at trigger time (the download library does not return the id, so it would mean parsing its log messages).

## 2026-09-30 - Scope the GBIF download to a polygon via GBIF_DOWNLOAD_GEOMETRY
**What:** `GBIF_DOWNLOAD_GEOMETRY` (WKT) adds a `within` clause to the default predicate; a system check rejects malformed, invalid or clockwise polygons.
**Why:** An instance scoped to an arbitrary area (land plus EEZ) needed a custom `PREDICATE_BUILDER`, which on Dokploy means a per-instance mount in the shared compose file.
**Rejected:** A file path or URL variable (same mount, or a network dependency) and validating in `settings.py` (would load GEOS before `local_settings.py` can set its library path).

## 2026-10-01 - Show observation photos from the download's Multimedia extension
**What:** The import stores each observation's StillImage rows from `multimedia.txt` in `ObservationImage` (FK, rebuilt every import); the UI shows them via GBIF's image cache (200px thumbnails keyed on md5 of the identifier).
**Why:** Users took the generic species image in the tooltip for a photo of the observation (#430); the photos were already in every download.
**Rejected:** Fetching media from the GBIF occurrence API at view time (one call per row for the list indicator) and a JSONField on Observation (multimedia.txt is not row-aligned with the core, so it would need the whole file in memory).

## 2026-10-09 - Record why each import skipped rows
**What:** `DataImport.skipped_observations` stores `{reason: [gbifID, ...]}` (JSON); About the data lists it on demand via `/api/v2/data-imports/{id}/skipped-observations/`.
**Why:** Only a skipped count was kept, so nobody could tell which GBIF records the site left out, or why.
**Rejected:** A TextField log (untranslatable, no per-reason counts or links) and a SkippedObservation table (about 1.7M rows a year for rarely read data).

## 2026-10-09 - Results gallery on a has_images flag and its own endpoint
**What:** A Gallery tab pages through `/api/v2/observations/gallery/` (each observation's first photo, newest first), filtered on a stored `Observation.has_images` with a partial `(date, id)` index.
**Why:** With photos on about 2% of observations, EXISTS on the images table took up to 3.8 s on 1M rows when a filter matched few of them; the flag keeps every page under 11 ms.
**Rejected:** A `withImages` parameter on the list endpoint (a filter only one endpoint would honour) and one tile per photo (camera traps hold 77% of the images).

## 2026-10-14 - Log each notification email sent, for the D4.3 indicators
**What:** `send_notification_email()` appends a `SentNotification` (alert, user, sent_at, observations_count), read-only in the admin; `notification_stats` prints totals per month and per user.
**Why:** D4.3 must report the alerts distributed and the user base, but `Alert.last_email_sent_on` kept only the latest send.
**Rejected:** A counter on Alert (no per-month or per-user breakdown) and an alert-only FK (deleting an alert would drop its sends from the per-user totals).

## 2026-10-23 - Unseen count off the admin alerts list
**What:** `AlertAdmin` shows `unseen_observations_count` on the alert's change page only, no longer as a list column.
**Why:** The count is a full spatial query per alert (up to seconds each), so a 100-row list page timed out in production.
**Rejected:** Storing the count on Alert (every seen/unseen path would have to keep it in sync).

## 2026-10-23 - Unseen check: EXISTS for inside-mode alerts only
**What:** `Alert.has_unseen_observations` (navbar dot, email check) runs EXISTS without DISTINCT for inside-mode alerts and keeps COUNT for approaching/both.
**Why:** On a 720k-observation copy the navbar check fell from 8.6 s to 0.4 s summed over 69 users; in approaching mode LIMIT 1 lost COUNT's parallel plan (up to 2x slower when nothing matched).
**Rejected:** EXISTS for every mode (+340 ms worst on approaching alerts with nothing unseen) and EXISTS keeping Django's DISTINCT (one alert 9 -> 92 ms).

## 2026-10-26 - Histogram brush: full width, round-date ticks
**What:** The homepage brush spans the main column, and the histogram x axis ticks on round dates (every 1-6 months or 1-50 years) sized to the chart width.
**Why:** #366 - at 45% width, 12 "YYYY-M" ticks overlapped; the row left of the brush was empty anyway, so widening costs no height.
**Rejected:** Moving the brush into the Timeline tab as drag-to-zoom (also fixes month precision and the date filter living in two places); deferred, may revisit.

## 2026-10-27 - Translated data stays on modeltranslation, made language-generic
**What:** Page fragments move to modeltranslation, API v2 adds per-language dicts (flat En/Fr/Nl fields deprecated), the email is one gettext template, WFS columns follow `LANGUAGES`.
**Why:** A language already needs a release (catalogs, Vue strings), so a column per language costs one generated migration; the rigidity was our hand-written en/fr/nl code, which left nb half-wired.
**Rejected:** django-modeltrans (jsonb; skipping migrations gains nothing while a language needs a release), django-parler (joins in tile SQL and sorting), a homegrown JSONField, and dropping the flat API fields (API v2 is public).

## 2026-10-30 - One import at a time, through a Postgres advisory lock
**What:** `import_observations` holds a session advisory lock for its whole run; a run that finds it taken stops with an error and emails the admins.
**Why:** ofelia's `no-overlap` misses manual runs and forgets a running import when it restarts, and Postgres frees this lock when the connection closes, so a killed import leaves nothing stale.
**Rejected:** a Redis key, a file or a `DataImport` row (stale after a SIGKILL, and the row is invisible until commit), and a transaction-level lock (works behind any PgBouncer mode, but a second run only fails after its GBIF download).

## 2026-10-30 - Site icon: admin upload stored in Postgres
**What:** The engine ships a neutral icon; operators upload their own in the admin, re-encoded to one PNG (max 512x512) in `SiteIcon` and served from `/site-icon.png`.
**Why:** #248 - every instance showed the LIFE RIPARIAS logo; deployments have no persistent media storage, and a fixed URL cached for a day keeps the image out of page rendering.
**Rejected:** a `SITE_ICON_URL` env var (someone must host the file, and every visitor's browser contacts that host), a bind-mounted file (needs host access) and a generated icon (cannot carry a real logo).

## 2026-11-03 - Add European Portuguese (pt) as a UI language
**What:** `pt` added to `LANGUAGES` with generated migrations, both catalogs, the Vue block and the official EC emblem; instances opt in via `ENABLED_LANGUAGES`.
**Why:** First language added after the 2026-10-27 generic-translations work; the recipe needed no code change, and an unreviewed first pass beats an English-only UI.
**Rejected:** `pt-br` (Brazilian wording; Django's `pt` catalog, used for the admin and password-reset email, is European) and `pt-pt` (no Django catalog under that code).

## 2026-11-05 - populate_vernacular_names fills blanks from COL XR
**What:** New command fills each enabled language's blank `vernacular_name_<lang>` from ChecklistBank COL XR by COL key (preferred name, else the first); `--overwrite` replaces existing names but never blanks one.
**Why:** Enabling a language (e.g. `pt`) left every species name blank; COL keys are mandatory for the import, so every monitored species can be looked up.
**Rejected:** GBIF backbone `vernacularNames` (better "preferred" flags, but keyed on the frozen legacy key) and a provenance field like `image_source_type` (more schema for an opt-in flag).

## 2026-11-05 - Serve only ENABLED_LANGUAGES
**What:** A `LocaleMiddleware` subclass tries the cookie, Accept-Language, then `LANGUAGE_CODE`, skipping languages the site has not enabled (else the first enabled one); `User.get_language()` applies the same rule to emails.
**Why:** #513 - Django negotiates against `settings.LANGUAGES`, so a French browser got onestop-pt (en, pt) in French.
**Rejected:** shrinking `LANGUAGES` to the enabled set (it drives modeltranslation columns, `User.language` choices and the API's per-language dicts) and a data migration of stored profile languages (`ENABLED_LANGUAGES` changes at any deploy).

## 2026-11-12 - Accept DETECTED occurrenceStatus; refuse imports that would empty the instance
**What:** Rows with interpreted occurrenceStatus `DETECTED` or `PRESENT` are imported; an import producing no observation while some exist raises and rolls back.
**Why:** GBIF renamed PRESENT to DETECTED, every row was skipped, and the commit deleted all observations along with comments, unseen status and alert dataset filters. Reverses the earlier "zero-row import commits and wipes" behaviour asserted by `test_zero_rows_import`.
**Rejected:** a percentage threshold vs the previous import (legitimate predicate changes shrink imports; zero is the unambiguous case) and switching the default predicate to `DETECTED` (`present` still matches the same records).

## 2026-11-12 - Default predicate excludes rows the import would skip
**What:** The default predicate adds `HAS_COORDINATE=true`, `isNotNull YEAR` and `isNotNull OCCURRENCE_ID`; the local skip checks stay as a safety net.
**Why:** Filtering at GBIF records it in the citable download metadata instead of an opaque local skip (#488); on devel it matched all 309 skipped rows exactly.
**Rejected:** `isNotNull BASIS_OF_RECORD` (GBIF always sets it, zero rows) and dropping the local skip checks (they catch whatever GBIF lets through).

## 2026-11-12 - Instance area data and Belgian loaders leave the engine repo
**What:** `source_data/` and the 5 `load_*_areas` commands move to riparias/early-alert-webapp (gpkg as a zipped release asset); `load_area` takes a path and `--name-field`.
**Why:** They are RIPARIAS instance data, the 209 MB LFS file burned quota (#364), and the area API now covers shared-area creation, so the loaders are archived as deprecated.
**Rejected:** keeping the loaders with a path argument, Git LFS in the instance repo, and rewriting history now (scheduled separately in #364).

## 2026-11-20 - Compact navbar: icon-only user menu, no Sign up button
**What:** Dropped the navbar Sign up button, renamed Sign in to Log in, single-label "Use scientific names" switch, user menu behind a `pi-user` icon (#367).
**Why:** The navbar wrapped to two lines on a laptop; the species-name switch stays visible because it changes every page.
**Rejected:** Hiding the name switch behind a settings cogwheel; a cogwheel for the account menu (a cog reads as settings).

## 2026-11-20 - Observation drawer: key facts first, GBIF ID as a header button
**What:** Drawer header is the species name plus a GBIF-logo button with the occurrence ID; date/count as tiles, verification and basis of record as tags, provenance in a muted "Source" list (#519).
**Why:** The flat Details list gave every field the same weight, so date, count and verification did not stand out (tutorial-video feedback).
**Rejected:** Reorder-only; GBIF ID as a third key-fact tile (too cramped in the drawer, longer FR/NL labels); a collapsible "More details" fold.

## 2026-11-25 - Import refuses to run on a retired COL XR key
**What:** Before requesting a GBIF download, `import_observations` looks up every species' COL XR key and aborts if one no longer exists; `convert_taxon_keys_to_col --recheck` replaces retired keys from the legacy key (#523).
**Why:** COL XR keys are retired when a name changes and GBIF then returns nothing for them without error, so the import would silently delete that species' observations and comments.
**Rejected:** Warn and continue (still loses the data), self-repair inside the import (a changed key changes what is monitored, a human should see it), and going back to legacy keys against the frozen backbone (loses post-freeze taxa, no end-of-life date).

## 2026-11-25 - convert_taxon_keys_to_col renamed update_col_taxon_keys, always rechecks
**What:** The command is now `update_col_taxon_keys`; it fills blank COL XR keys and repairs retired ones in every run, the `--recheck` flag is gone, and the old name is not kept as an alias.
**Why:** With retired-key repair it is routine maintenance, also for instances that never had legacy keys, so a name describing a one-off migration misled.
**Rejected:** `update_gbif_taxon_keys` (reads as the legacy `gbif_taxon_key` field, which is never written), and an alias for the old name (a second command file for a one-off few scripts call).

## 2026-11-26 - Typo-tolerant search in the filter modals
**What:** Species, dataset and area search boxes share one helper: accent-insensitive substring match, with an edit-distance fallback only when nothing matches exactly (#433).
**Why:** A misspelled name returned an empty list; always-on fuzzy matching would flood the list while typing.
**Rejected:** Fuse.js (a dependency and score tuning for short client-side lists); always-on fuzzy matching.

## 2026-11-26 - Non-accepted COL XR keys are listed in the import's success email
**What:** A species key that still exists but is no longer accepted is named in the success email (subject flagged, accepted key suggested) and in the `update_col_taxon_keys` report; the import still runs (#523).
**Why:** GBIF does not resolve a synonym key in a download, it only returns the records filed under that exact name (tested: 22,474 of 22,476 for one synonym, 0 for another), and the log-only warning was never read.
**Rejected:** Aborting the import (a synonym key can be deliberate), a separate email or one sent only when the list changes (more mail, or stored state), and switching to the accepted key automatically (the operator's call).

## 2026-11-27 - "Unverified" relabelled "Not marked as verified", with a field help tooltip
**What:** UI and alert choice labels say "Not marked as verified"; a reusable `FieldHelp` question-mark tooltip next to the verification filter names `identificationVerificationStatus` (#469, #472).
**Why:** Most records are only "unverified" because the publisher left the field empty, which readers took as a data quality problem.
**Rejected:** A third `unknown` class (data model and filter value change), help text on every field (#472: only where needed).

## 2026-12-01 - Per-alert WFS feed behind a secret URL (#271)
**What:** each alert can get an opt-in, rotatable capability URL serving its observations over WFS/CSV/GeoJSON with a `viewed` column; gunicorn moves to gthread workers so long streamed exports are not killed mid-file.
**Why:** GIS tools cannot log in, and a sync worker past its timeout truncated large exports while still answering HTTP 200.
**Rejected:** API-token auth on the WFS (QGIS cannot send it easily); a raised gunicorn timeout (only moves the limit).

## 2026-12-03 - Readable import-refusal email, hint shared with update_col_taxon_keys
**What:** preflight refusals raise `ImportRefused`, emailed as a bulleted species list without traceback; the retired-key hint calls the command's own `replacement_for_retired_key`.
**Why:** the operator has keys to fix, not a bug to chase, and the old hint said "no replacement found" for keys the command could repair (ChecklistBank fallback, GBIF errors).
**Rejected:** moving the resolver to `gbif_taxonomy` (breaks the command tests' patch targets); dropping the traceback for every `CommandError` (some wrap real failures).
## 2026-12-03 - Run a few management commands from the admin via RQ
**What:** superusers can start update_col_taxon_keys, populate_vernacular_names and populate_species_images from admin/commands/; they run on a new "admin" RQ queue (own rqworker-admin service) and their output is kept in job meta for 30 days.
**Why:** operators without SSH access to production need to repair COL keys and fill species metadata themselves.
**Rejected:** reusing the "default" queue (a long command would block "mark all as seen"); a CommandRun model (RQ registries suffice); exposing import_observations or --overwrite (site downtime / destroys curated names).
## 2026-12-11 - Map click opens the details drawer directly
**What:** the map popup is gone; a click opens the newest observation under it in a non-modal drawer that lists the others at that location (dates come from the point tiles); the map pans the point clear of the drawer and highlights it.
**Why:** the popup was a two-click detour to the drawer and could not show the date (#429).
**Rejected:** a sibling list in the URL (a shared link opens one observation); fetching sibling dates from the API (the tile already has them).

## 2026-12-13 - Add German (de) as a UI language
**What:** `de` added to `LANGUAGES` with generated migrations, both catalogs (formal "Sie"), the Vue block and the `deu`/`ger` mapping in `populate_vernacular_names`; instances opt in via `ENABLED_LANGUAGES`. The email fallback test now uses Japanese as its untranslated language (a language this project will not add, unlike the other EU languages).
**Why:** requested for a German instance used by state authorities; the add-a-language recipe needed no code change.
**Rejected:** informal "du" (the audience is public administration); shipping the German EU emblem now (instance not EU-funded; the recipe's English fallback applies until one needs it).
