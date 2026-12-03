import datetime
import itertools
import json
import logging
import os
import resource
import sys
import tempfile
import time
import traceback
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum

import requests
from django.conf import settings
from django.contrib.gis.geos import Point
from django.core.mail import mail_admins
from django.core.management.base import BaseCommand, CommandParser, CommandError
from django.db import Error as DatabaseLayerError, connection, transaction
from django.db.models import Count, Q
from django.utils import timezone
from dwca.darwincore.utils import qualname as qn  # type: ignore
from dwca.read import DwCAReader  # type: ignore
from gbif_blocking_occurrences_download import download_occurrences as download_gbif_occurrences  # type: ignore
from dashboard.gbif_taxonomy import accepted_col_key, col_key_status
from dashboard.maintenance import (
    disable_maintenance_for_import,
    enable_maintenance_for_import,
)
from dashboard.management.commands.helpers import fill_missing_dataset_names
from dashboard.management.commands.update_col_taxon_keys import (
    replacement_for_retired_key,
)

from dashboard.models import (
    BasisOfRecord,
    DataImport,
    Dataset,
    Observation,
    ObservationComment,
    ObservationImage,
    Species,
    create_unseen_observations,
    dataset_verification_overrides,
    migrate_unseen_observations,
)
from dashboard.views.helpers import (
    create_or_refresh_materialized_views,
)

BULK_CREATE_CHUNK_SIZE = 10000

_GBIF = "http://rs.gbif.org/terms/1.0/"

# Terms requested from the DwCA core file, in RawObservationRow field order.
# iter_terms() yields a tuple whose positions match this list exactly, so the
# order here and the unpacking in _raw_from_values must stay in step.
_IMPORT_TERMS = [
    _GBIF + "gbifID",
    qn("occurrenceID"),
    qn("occurrenceStatus"),
    qn("year"),
    qn("month"),
    qn("day"),
    qn("decimalLongitude"),
    qn("decimalLatitude"),
    _GBIF + "datasetKey",
    qn("datasetName"),
    _GBIF + "taxonKey",
    _GBIF + "acceptedTaxonKey",
    _GBIF + "speciesKey",
    _GBIF + "genusKey",
    _GBIF + "familyKey",
    _GBIF + "orderKey",
    _GBIF + "classKey",
    _GBIF + "phylumKey",
    _GBIF + "kingdomKey",
    qn("basisOfRecord"),
    qn("individualCount"),
    qn("coordinateUncertaintyInMeters"),
    qn("identificationVerificationStatus"),
    qn("locality"),
    qn("municipality"),
    qn("recordedBy"),
    qn("references"),
]

# The discovery pass only ever needed these three. Requesting three terms
# instead of twenty-seven, and skipping the RawObservationRow construction
# entirely, makes pass 1 substantially cheaper on a multi-million-row archive.
_DISCOVERY_TERMS = [
    _GBIF + "datasetKey",
    qn("datasetName"),
    qn("basisOfRecord"),
]

_DC = "http://purl.org/dc/terms/"
_MULTIMEDIA_ROW_TYPE = _GBIF + "Multimedia"

# Terms requested from the Multimedia extension, in RawImageRow field order.
_IMAGE_TERMS = [
    _GBIF + "gbifID",
    _DC + "type",
    _DC + "identifier",
    _DC + "references",
    _DC + "license",
    _DC + "rightsHolder",
    _DC + "creator",
]

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_VERIFICATION_STATUS_JSON = os.path.join(
    _THIS_DIR, "..", "..", "verification_status_classification.json"
)


def load_verification_status_hash() -> dict[str, bool]:
    """Load verification_status_classification.json into a dict mapping status string -> verified bool."""
    with open(_VERIFICATION_STATUS_JSON, encoding="utf-8") as f:
        entries = json.load(f)
    return {entry["key"]: entry["verified"] for entry in entries}


@dataclass(frozen=True)
class RawObservationRow:
    """Format-agnostic representation of a single observation row.

    Produced by adapters (e.g. ``_raw_from_values``) and consumed by the
    import pipeline. Unparseable numeric fields are represented as ``None``
    so the business logic (not the adapter) owns the skip-vs-default
    decision.
    """

    gbif_id: int
    occurrence_id: str
    occurrence_status: str
    year: int | None
    month: int | None
    day: int | None
    decimal_longitude: float | None
    decimal_latitude: float | None
    dataset_key: str
    dataset_name: str
    taxon_key: str
    accepted_taxon_key: str
    species_key: str
    genus_key: str
    family_key: str
    order_key: str
    class_key: str
    phylum_key: str
    kingdom_key: str
    basis_of_record: str
    individual_count: int | None
    coordinate_uncertainty_in_meters: float | None
    identification_verification_status: str
    locality: str
    municipality: str
    recorded_by: str
    references: str


def _int_or_none(value: str) -> int | None:
    try:
        return int(value)
    except ValueError:
        return None


def _float_or_none(value: str) -> float | None:
    try:
        return float(value)
    except ValueError:
        return None


def _raw_from_values(values: tuple[str, ...]) -> RawObservationRow:
    """Build a RawObservationRow from one iter_terms() tuple.

    ``values`` holds the terms listed in _IMPORT_TERMS, in that order.
    iter_terms() yields raw field values, so the strip() that the previous
    row-based adapter applied via get_string_data is applied here instead.
    """
    (
        gbif_id,
        occurrence_id,
        occurrence_status,
        year,
        month,
        day,
        decimal_longitude,
        decimal_latitude,
        dataset_key,
        dataset_name,
        taxon_key,
        accepted_taxon_key,
        species_key,
        genus_key,
        family_key,
        order_key,
        class_key,
        phylum_key,
        kingdom_key,
        basis_of_record,
        individual_count,
        coordinate_uncertainty_in_meters,
        identification_verification_status,
        locality,
        municipality,
        recorded_by,
        references,
    ) = map(str.strip, values)

    return RawObservationRow(
        gbif_id=int(gbif_id),
        occurrence_id=occurrence_id,
        occurrence_status=occurrence_status,
        year=_int_or_none(year),
        month=_int_or_none(month),
        day=_int_or_none(day),
        decimal_longitude=_float_or_none(decimal_longitude),
        decimal_latitude=_float_or_none(decimal_latitude),
        dataset_key=dataset_key,
        dataset_name=dataset_name,
        taxon_key=taxon_key,
        accepted_taxon_key=accepted_taxon_key,
        species_key=species_key,
        genus_key=genus_key,
        family_key=family_key,
        order_key=order_key,
        class_key=class_key,
        phylum_key=phylum_key,
        kingdom_key=kingdom_key,
        basis_of_record=basis_of_record,
        individual_count=_int_or_none(individual_count),
        coordinate_uncertainty_in_meters=_float_or_none(
            coordinate_uncertainty_in_meters
        ),
        identification_verification_status=identification_verification_status,
        locality=locality,
        municipality=municipality,
        recorded_by=recorded_by,
        references=references,
    )


@dataclass(frozen=True)
class RawImageRow:
    """One row of the DwC-A Multimedia extension, as the image pass needs it."""

    gbif_id: int
    type: str
    identifier: str
    references: str
    license: str
    rights_holder: str
    creator: str


def _raw_image_from_values(values: tuple[str, ...]) -> RawImageRow:
    """Build a RawImageRow from one iter_terms(_IMAGE_TERMS) tuple."""
    gbif_id, *rest = (value.strip() for value in values)
    return RawImageRow(int(gbif_id), *rest)


@dataclass(frozen=True)
class ExistingObservation:
    """The two fields the import needs from an already-stored observation."""

    data_import_id: int
    # Not nullable on the model, so a stored observation always has one.
    initial_data_import_id: int


def fetch_existing_by_stable_id(
    stable_ids: list[str],
) -> dict[str, list[ExistingObservation]]:
    """Look up the already-stored observations for a whole chunk, in one query.

    This replaces a per-observation lookup that cost five queries a row, so on
    a million-row re-import it ran five million times.

    Returns a list per stable id rather than a single value because more than
    one match is possible - the unique constraint is on
    ``(stable_id, data_import_id)``, so an interrupted earlier import can leave
    two - and more than one is an abnormal condition the caller must reject.

    Deliberately ``values_list`` rather than model objects: this runs for every
    imported row, and instantiating an ``Observation`` plus its two
    ``DataImport`` relations per row was most of the cost being removed here.
    """
    existing: dict[str, list[ExistingObservation]] = {}
    for stable_id, data_import_id, initial_data_import_id in Observation.objects.filter(
        stable_id__in=stable_ids
    ).values_list("stable_id", "data_import_id", "initial_data_import_id"):
        existing.setdefault(stable_id, []).append(
            ExistingObservation(
                data_import_id=data_import_id,
                initial_data_import_id=initial_data_import_id,
            )
        )
    return existing


def _chunked[T](iterable: Iterable[T], size: int) -> Iterable[list[T]]:
    """Yield lists of up to ``size`` rows, pulling from ``iterable`` lazily.

    Only one chunk is held at a time, so this keeps the import's streaming
    behaviour: memory stays O(chunk), never O(rows).
    """
    iterator = iter(iterable)
    while True:
        chunk = list(itertools.islice(iterator, size))
        if not chunk:
            return
        yield chunk


# RawObservationRow fields holding a taxon key, from most to least specific.
# The order decides which monitored taxon an occurrence goes to when several
# contain it (a species and its genus, say): the most specific one wins.
# Ranks GBIF gives no key column for (tribe, subfamily...) cannot be matched.
_TAXON_KEY_FIELDS = (
    "taxon_key",
    "accepted_taxon_key",
    "species_key",
    "genus_key",
    "family_key",
    "order_key",
    "class_key",
    "phylum_key",
    "kingdom_key",
)


def species_for_raw(
    raw: RawObservationRow, hash_species: dict[str, Species]
) -> Species:
    """Look up a Species from a RawObservationRow.

    Tries the row's keys from most to least specific (see _TAXON_KEY_FIELDS) and
    returns the first monitored taxon found, so a taxon monitored at genus level
    or above also gets the occurrences of its descendants.
    Raises KeyError if none match.
    """
    for field in _TAXON_KEY_FIELDS:
        species = hash_species.get(getattr(raw, field))
        if species is not None:
            return species
    raise KeyError(raw.taxon_key)


def discover_datasets_and_basis_of_record(
    rows: Iterable[tuple[str, str, str]],
) -> tuple[dict[str, str], set[str]]:
    """Walk a row stream once, collecting distinct dataset keys (with their
    names) and distinct basis-of-record values.

    Each element is a (dataset_key, dataset_name, basis_of_record) triple -
    the only three fields this pass ever read. Taking a narrow triple rather
    than a full RawObservationRow lets the DwCA adapter request three terms
    instead of twenty-seven.

    Memory is O(distinct datasets + distinct BoR values), never O(rows),
    so this is safe for multi-million-row imports.
    """
    datasets: dict[str, str] = {}
    basis_of_record_values: set[str] = set()
    for dataset_key, dataset_name, basis_of_record in rows:
        datasets[dataset_key] = dataset_name
        if basis_of_record:
            basis_of_record_values.add(basis_of_record)
    return datasets, basis_of_record_values


def extract_gbif_download_id_from_dwca(dwca: DwCAReader) -> str:
    e = dwca.metadata.find("dataset").find("alternateIdentifier")
    # As of 2025-03-13, GBIF has changed the field name...
    # This new adjustment is untested
    if e is not None:
        return e.text
    else:
        return (
            dwca.metadata.find("additionalMetadata")
            .find("metadata")
            .find("gbif")
            .find("citation")
            .get("identifier")
        )


class SkipReason(StrEnum):
    """Why a row is unusable. The values are stored in
    DataImport.skipped_observations and translated by the frontend, so they
    must not be renamed."""

    MISSING_YEAR = "missing_year"
    MISSING_COORDINATES = "missing_coordinates"
    MISSING_OCCURRENCE_ID = "missing_occurrence_id"
    # The discovery pass never creates a BasisOfRecord for an empty value and
    # the model requires one, so the hash lookup would otherwise raise KeyError
    # and abort the whole import.
    MISSING_BASIS_OF_RECORD = "missing_basis_of_record"
    OCCURRENCE_STATUS_NOT_PRESENT = "occurrence_status_not_present"


# Interpreted occurrenceStatus values meaning "the organism was there". GBIF
# renamed PRESENT to DETECTED (and ABSENT to NOT_DETECTED) in November 2026;
# PRESENT is kept for archives produced before the change.
PRESENCE_OCCURRENCE_STATUSES = frozenset({"PRESENT", "DETECTED"})


def skip_reasons(raw: RawObservationRow) -> list[SkipReason]:
    """Every reason this row is unusable; empty if it can be imported."""
    reasons = []
    if raw.year is None:
        reasons.append(SkipReason.MISSING_YEAR)
    if raw.decimal_longitude is None or raw.decimal_latitude is None:
        reasons.append(SkipReason.MISSING_COORDINATES)
    if raw.occurrence_id == "":
        reasons.append(SkipReason.MISSING_OCCURRENCE_ID)
    if not raw.basis_of_record:
        reasons.append(SkipReason.MISSING_BASIS_OF_RECORD)
    if raw.occurrence_status not in PRESENCE_OCCURRENCE_STATUSES:
        reasons.append(SkipReason.OCCURRENCE_STATUS_NOT_PRESENT)
    return reasons


class ImportRefused(CommandError):
    """A preflight check refused the import; the message says what to fix.

    The admin email shows only the message: a traceback adds nothing to an
    operator task such as updating taxon keys.
    """


class SkippedObservationException(Exception):
    def __init__(self, reasons: list[SkipReason]):
        super().__init__(", ".join(reasons))
        self.reasons = reasons


class SpeciesNotFoundException(KeyError):
    """None of the row's taxon keys matches a monitored species.

    A KeyError subclass so the row builder keeps its documented contract
    (a missing species raises KeyError), while the chunk loop can tell this
    case apart from any other KeyError and report it accurately.
    """


def build_observation_from_raw(
    raw: RawObservationRow,
    current_data_import: DataImport,
    hash_datasets: dict[str, Dataset],
    hash_species: dict[str, Species],
    hash_basis_of_record: dict[str, BasisOfRecord],
    hash_verification_status: dict[str, bool],
    existing_by_stable_id: dict[str, list[ExistingObservation]],
    verification_overrides: dict[str, bool],
) -> Observation:
    """Build an Observation from a RawObservationRow.

    ``existing_by_stable_id`` is the chunk-wide lookup from
    ``fetch_existing_by_stable_id``; it must cover this row's stable id, or the
    row is treated as new to the system.

    ``verification_overrides`` maps a dataset key to a forced
    ``verified`` value, which wins over the verification status classification.

    Raises SkippedObservationException, carrying every reason from
    ``skip_reasons``, when the row is unusable. Missing month/day default to 1.

    Raises SpeciesNotFoundException (a KeyError) if the species referenced
    cannot be found.
    """
    reasons = skip_reasons(raw)
    if reasons:
        raise SkippedObservationException(reasons)
    # skip_reasons() rejected these; mypy cannot see through the call
    assert raw.year is not None

    try:
        species = species_for_raw(raw, hash_species)
    except KeyError:
        raise SpeciesNotFoundException(raw.taxon_key)

    # Some dates are incomplete, we're good as long as we have a year
    month = raw.month if raw.month is not None else 1
    day = raw.day if raw.day is not None else 1
    date = datetime.date(raw.year, month, day)

    point = Point(raw.decimal_longitude, raw.decimal_latitude, srid=4326)

    identification_verification_status_str = raw.identification_verification_status[
        :255
    ]

    verified = verification_overrides.get(raw.dataset_key.lower())
    if verified is None:
        verified = hash_verification_status.get(
            identification_verification_status_str, False
        )

    new_observation = Observation(
        gbif_id=raw.gbif_id,
        occurrence_id=raw.occurrence_id,
        species=species,
        location=point,
        date=date,
        data_import=current_data_import,
        source_dataset=hash_datasets[raw.dataset_key],
        individual_count=raw.individual_count,
        locality=raw.locality,
        municipality=raw.municipality,
        basis_of_record=hash_basis_of_record[raw.basis_of_record],
        identification_verification_status=identification_verification_status_str,
        verified=verified,
        recorded_by=raw.recorded_by,
        coordinate_uncertainty_in_meters=raw.coordinate_uncertainty_in_meters,
        references=raw.references,
    )
    # We'll use bulk_create() later, so we need to call set_stable_id() on each
    # object. It has to happen before _set_initial_data_import, which keys off it.
    new_observation.set_stable_id()
    _set_initial_data_import(
        new_observation,
        current_data_import=current_data_import,
        existing_by_stable_id=existing_by_stable_id,
    )
    return new_observation


def _set_initial_data_import(
    observation: Observation,
    current_data_import: DataImport,
    existing_by_stable_id: dict[str, list[ExistingObservation]],
) -> None:
    """Carry initial_data_import over from the observation this one replaces.

    Reads the chunk-wide dict built by ``fetch_existing_by_stable_id`` rather
    than querying per observation. Rules: no match -> this is new, its
    initial_data_import is the current import; exactly one older match -> inherit
    that match's initial_data_import; one match that is not older ->
    OtherIdenticalObservationIsNewer; more than one match -> MultipleObjectsReturned.
    """
    matches = existing_by_stable_id.get(observation.stable_id, [])

    if not matches:  # New to the system
        observation.initial_data_import = current_data_import
        return

    if len(matches) > 1:  # Multiple observations found, this is abnormal
        raise Observation.MultipleObjectsReturned

    replaced = matches[0]
    if replaced.data_import_id >= current_data_import.pk:
        raise Observation.OtherIdenticalObservationIsNewer

    observation.initial_data_import_id = replaced.initial_data_import_id


def _retired_key_line(species: Species) -> str:
    """Describe a retired COL XR key and what update_col_taxon_keys would do.

    Best effort, to tell the operator up front which species the command will
    repair and which need a manual edit. A lookup error is reported as such,
    not as "no replacement": the command may well succeed on a later run.
    """
    retired_key = species.gbif_col_taxon_key
    assert retired_key  # Only species found with a retired key get here
    line = f"{species.name}: {retired_key} -> "
    try:
        result = replacement_for_retired_key(species, retired_key)
    except (requests.RequestException, ValueError) as exc:
        return line + f"replacement lookup failed ({exc})"
    if result.matched:
        return line + str(result.col_key)
    return line + (
        f"no replacement found ({result.detail}), search the name on gbif.org "
        "and update the key in the admin"
    )


def check_col_keys_are_alive(stdout=None) -> list[str]:
    """Refuse to go on if a monitored COL XR key no longer exists at GBIF.

    COL XR keys get retired when Catalogue of Life changes the name they stand
    for, and GBIF then ignores them silently: the download succeeds without the
    taxon, and the import would delete its observations and their comments
    (#523). One lookup per species, so this is only run ahead of a real GBIF
    download.

    A key that still exists but is no longer accepted (a synonym, say) does
    not stop the import: GBIF keeps returning the records filed under that
    exact name, which can be nearly all of them or none. Such keys are logged
    and returned, one line each, for the success email.

    Raises CommandError naming every retired key. A GBIF error propagates: an
    unchecked key must not be imported on trust.
    """
    retired: list[Species] = []
    not_accepted: list[str] = []
    for species in Species.objects.order_by("name"):
        # The caller has checked that every species has a key
        assert species.gbif_col_taxon_key
        status = col_key_status(species.gbif_col_taxon_key)
        if status is None:
            retired.append(species)
        elif status != "ACCEPTED":
            accepted = accepted_col_key(species.gbif_col_taxon_key)
            line = f"{species.name} ({species.gbif_col_taxon_key}) is {status}" + (
                f"; the accepted taxon is {accepted}" if accepted else ""
            )
            not_accepted.append(line)
            _log_with_time(stdout, f"Warning: COL XR key not accepted: {line}")

    if retired:
        lines = "\n".join(f"- {_retired_key_line(species)}" for species in retired)
        raise ImportRefused(
            "Cannot import: these COL XR keys no longer exist at GBIF, they were "
            "retired by Catalogue of Life. Importing would delete the "
            f"observations of these taxa.\n\n{lines}\n\nRun `manage.py "
            "update_col_taxon_keys` (preview with --dry-run) to apply the "
            "replacements above, update the other keys in the admin, then "
            "import again."
        )
    return not_accepted


def send_successful_import_email(key_warnings: list[str] | None = None):
    """Tell the admins the import worked, and which keys need a look.

    ``key_warnings`` are the lines check_col_keys_are_alive returned. They
    change the subject too: a daily mail that always reads the same is not read.
    """
    subject = "Successful observations data import"
    body = "The daily observation data import has been successfully performed"
    if key_warnings:
        subject += f" - {len(key_warnings)} taxon key(s) need attention"
        body += (
            "\n\nThese taxon keys still exist at GBIF but are no longer accepted. "
            "GBIF only returns the observations filed under that exact name, so "
            "some may be missing:\n"
            + "\n".join(f"- {line}" for line in key_warnings)
            + "\nUpdate the key in the admin if you want all the observations of "
            "the accepted taxon."
        )
    mail_admins(subject, body, fail_silently=True)


def send_error_import_email(exception: BaseException, step: str):
    # Every step before the database import leaves the database untouched, and
    # the database import itself rolls back on failure: in all cases the
    # previous observations stay online, they are just no longer refreshed.
    if isinstance(exception, ImportRefused):
        details = str(exception)
    else:
        details = "Exception traceback:\n\n" + "".join(
            traceback.format_exception(
                type(exception), exception, exception.__traceback__
            )
        )
    body = (
        f"An error occurred during the observation data import, at step: {step}.\n\n"
        "The previous observations stay online, but the data will not be "
        f"refreshed until an import succeeds.\n\n{details}"
    )
    # fail_silently=False so a delivery problem is surfaced (the caller logs it
    # and still re-raises the original import error) rather than swallowed.
    mail_admins(
        f"ERROR during observation data import ({step})",
        body,
        fail_silently=False,
    )


def _peak_rss_mb() -> float:
    """Peak resident-set size of this process so far, in MB.

    ru_maxrss is the high-water mark (it only ever grows), so logging it at each
    step shows which step pushed memory highest - the key evidence for locating
    an OOM kill. The unit is platform-dependent: kilobytes on Linux, bytes on
    macOS.
    """
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    if sys.platform == "darwin":
        return peak / (1024 * 1024)  # bytes -> MB
    return peak / 1024  # KB -> MB


def _log_with_time(stdout, message: str) -> None:
    """Timestamped log line with peak RSS, suppressed if stdout is None (tests).

    The line is flushed immediately: under an OOM SIGKILL, block-buffered stdout
    (cron/rqworker, not a tty) would otherwise lose the last lines - exactly the
    ones that point at the crashing step.
    """
    if stdout is not None:
        stdout.write(f"{time.ctime()}: {message} [peak RSS: {_peak_rss_mb():.0f} MB]")
        stdout.flush()


def _is_url(source: str) -> bool:
    return source.startswith(("http://", "https://"))


def _download_dwca(url: str, output_path: str) -> None:
    """Stream a remote DwC-A to output_path.

    Streamed in chunks rather than read in one go: an archive can be several
    GB, far more than the memory the import is otherwise careful to spare.
    """
    try:
        # The timeout applies to each socket operation, not to the whole
        # transfer: a large archive is fine, a stalled server is not.
        with requests.get(url, stream=True, timeout=60) as response:
            response.raise_for_status()
            with open(output_path, "wb") as f:
                for chunk in response.iter_content(chunk_size=1024 * 1024):
                    f.write(chunk)
    except requests.RequestException as e:
        raise CommandError(f"Could not download the DwC-A from {url}: {e}") from e


def _batch_insert_observations(
    observations_to_insert: list[Observation],
    stdout=None,
) -> None:
    _log_with_time(stdout, "Bulk creation")
    inserted_observations = Observation.objects.bulk_create(observations_to_insert)
    _log_with_time(stdout, "Migrating comments")

    # Resolve the observations these replace, for the whole chunk in one query.
    # values_list rather than model objects: on a full re-import nearly every
    # row is a replacement, so hydrating 10k Observation rows (geometry and
    # TextFields included) per chunk was most of this step's cost.
    stable_ids = [obs.stable_id for obs in inserted_observations]
    inserted_obs_pks = {obs.pk for obs in inserted_observations}

    existing_pk_by_stable_id: dict[str, int] = dict(
        Observation.objects.filter(stable_id__in=stable_ids)
        .exclude(pk__in=inserted_obs_pks)
        .values_list("stable_id", "pk")
    )

    new_obs_ids = []
    new_pk_by_replaced_pk: dict[int, int] = {}

    for obs in inserted_observations:
        if stdout is not None:
            stdout.write("/", ending="")
        replaced_pk = existing_pk_by_stable_id.get(obs.stable_id)
        if replaced_pk is not None:
            new_pk_by_replaced_pk[replaced_pk] = obs.pk
        else:
            new_obs_ids.append(obs.id)

    # Re-point comments from the replaced observations to their replacements.
    # Comments are rare, so first ask which replaced observations actually have
    # some (one query) and update only those: one UPDATE per *commented*
    # replaced observation, near zero in practice, rather than one per replaced
    # observation - which was 10k statements per chunk on a full re-import.
    if new_pk_by_replaced_pk:
        commented_replaced_pks = (
            ObservationComment.objects.filter(
                observation_id__in=new_pk_by_replaced_pk.keys()
            )
            .values_list("observation_id", flat=True)
            .distinct()
        )
        for replaced_pk in commented_replaced_pks:
            ObservationComment.objects.filter(observation_id=replaced_pk).update(
                observation_id=new_pk_by_replaced_pk[replaced_pk]
            )

    _log_with_time(stdout, "Creating unseen observations for new observations")
    create_unseen_observations(Observation.objects.filter(id__in=new_obs_ids))


def _import_all_observations(
    raw_rows: Iterable[RawObservationRow],
    data_import: DataImport,
    hash_table_datasets: dict[str, Dataset],
    hash_table_species: dict[str, Species],
    hash_table_basis_of_record: dict[str, BasisOfRecord],
    hash_table_verification_status: dict[str, bool],
    stdout=None,
) -> tuple[int, dict[str, list[int]]]:
    """Stream rows into the DB in chunks of BULK_CREATE_CHUNK_SIZE.

    Rows are consumed a chunk at a time rather than one at a time: every chunk
    resolves its already-stored observations in a single query before any of its
    rows are built. That is what keeps the previously-imported-observation
    lookup off the per-row path.

    Each chunk is looked up after the previous chunk has been inserted, so a row
    that replaces one inserted earlier in the same import is still detected.

    Returns the number of skipped observations, and their gbifIDs keyed by
    skip reason (the shape of DataImport.skipped_observations).
    """
    skipped_observations_counter = 0
    skipped_by_reason: dict[str, list[int]] = {}
    # Read once per import, not per row
    verification_overrides = dataset_verification_overrides()

    for raw_chunk in _chunked(raw_rows, BULK_CREATE_CHUNK_SIZE):
        existing_by_stable_id = fetch_existing_by_stable_id(
            [
                Observation.build_stable_id(raw_row.occurrence_id, raw_row.dataset_key)
                for raw_row in raw_chunk
            ]
        )

        observations_to_insert: list[Observation] = []
        for raw_row in raw_chunk:
            try:
                obs = build_observation_from_raw(
                    raw_row,
                    data_import,
                    hash_datasets=hash_table_datasets,
                    hash_species=hash_table_species,
                    hash_basis_of_record=hash_table_basis_of_record,
                    hash_verification_status=hash_table_verification_status,
                    existing_by_stable_id=existing_by_stable_id,
                    verification_overrides=verification_overrides,
                )
                observations_to_insert.append(obs)
                if stdout is not None:
                    stdout.write(".", ending="")
            except SpeciesNotFoundException:
                # Deliberately not a bare KeyError: any other KeyError is a
                # bug in the row builder and must surface as itself rather
                # than be misreported as a missing species.
                raise CommandError(f"species not found in db for raw row: {raw_row}")
            except SkippedObservationException as e:
                skipped_observations_counter += 1
                for reason in e.reasons:
                    skipped_by_reason.setdefault(reason, []).append(raw_row.gbif_id)
                if stdout is not None:
                    stdout.write("x", ending="")

        if observations_to_insert:
            _log_with_time(stdout, "Bulk size reached...")
            _batch_insert_observations(observations_to_insert, stdout=stdout)

    return skipped_observations_counter, skipped_by_reason


def _import_all_images(
    image_rows: Iterable[RawImageRow], data_import: DataImport
) -> int:
    """Attach the Multimedia extension's still images to this import's observations.

    Runs once every observation of the import is inserted, because
    multimedia.txt is not ordered like the core file: an image's observation
    can be anywhere in the archive. Each chunk resolves its gbifIDs in one query
    (served by the (gbif_id, data_import) unique index), so memory stays
    O(chunk), and flags the observations it gave images (has_images) in one
    more. Images whose gbifID has no observation in this import (skipped rows)
    are dropped.

    Returns the number of stored images.
    """
    stored = 0
    still_images = (
        row for row in image_rows if row.type == "StillImage" and row.identifier
    )
    for chunk in _chunked(still_images, BULK_CREATE_CHUNK_SIZE):
        pk_by_gbif_id = {
            int(gbif_id): pk
            for gbif_id, pk in Observation.objects.filter(
                data_import=data_import,
                gbif_id__in={str(row.gbif_id) for row in chunk},
            ).values_list("gbif_id", "pk")
        }
        images = [
            ObservationImage(
                observation_id=pk_by_gbif_id[row.gbif_id],
                identifier=row.identifier,
                references=row.references,
                license=row.license,
                attribution=row.rights_holder or row.creator,
            )
            for row in chunk
            if row.gbif_id in pk_by_gbif_id
        ]
        ObservationImage.objects.bulk_create(images)
        Observation.objects.filter(
            pk__in={image.observation_id for image in images}
        ).update(has_images=True)
        stored += len(images)
    return stored


def _vacuum_analyze_rewritten_tables(stdout) -> None:
    """VACUUM ANALYZE the tables the import rewrites wholesale.

    The import replaces every observation row and every observation image (and,
    through ``migrate_unseen_observations``, most of the unseen table), so on
    commit these tables hold as many dead tuples as live ones and their
    visibility maps still describe the *previous* dataset. Until something vacuums them, an
    index-only scan has to fall back to a heap fetch per index entry: measured
    on a 100k-row import, the observations histogram did 199970 heap fetches
    and touched ~200k buffers (85 ms), against 0 heap fetches and 773 buffers
    (22 ms) once vacuumed. Waiting for autovacuum leaves that regression in
    place for however long it takes to get round to a freshly rewritten table.

    Cost is small next to the import itself: ~0.9 s for the observations table
    and ~0.15 s for the unseen table per 100k observations.

    Runs outside the import transaction, because VACUUM cannot run inside one,
    and after maintenance mode has been lifted - so it competes with live
    traffic rather than extending the outage.
    """
    if connection.in_atomic_block:
        # Nothing to do rather than a hard failure: this happens when the
        # command is driven from inside a transaction (a plain Django TestCase,
        # or a caller wrapping it in atomic()), where a rollback discards the
        # rewrite anyway.
        _log_with_time(stdout, "Skipping VACUUM ANALYZE: running inside a transaction.")
        return

    for table in (
        "dashboard_observation",
        "dashboard_observationunseen",
        "dashboard_observationimage",
    ):
        try:
            with connection.cursor() as cursor:
                # Table names are literals, never user input.
                cursor.execute(f"VACUUM (ANALYZE) {table}")
            _log_with_time(stdout, f"VACUUM ANALYZE done on {table}")
        except Exception as exc:
            # The import is already committed and the site is back up, so a
            # vacuum problem (e.g. the DB user does not own the table) must not
            # fail the command: autovacuum will get there eventually.
            _log_with_time(stdout, f"VACUUM ANALYZE failed on {table}: {exc!r}")


def run_import(
    raw_rows_factory: Callable[[], Iterable[RawObservationRow]],
    discovery_rows_factory: Callable[[], Iterable[tuple[str, str, str]]],
    *,
    image_rows_factory: Callable[[], Iterable[RawImageRow]] | None = None,
    gbif_download_id: str | None = None,
    gbif_predicate: dict | None = None,
    key_warnings: list[str] | None = None,
    stdout=None,
) -> DataImport:
    """Run the transactional observation-import pipeline.

    ``discovery_rows_factory`` feeds pass 1 (dataset / basis-of-record
    discovery) with (dataset_key, dataset_name, basis_of_record) triples;
    ``raw_rows_factory`` feeds pass 2, which builds and inserts observations;
    ``image_rows_factory`` feeds pass 3, which attaches their images (None when
    the archive has no Multimedia extension). Each call must return a fresh
    iterable. This preserves streaming for multi-million-row imports: no row
    is held in memory across passes.

    Maintenance mode is enabled for the duration of the import and always
    cleared on exit, whether the import succeeds or fails. On failure the
    transaction rolls back (leaving the database unchanged) and the error is
    re-raised - the command's ``handle()`` emails the admins about it, whatever
    the step that failed; on success an admin email is sent from here, listing
    ``key_warnings`` (see check_col_keys_are_alive) if there are any.
    """
    _log_with_time(
        stdout,
        "Real import is starting. We'll use a transaction and put the website in maintenance mode",
    )

    enable_maintenance_for_import()
    try:
        with transaction.atomic():
            current_data_import = DataImport.objects.create(
                start=timezone.now(), gbif_predicate=gbif_predicate
            )
            _log_with_time(
                stdout, f"Created a new DataImport object: #{current_data_import.pk}"
            )

            # Pass 1: discover datasets + basis-of-record values
            _log_with_time(
                stdout, "3. Pre-importing all datasets and basis of record values"
            )
            _log_with_time(
                stdout,
                "3.1 Scanning rows to get the dataset keys and basis of record values",
            )
            (
                datasets_referenced,
                bor_values_referenced,
            ) = discover_datasets_and_basis_of_record(discovery_rows_factory())

            _log_with_time(stdout, "3.3 Creating/updating the Dataset objects")
            hash_table_datasets: dict[str, Dataset] = {}
            for dataset_key, dataset_name in datasets_referenced.items():
                _log_with_time(stdout, f"Creating/updating dataset {dataset_key}")
                # Most publishers leave dwc:datasetName empty, so the download
                # often carries no name at all. Only overwrite the stored name
                # when the download actually has one - otherwise a dataset named
                # from the GBIF registry (see fill_missing_dataset_names below)
                # would be blanked again on every import.
                dataset, _ = Dataset.objects.update_or_create(
                    gbif_dataset_key=dataset_key,
                    defaults={"name": dataset_name} if dataset_name else {},
                )
                hash_table_datasets[dataset_key] = dataset

            _log_with_time(stdout, "3.4 Creating/getting the BasisOfRecord objects")
            hash_table_basis_of_record: dict[str, BasisOfRecord] = {}
            for bor_value in bor_values_referenced:
                bor, _ = BasisOfRecord.objects.get_or_create(name=bor_value)
                hash_table_basis_of_record[bor_value] = bor

            _log_with_time(stdout, "4. Creating a hash table of species")
            hash_table_species: dict[str, Species] = {
                species.gbif_col_taxon_key: species
                for species in Species.objects.all()
                if species.gbif_col_taxon_key
            }

            _log_with_time(stdout, "5. Building verification status hash")
            hash_table_verification_status = load_verification_status_hash()

            if gbif_download_id is not None:
                current_data_import.set_gbif_download_id(gbif_download_id)

            # Pass 2: build and insert observations
            _log_with_time(stdout, "Importing all rows")
            (
                current_data_import.skipped_observations_counter,
                current_data_import.skipped_observations,
            ) = _import_all_observations(
                raw_rows_factory(),
                current_data_import,
                hash_table_datasets=hash_table_datasets,
                hash_table_species=hash_table_species,
                hash_table_basis_of_record=hash_table_basis_of_record,
                hash_table_verification_status=hash_table_verification_status,
                stdout=stdout,
            )

            _log_with_time(stdout, "All observations imported")

            # Refuse to replace existing data with nothing: the previous
            # observations (and with them comments, seen/unseen status and the
            # alerts' dataset filters) would be deleted below. This is how a
            # GBIF vocabulary change (occurrenceStatus PRESENT -> DETECTED, every
            # row skipped) wiped production instances. Raising rolls back the
            # transaction and handle() emails the admins.
            if (
                not Observation.objects.filter(data_import=current_data_import).exists()
                and Observation.objects.exists()
            ):
                skipped_counts = {
                    reason: len(gbif_ids)
                    for reason, gbif_ids in current_data_import.skipped_observations.items()
                }
                raise CommandError(
                    "No observation could be imported (skipped rows by reason: "
                    f"{skipped_counts}). Aborting rather than deleting all "
                    "existing observations."
                )

            # Pass 3: attach images (before the previous import's observations,
            # and with them their images, are deleted below)
            if image_rows_factory is not None:
                _log_with_time(stdout, "Importing observation images")
                images_count = _import_all_images(
                    image_rows_factory(), current_data_import
                )
                _log_with_time(stdout, f"{images_count} observation images imported")

            _log_with_time(stdout, "Migrating unseen observations")
            migrate_unseen_observations(current_data_import)

            _log_with_time(
                stdout, "now deleting observations linked to previous data imports..."
            )
            Observation.objects.exclude(data_import=current_data_import).delete()
            _log_with_time(stdout, "Previous observations deleted")

            _log_with_time(
                stdout,
                "We'll now create or refresh the materialized views. This can take a while.",
            )
            create_or_refresh_materialized_views(
                zoom_levels=[settings.ZOOM_LEVEL_FOR_MIN_MAX_QUERY]
            )

            # Remove unused Dataset entries (and edit related alerts)
            empty_datasets = (
                Dataset.objects.annotate(obs_count=Count("observation"))
                .filter(obs_count=0)
                .prefetch_related("alert_set")
            )
            for dataset in empty_datasets:
                _log_with_time(stdout, f"Deleting (no longer used) dataset {dataset}")
                alerts_referencing_dataset = dataset.alert_set.all()  # type: ignore[attr-defined]  # Prefetched; annotate() drops the model type
                if alerts_referencing_dataset:
                    for alert in alerts_referencing_dataset:
                        _log_with_time(
                            stdout,
                            f"We'll first need to un-reference this dataset from alert #{alert}",
                        )
                        alert.datasets.remove(dataset)
                dataset.delete()

            # Remove unused BasisOfRecord entries (and edit related alerts)
            empty_basis_of_records = (
                BasisOfRecord.objects.annotate(obs_count=Count("observation"))
                .filter(obs_count=0)
                .prefetch_related("alert_set")
            )
            for bor in empty_basis_of_records:
                _log_with_time(
                    stdout, f"Deleting (no longer used) basis of record {bor}"
                )
                alerts_referencing_bor = bor.alert_set.all()  # type: ignore[attr-defined]  # Prefetched; annotate() drops the model type
                if alerts_referencing_bor:
                    for alert in alerts_referencing_bor:
                        _log_with_time(
                            stdout,
                            f"We'll first need to un-reference this basis of record from alert #{alert}",
                        )
                        alert.basis_of_record_filters.remove(bor)
                bor.delete()

            _log_with_time(stdout, "Updating the DataImport object")
            current_data_import.complete()
            _log_with_time(stdout, "Committing the transaction")

        _log_with_time(stdout, "Transaction committed")
    finally:
        # Always leave maintenance mode, even if the import raised. The work
        # above runs in a single transaction that rolls back on failure, so a
        # failed import leaves the database unchanged - there is no
        # half-imported state to protect by staying in maintenance. Leaving it
        # ON on failure would only turn a transient import error into a site
        # outage needing manual recovery (observed in production: a crashing
        # import stranded the site in maintenance mode).
        _log_with_time(stdout, "Leaving maintenance mode.")
        disable_maintenance_for_import()

    # After the transaction and after maintenance mode is lifted: the table was
    # just rewritten, so its visibility map and statistics are stale.
    _log_with_time(stdout, "Vacuuming and analyzing the rewritten tables")
    _vacuum_analyze_rewritten_tables(stdout)

    # Also after the transaction: naming datasets means one blocking HTTP call
    # per unnamed dataset, and the names are cosmetic. Doing it here keeps GBIF's
    # API off the import's critical path - it can neither hold the write
    # transaction open nor roll back an otherwise good import.
    _log_with_time(stdout, "Naming the datasets the download left unnamed")
    named_count = fill_missing_dataset_names(stdout=stdout)
    _log_with_time(stdout, f"Named {named_count} dataset(s) from the GBIF registry")

    _log_with_time(stdout, "Sending success report")
    send_successful_import_email(key_warnings)
    return current_data_import


# Any constant works: advisory locks are per database, so two instances on one
# Postgres server do not block each other.
IMPORT_LOCK_KEY = 258


@contextmanager
def _exclusive_import_lock() -> Iterator[None]:
    """Refuse to run while another import holds the lock (ofelia, cron, a manual run).

    A session advisory lock rather than a Redis key or a file: Postgres releases
    it when the connection closes, so an import killed halfway (a redeploy
    SIGKILLs it) cannot leave a stale lock behind. It needs a real session, so
    PgBouncer in transaction mode is not supported (see INSTALL.md).
    """
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_lock(%s)", [IMPORT_LOCK_KEY])
        (acquired,) = cursor.fetchone()
    if not acquired:
        raise CommandError(
            "Another import_observations run is still in progress, not starting "
            "a second one."
        )
    try:
        yield
    finally:
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_unlock(%s)", [IMPORT_LOCK_KEY])
        except DatabaseLayerError:
            # The connection died, and Postgres released the lock with it. Do
            # not let this replace the import's own error.
            pass


class Command(BaseCommand):
    help = (
        "Import new observations and delete previous ones. "
        ""
        "By default, a new download is generated at GBIF. "
        "The --source-dwca option can be used to provide an existing archive instead "
        "(a local file, or an http(s) URL)."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "--source-dwca",
            help="Use an existing dwca file as source: a local path or an http(s) URL (otherwise a new GBIF download will be generated and downloaded)",
        )

    def handle(self, *args, **options) -> None:
        # An operator typo in a manual run, reported straight to the terminal:
        # not worth an admin email.
        source_dwca = options["source_dwca"]
        if source_dwca and not _is_url(source_dwca) and not os.path.isfile(source_dwca):
            raise CommandError(f"DwC-A file not found: {source_dwca}")

        # The step currently running, named in the error email. _import()
        # advances it as it goes.
        self._step = "import lock"
        try:
            with _exclusive_import_lock():
                self._step = "preflight check"
                self._import(options)
        except Exception as exc:
            # Whatever the step, a failed import must not fail silently: the
            # previous data stays online, so the only other hint would be a
            # missing success email. Notify the admins with the traceback, then
            # re-raise so the scheduled job still exits non-zero. Guard the
            # email send so a mail problem never masks the original error.
            _log_with_time(
                self.stdout,
                f"Import failed during {self._step} ({exc!r}); notifying admins.",
            )
            try:
                send_error_import_email(exc, self._step)
            except Exception as mail_exc:
                _log_with_time(
                    self.stdout, f"Could not send the import-error email: {mail_exc!r}"
                )
            raise

    def _import(self, options) -> None:
        start_time = time.time()

        # Allow the verbosity option for our custom logging
        # (see https://reinout.vanrees.org/weblog/2017/03/08/logging-verbosity-managment-commands.html)
        verbosity = int(options["verbosity"])
        root_logger = logging.getLogger("")
        if verbosity > 1:
            root_logger.setLevel(logging.DEBUG)

        _log_with_time(self.stdout, "(Re)importing all observations")

        # Preflight: every species must have a COL XR key, otherwise the
        # download predicate is broken/empty and occurrences cannot be matched.
        # All-or-nothing on purpose - a missing key would silently drop a
        # species from monitoring. Blocks before any download is triggered.
        # A blank ("") key counts as missing too, not just NULL: it would pass a
        # NULL-only check, then be dropped from the match hash and inject an
        # empty value into the download predicate.
        missing = list(
            Species.objects.filter(
                Q(gbif_col_taxon_key__isnull=True) | Q(gbif_col_taxon_key="")
            ).order_by("name")
        )
        if missing:
            names = "\n".join(
                f"- {s.name} (legacy key: {s.gbif_taxon_key})" for s in missing
            )
            raise ImportRefused(
                "Cannot import: these species have no gbif_col_taxon_key:\n\n"
                f"{names}\n\nRun `manage.py update_col_taxon_keys` (and curate "
                "any unresolved species in the admin) before importing."
            )

        # 1. Resolve DwCA source (existing file or trigger a new GBIF download)
        gbif_predicate: dict | None = None
        tmp_source_path: str | None = None
        # Everything from here to the end of the import runs under one
        # try/finally: an archive the command downloaded itself is a temp file
        # and must be deleted whether the download, the metadata read or the
        # import fails - that includes an archive fetched from a --source-dwca
        # URL. A local file passed with --source-dwca belongs to the operator
        # and is never touched (tmp_source_path stays None).
        key_warnings: list[str] = []
        try:
            if options["source_dwca"] and _is_url(options["source_dwca"]):
                _log_with_time(
                    self.stdout,
                    f"Downloading the DWCA file from {options['source_dwca']}",
                )
                self._step = "DwC-A download"

                tmp_file = tempfile.NamedTemporaryFile(delete=False)
                source_data_path = tmp_file.name
                tmp_source_path = source_data_path
                tmp_file.close()
                _download_dwca(options["source_dwca"], source_data_path)
                _log_with_time(self.stdout, "DWCA file downloaded")
            elif options["source_dwca"]:
                _log_with_time(self.stdout, "Using a user-provided DWCA file")
                source_data_path = options["source_dwca"]
            else:
                _log_with_time(
                    self.stdout,
                    "No DWCA file provided, we'll generate and get a new GBIF download",
                )
                # Still part of the preflight: a retired key must stop the run
                # before a download is requested. Not done for a provided
                # archive, whose keys may belong to an older COL XR release.
                _log_with_time(
                    self.stdout, "Checking that the COL XR keys still exist at GBIF"
                )
                key_warnings = check_col_keys_are_alive(self.stdout)

                _log_with_time(
                    self.stdout,
                    "Triggering a GBIF download and waiting for it - this can be long...",
                )
                self._step = "GBIF download"

                tmp_file = tempfile.NamedTemporaryFile(delete=False)
                source_data_path = tmp_file.name
                tmp_source_path = source_data_path
                tmp_file.close()
                # This might take several minutes...
                gbif_predicate = settings.GBIF_ALERT["GBIF_DOWNLOAD_CONFIG"][
                    "PREDICATE_BUILDER"
                ](Species.objects.all())
                _log_with_time(
                    self.stdout,
                    f"GBIF predicate sent to the download API: {json.dumps(gbif_predicate)}",
                )

                # The download library reports progress (the download_id GBIF returns,
                # each retry, and any non-200 status) via the root logger at INFO, which
                # is swallowed at the default verbosity - so the GBIF exchange is normally
                # invisible. Bridge it to our stdout for the duration of the download so we
                # can confirm the predicate produced a real download (and not, say, an auth
                # or quota error), then restore the previous logging state.
                gbif_handler = logging.StreamHandler(sys.stdout)
                gbif_handler.setFormatter(
                    logging.Formatter("%(asctime)s: GBIF download: %(message)s")
                )
                previous_root_level = root_logger.level
                root_logger.addHandler(gbif_handler)
                if (
                    root_logger.level == logging.NOTSET
                    or root_logger.level > logging.INFO
                ):
                    root_logger.setLevel(logging.INFO)
                try:
                    download_gbif_occurrences(
                        gbif_predicate,
                        username=settings.GBIF_ALERT["GBIF_DOWNLOAD_CONFIG"][
                            "USERNAME"
                        ],
                        password=settings.GBIF_ALERT["GBIF_DOWNLOAD_CONFIG"][
                            "PASSWORD"
                        ],
                        output_path=source_data_path,
                        # Give up on a download that never becomes ready, so
                        # the admins hear about it (see handle()) instead of
                        # the command waiting indefinitely.
                        max_wait=settings.GBIF_DOWNLOAD_MAX_WAIT_HOURS * 60 * 60,
                    )
                finally:
                    root_logger.removeHandler(gbif_handler)
                    root_logger.setLevel(previous_root_level)
                _log_with_time(self.stdout, "Observations downloaded")

            # 2. Extract gbif_download_id from DwCA metadata (only needs to read metadata)
            self._step = "reading the DwC-A metadata"
            _log_with_time(self.stdout, "Opening DWCA to read metadata")
            with DwCAReader(source_data_path) as dwca:
                gbif_download_id = extract_gbif_download_id_from_dwca(dwca)
                # Older or hand-made archives may lack the Multimedia extension:
                # their observations are then imported without images.
                has_images = any(
                    f.file_descriptor.type == _MULTIMEDIA_ROW_TYPE
                    for f in dwca.extension_files
                )
            _log_with_time(
                self.stdout,
                f"GBIF download id read from DWCA metadata: {gbif_download_id} "
                f"(page: https://www.gbif.org/occurrence/download/{gbif_download_id} - "
                f"archive: https://api.gbif.org/v1/occurrence/download/request/{gbif_download_id}.zip)",
            )

            # 3. Build a fresh-generator factory that lazily streams rows
            def raw_rows_factory() -> Iterable[RawObservationRow]:
                # A generator function, so each call returns a fresh iterator, and
                # the reader is closed when the pass ends. The previous generator
                # expression never closed its DwCAReader.
                # Metadata was already read at step 2 by its own reader; parsing the
                # EML again on each row pass is wasted work.
                with DwCAReader(source_data_path, skip_metadata=True) as dwca:
                    for values in dwca.iter_terms(_IMPORT_TERMS):
                        yield _raw_from_values(values)

            def image_rows_factory() -> Iterable[RawImageRow]:
                with DwCAReader(source_data_path, skip_metadata=True) as dwca:
                    multimedia = next(
                        f
                        for f in dwca.extension_files
                        if f.file_descriptor.type == _MULTIMEDIA_ROW_TYPE
                    )
                    for values in multimedia.iter_terms(_IMAGE_TERMS):
                        yield _raw_image_from_values(values)

            def discovery_rows_factory() -> Iterable[tuple[str, str, str]]:
                with DwCAReader(source_data_path, skip_metadata=True) as dwca:
                    for dataset_key, dataset_name, basis_of_record in dwca.iter_terms(
                        _DISCOVERY_TERMS
                    ):
                        yield (
                            dataset_key.strip(),
                            dataset_name.strip(),
                            basis_of_record.strip(),
                        )

            # 4. Run the transactional pipeline
            self._step = "database import"
            run_import(
                raw_rows_factory,
                discovery_rows_factory,
                image_rows_factory=image_rows_factory if has_images else None,
                gbif_download_id=gbif_download_id,
                gbif_predicate=gbif_predicate,
                key_warnings=key_warnings,
                stdout=self.stdout,
            )
        finally:
            # 5. Clean up the temporary DwCA (only if we downloaded it ourselves)
            if tmp_source_path is not None and os.path.exists(tmp_source_path):
                _log_with_time(self.stdout, "Deleting the (temporary) source DWCA file")
                os.unlink(tmp_source_path)

        elapsed_time = time.time() - start_time
        elapsed_minutes = int(elapsed_time // 60)
        elapsed_seconds = int(elapsed_time % 60)
        _log_with_time(
            self.stdout,
            f"Import observations process successfully completed in {elapsed_minutes}m {elapsed_seconds}s",
        )
