import datetime
from typing import Annotated, Literal

from django.conf import settings
from ninja import Schema
from pydantic import AfterValidator, Field, field_validator

from dashboard.id_lists import parse_id_list

# Closed-choice value sets, exposed as enums in the OpenAPI schema (and validated
# by ninja on input). Keep in sync with the corresponding model constants
# (dashboard.models.Alert.* etc.). `language` is intentionally NOT a Literal: it
# comes from settings.LANGUAGES, which is configurable per instance.
VerifiedFilter = Literal["all", "verified", "unverified"]
AreaFilterMode = Literal["inside", "approaching", "both"]
EmailNotificationFrequency = Literal["N", "D", "W", "M"]
ObservationStatus = Literal["all", "viewed", "notViewed"]  # "all" / absent = no filter
DelayUnit = Literal["days", "weeks", "months", "years"]
# Keep in sync with SkipReason in dashboard/management/commands/import_observations.py
# (enforced by test_skip_reasons_are_documented_as_an_enum).
SkipReasonCode = Literal[
    "missing_year",
    "missing_coordinates",
    "missing_occurrence_id",
    "missing_basis_of_record",
    "occurrence_status_not_present",
]

# Documented on every id filter: API.md deliberately holds no endpoint
# reference, so /api/v2/docs is where an external consumer learns that the
# compact spelling exists.
_ID_LIST_DESC = (
    "A list of ids. As a query parameter this may be repeated "
    "(`?speciesIds=1&speciesIds=2`) or given compactly as comma-separated "
    "ids and inclusive ranges (`?speciesIds=1-350,402`). The compact form "
    "keeps a filter selecting hundreds of ids within the server's "
    "request-line limit. Both forms are equivalent and may be mixed."
)

# `language` is not a fixed enum (instance-configurable via settings.LANGUAGES),
# so it stays a plain string with a description rather than a Literal.
_LANGUAGE_DESC = (
    "A language code enabled on this site (see settings.LANGUAGES, e.g. en/fr/nl)."
)


# Per-language texts (species vernacular names, alert template names and
# descriptions) as {language code: text}. The flat En/Fr/Nl fields predate them
# and only cover those three languages: they stay for existing API clients.
ByLanguage = Annotated[
    dict[str, str],
    Field(
        description=(
            "One entry per language code in settings.LANGUAGES (every language "
            'this version supports, enabled on this site or not); "" when not set.'
        )
    ),
]
_DEPRECATED_FLAT = Field(
    description=(
        "Deprecated: covers en/fr/nl only. Use the per-language field "
        "(vernacularNames, names or descriptions) instead."
    ),
    json_schema_extra={"deprecated": True},
)
DeprecatedStr = Annotated[str, _DEPRECATED_FLAT]
DeprecatedOptionalStr = Annotated[str | None, _DEPRECATED_FLAT]


def _check_language_codes(names: dict[str, str]) -> dict[str, str]:
    """Refuse unknown codes rather than drop them: a typo would lose the text."""
    unknown = sorted(set(names) - {code for code, _name in settings.LANGUAGES})
    if unknown:
        raise ValueError(f"Unknown language code(s): {', '.join(unknown)}")
    return names


ByLanguageIn = Annotated[dict[str, str], AfterValidator(_check_language_codes)]


class SpeciesOut(Schema):
    id: int
    scientificName: str
    vernacularNameEn: DeprecatedStr
    vernacularNameNl: DeprecatedStr
    vernacularNameFr: DeprecatedStr
    vernacularNames: ByLanguage
    gbifTaxonKey: int | None = Field(
        description=(
            "Legacy GBIF backbone taxon key. Numeric in GBIF's data model, so "
            "returned as an integer. Null for a species that only has a COL key - "
            "the backbone is frozen, so a species described after the freeze has "
            "no such key. Distinct from `gbifId` (an occurrence identifier) which "
            "GBIF models as a string - the int/str split is intrinsic to GBIF, "
            "not an inconsistency in this API."
        ),
    )
    gbifColTaxonKey: str | None = Field(
        default=None,
        description=(
            "Catalogue of Life (COL XR) taxon key - alphanumeric. Primary key "
            "used for GBIF downloads and occurrence matching. Null until the "
            "operator has run update_col_taxon_keys. Distinct from the "
            "legacy integer gbifTaxonKey, which is retained for reference."
        ),
    )
    tags: list[str]
    imageUrl: str
    imageSourceUrl: str
    imageAttribution: str
    imageLicense: str
    imageSourceType: str


class SpeciesIn(Schema):
    """Payload to create a species (superuser only).

    Mirrors the fields exposed by the Django admin's Species form.
    `vernacularNames` maps to the django-modeltranslation columns
    (vernacular_name_<code>). `imageSourceType` is intentionally absent: it
    is derived server-side (MANUAL when an image URL is given, else empty),
    exactly as SpeciesAdmin.save_model does.
    """

    scientificName: str
    gbifTaxonKey: int | None = Field(
        default=None,
        description=(
            "Legacy GBIF backbone taxon key. Optional: supply this, "
            "gbifColTaxonKey, or both. A species with neither is refused with "
            "422, since it could never match a GBIF download."
        ),
    )
    gbifColTaxonKey: str | None = None
    vernacularNameEn: DeprecatedStr = ""
    vernacularNameFr: DeprecatedStr = ""
    vernacularNameNl: DeprecatedStr = ""
    vernacularNames: ByLanguageIn = Field(
        default_factory=dict,
        description=(
            "Vernacular name per language code (see settings.LANGUAGES). Wins "
            "over the deprecated flat field of the same language."
        ),
    )
    tags: list[str] = Field(default_factory=list)
    imageUrl: str = ""
    imageSourceUrl: str = ""
    imageAttribution: str = ""
    imageLicense: str = ""


class SpeciesPatchIn(Schema):
    """Payload to partially update a species (superuser only).

    Every field is optional and None means "leave unchanged", the same
    convention as AreaPatchIn. `tags`, when given, replaces the whole set (an
    empty list therefore clears every tag). String fields are cleared by
    sending "". gbifTaxonKey is the one exception: since None is the
    "unchanged" marker, it cannot be reset to null here - that stays an admin
    operation. `imageSourceType` is derived server-side, exactly as on create.
    """

    scientificName: str | None = None
    gbifTaxonKey: int | None = None
    gbifColTaxonKey: str | None = None
    vernacularNameEn: DeprecatedOptionalStr = None
    vernacularNameFr: DeprecatedOptionalStr = None
    vernacularNameNl: DeprecatedOptionalStr = None
    vernacularNames: ByLanguageIn | None = Field(
        default=None,
        description=(
            "Vernacular name per language code (see settings.LANGUAGES). Only "
            'the languages given change, "" clears one. Wins over the '
            "deprecated flat field of the same language."
        ),
    )
    tags: list[str] | None = None
    imageUrl: str | None = None
    imageSourceUrl: str | None = None
    imageAttribution: str | None = None
    imageLicense: str | None = None


class SpeciesPerPolygonIn(Schema):
    geojson: dict  # GeoJSON FeatureCollection (EPSG:4326), Polygon/MultiPolygon features


class SpeciesPerPolygonOut(SpeciesOut):
    observationCountInPolygon: int


class DatasetOut(Schema):
    id: int
    gbifDatasetKey: str
    name: str


class AreaOut(Schema):
    id: int
    name: str
    isUserSpecific: bool
    tags: list[str]


class BasisOfRecordOut(Schema):
    id: int
    name: str


class DataImportOut(Schema):
    id: int
    name: str
    startedAt: datetime.datetime
    endedAt: datetime.datetime | None
    importedCount: int
    newObservationsCount: int
    skippedCount: int = Field(
        description="Rows of the GBIF download left out as unusable. Which rows "
        "and why: /api/v2/data-imports/{id}/skipped-observations/."
    )
    gbifDownloadId: str


class SkippedReasonOut(Schema):
    reason: SkipReasonCode = Field(
        description="Why the rows were left out: a missing year, missing "
        "coordinates, an empty occurrenceID or basisOfRecord, or an "
        "occurrenceStatus other than PRESENT (e.g. an absence record)."
    )
    gbifIds: list[int] = Field(
        description="GBIF occurrence keys of the rows, each viewable at "
        "https://www.gbif.org/occurrence/<gbifId>."
    )


class FiltersQuery(Schema):
    speciesIds: list[int] = Field(default_factory=list, description=_ID_LIST_DESC)
    datasetIds: list[int] = Field(default_factory=list, description=_ID_LIST_DESC)
    basisOfRecordIds: list[int] = Field(default_factory=list, description=_ID_LIST_DESC)
    startDate: datetime.date | None = None
    endDate: datetime.date | None = None
    areaIds: list[int] = Field(default_factory=list, description=_ID_LIST_DESC)
    status: ObservationStatus | None = None  # mapped to internal seen/unseen
    initialDataImportIds: list[int] = Field(
        default_factory=list, description=_ID_LIST_DESC
    )
    verifiedFilter: VerifiedFilter = "all"
    areaFilterMode: AreaFilterMode = "inside"
    approachingDistanceKm: float | None = None

    # As a query string, each id list also accepts the compact spelling
    # (`?speciesIds=1-350,402`) that keeps a several-hundred-species alert
    # within the web server's request-line limit - see dashboard.id_lists.
    # The annotation stays list[int] on purpose: this is an accepted input
    # encoding, not a second type, so the OpenAPI schema (and the TypeScript
    # types generated from it) keep describing the payload rather than the
    # spelling.
    @field_validator(
        "speciesIds",
        "datasetIds",
        "basisOfRecordIds",
        "areaIds",
        "initialDataImportIds",
        mode="before",
    )
    @classmethod
    def _expand_id_list(cls, value):
        # Untouched for anything unexpected: pydantic reports it better than
        # we would. JSON bodies arrive as a list of ints and pass through
        # parse_id_list unchanged.
        if not isinstance(value, (list, tuple)):
            return value
        return parse_id_list(str(item) for item in value)


class ObservationImageOut(Schema):
    """A photo of this observation, as published to GBIF.

    Not to be confused with the generic species image (`imageUrl` on species).
    """

    thumbnailUrl: str = Field(
        description="200px-wide JPEG served by GBIF's image cache."
    )
    originalUrl: str = Field(description="The full-size image file, as published.")
    sourceUrl: str  # page to credit/link back to; empty when not provided
    attribution: str  # empty when not provided
    license: str  # empty when not provided


class ObservationOut(Schema):
    id: int
    stableId: str
    gbifId: str = Field(
        description=(
            "GBIF occurrence identifier. A string in GBIF's data model (unlike "
            "the numeric `gbifTaxonKey` on species), and returned as a string "
            "for fidelity to GBIF. The int/str split is intrinsic, not a bug."
        )
    )
    lat: float | None
    lon: float | None
    scientificName: str
    vernacularNameEn: DeprecatedStr
    vernacularNameNl: DeprecatedStr
    vernacularNameFr: DeprecatedStr
    vernacularNames: ByLanguage
    datasetName: str
    date: datetime.date
    municipality: str
    verified: bool
    identificationVerificationStatus: str  # empty string when not provided by GBIF
    basisOfRecordId: int
    basisOfRecordName: str
    viewedByCurrentUser: bool | None = None
    firstImage: ObservationImageOut | None = Field(
        description="The observation's first photo, or null when it has none."
    )


class ObservationsPageOut(Schema):
    count: int  # total matching observations across all pages
    speciesCount: int
    datasetsCount: int
    page: int
    pageSize: int
    totalPages: int
    hasNextPage: bool
    hasPreviousPage: bool
    items: list[ObservationOut]


class GalleryItemOut(Schema):
    """An observation with photos, as the results gallery shows it.

    Deliberately slimmer than ObservationOut: a tile shows the photo, the
    species and the date, and opens the observation by its stableId. The
    vernacular names are kept for pickVernacular, as in SpeciesCountOut.
    """

    stableId: str
    scientificName: str
    vernacularNameEn: DeprecatedStr
    vernacularNameNl: DeprecatedStr
    vernacularNameFr: DeprecatedStr
    vernacularNames: ByLanguage
    date: datetime.date
    image: ObservationImageOut = Field(description="The observation's first photo.")


class GalleryPageOut(Schema):
    count: int  # observations with photos matching the filters, across all pages
    items: list[GalleryItemOut]


class CountOut(Schema):
    """The number of observations matching a filter set."""

    count: int


class HistogramEntryOut(Schema):
    year: int
    month: int
    count: int


class SpeciesCountOut(Schema):
    """A species present in a filtered result set, with its observation count.

    Deliberately slimmer than SpeciesOut: this feeds a summary table, so the
    tags, image and taxon-key fields would be dead weight on every row (and
    the tags would cost a prefetch). The vernacular names are kept so the
    frontend's pickVernacular helper and the scientific/vernacular
    display toggle work unchanged.
    """

    id: int
    scientificName: str
    vernacularNameEn: DeprecatedStr
    vernacularNameNl: DeprecatedStr
    vernacularNameFr: DeprecatedStr
    vernacularNames: ByLanguage
    count: int


class DatasetCountOut(Schema):
    """A dataset present in a filtered result set, with its observation count."""

    id: int
    name: str
    gbifDatasetKey: str
    count: int


class CommentOut(Schema):
    id: int
    authorUsername: str | None
    createdAt: datetime.datetime
    text: str | None
    deletedBecauseAuthorDeleted: bool


class CommentIn(Schema):
    text: str


class InitialDataImportOut(Schema):
    """The data import that first brought an observation into the system."""

    id: int
    name: str
    startedAt: datetime.datetime


class ObservationDetailOut(Schema):
    id: int
    stableId: str
    gbifId: str = Field(
        description=(
            "GBIF occurrence identifier. A string in GBIF's data model (unlike "
            "the numeric `gbifTaxonKey` on species), and returned as a string "
            "for fidelity to GBIF. The int/str split is intrinsic, not a bug."
        )
    )
    lat: float | None
    lon: float | None
    scientificName: str
    vernacularNameEn: DeprecatedStr
    vernacularNameNl: DeprecatedStr
    vernacularNameFr: DeprecatedStr
    vernacularNames: ByLanguage
    datasetName: str
    gbifDatasetKey: str
    date: datetime.date
    individualCount: int | None
    locality: str
    municipality: str
    recordedBy: str
    references: str
    identificationVerificationStatus: str  # empty string when not provided by GBIF
    verified: bool
    verifiedByDatasetOverride: bool = Field(
        description=(
            "True when `verified` was forced by the instance configuration "
            "(dataset always/never considered verified) rather than derived "
            "from identificationVerificationStatus."
        )
    )
    basisOfRecordId: int
    basisOfRecordName: str
    coordinateUncertaintyInMeters: float | None
    initialDataImport: InitialDataImportOut
    viewedByCurrentUser: bool | None
    canBeMarkedNotViewed: bool = Field(
        description=(
            "Per-user capability flag: true when this observation matches one of "
            "the caller's alerts and can therefore be marked not viewed. False for "
            "anonymous callers and observations outside the caller's alerts."
        )
    )
    comments: list[CommentOut]
    images: list[ObservationImageOut]


class AlertNotificationFrequencyOut(Schema):
    id: EmailNotificationFrequency
    label: str


class AlertIn(Schema):
    name: str
    speciesIds: list[int]
    datasetIds: list[int] = Field(default_factory=list)
    basisOfRecordIds: list[int] = Field(default_factory=list)
    areaIds: list[int] = Field(default_factory=list)
    emailNotificationsFrequency: EmailNotificationFrequency = "W"
    verifiedFilter: VerifiedFilter = "all"
    areaFilterMode: AreaFilterMode = "inside"
    approachingDistanceKm: float | None = None


class AlertFromTemplateIn(Schema):
    templateId: int
    name: str
    emailNotificationsFrequency: EmailNotificationFrequency = "W"


class AlertSpeciesOut(Schema):
    scientificName: str
    vernacularNameEn: DeprecatedStr
    vernacularNameNl: DeprecatedStr
    vernacularNameFr: DeprecatedStr
    vernacularNames: ByLanguage


class AlertOut(Schema):
    id: int
    name: str
    speciesIds: list[int]
    datasetIds: list[int]
    basisOfRecordIds: list[int]
    areaIds: list[int]
    emailNotificationsFrequency: EmailNotificationFrequency
    verifiedFilter: VerifiedFilter
    areaFilterMode: AreaFilterMode
    approachingDistanceKm: float | None
    notViewedCount: int
    speciesDetails: list[AlertSpeciesOut]
    lastEmailSentAt: datetime.datetime | None
    # The alert's WFS feed URL (also serves CSV/GeoJSON); None while disabled.
    feedUrl: str | None


class AlertTemplateOut(Schema):
    id: int
    nameEn: DeprecatedStr
    nameFr: DeprecatedStr
    nameNl: DeprecatedStr
    descriptionEn: DeprecatedStr
    descriptionFr: DeprecatedStr
    descriptionNl: DeprecatedStr
    names: ByLanguage
    descriptions: ByLanguage
    speciesIds: list[int]
    datasetIds: list[int]
    basisOfRecordIds: list[int]
    areaIds: list[int]
    verifiedFilter: VerifiedFilter
    areaFilterMode: AreaFilterMode
    approachingDistanceKm: float | None
    speciesDetails: list[AlertSpeciesOut]


class AlertTemplatePublishedOut(Schema):
    id: int


class AreaIn(Schema):
    """Payload to create an area from GeoJSON."""

    name: str
    geojson: dict = Field(
        description=(
            "Area geometry in EPSG:4326: a GeoJSON FeatureCollection, a single "
            "Feature, or a bare Polygon / MultiPolygon geometry. All polygons "
            "found are merged into the single MultiPolygon of one area. Only "
            "EPSG:4326 is accepted - reproject before sending."
        )
    )
    shared: bool = Field(
        default=False,
        description=(
            "Create a shared area, visible to every user, instead of one "
            "private to the caller. Operators (superusers) only - anyone else "
            "asking for a shared area is refused with 403."
        ),
    )
    tags: list[str] = Field(
        default_factory=list,
        description="Free-form tags, created on the fly if they do not exist yet.",
    )


class AreaPatchIn(Schema):
    name: str | None = None
    geojson: dict | None = None  # None means "leave geometry unchanged"
    tags: list[str] | None = None  # None means "leave tags unchanged"; [] clears them


class SignInIn(Schema):
    username: str
    password: str


class SignInOut(Schema):
    username: str


class SignUpIn(Schema):
    username: str
    firstName: str = ""
    lastName: str = ""
    email: str
    language: str = Field(description=_LANGUAGE_DESC)
    password1: str
    password2: str


class PasswordChangeIn(Schema):
    oldPassword: str
    newPassword1: str
    newPassword2: str


class ProfileOut(Schema):
    username: str
    firstName: str
    lastName: str
    email: str
    language: str = Field(description=_LANGUAGE_DESC)
    delayValue: int
    delayUnit: DelayUnit


class ProfileIn(Schema):
    firstName: str
    lastName: str
    email: str
    language: str = Field(description=_LANGUAGE_DESC)
    delayValue: int
    # Kept as a plain string (not DelayUnit) so the view's own validation runs and
    # returns the curated ValidationErrorOut shape; a Literal would pre-empt it
    # with ninja's generic 422. Allowed values match DelayUnit.
    delayUnit: str = Field(description="One of: days, weeks, months, years.")


class DetailErrorOut(Schema):
    """Single-message error envelope.

    Used for all 4xx responses that do not carry per-field validation details.
    Equivalent in shape to django-ninja's default error body, made explicit so
    every endpoint declares it in its `response={...}` map and it appears in
    the OpenAPI schema.
    """

    detail: str


class ValidationErrorOut(Schema):
    """Field-validation error envelope.

    Used for 422 responses that carry per-field error messages. The top-level
    `detail` lets clients display a generic message when they don't iterate
    per-field; `errors` is a map of field name to a list of validation
    messages for that field.
    """

    detail: str
    errors: dict[str, list[str]]


class QueuedOut(Schema):
    """Acknowledgement that a bulk operation was queued for async processing.

    `count` is the number of rows the operation will affect (e.g. matching
    observations currently unseen by the user, for bulk mark-as-seen).
    """

    queued: bool
    count: int


class OkOut(Schema):
    """Simple boolean acknowledgement response."""

    ok: bool


class PageFragmentOut(Schema):
    """Rendered HTML for a page fragment (internal SPA helper endpoint)."""

    html: str


class UserStatusOut(Schema):
    """Per-user notification dots shown in the navbar (internal SPA helper endpoint).

    Mirrors the `user` block injected in the nav config at page load; the SPA
    re-fetches it after actions that can change either flag, so the dots stay
    correct without a full page reload. Both flags are False for anonymous users.
    """

    hasUnseenNews: bool
    hasAlertsWithUnseenObservations: bool


class AlertNameSuggestionOut(Schema):
    """A suggested, not-yet-used alert name (internal SPA helper endpoint)."""

    name: str


class GeoJSONFeatureOut(Schema):
    """A single GeoJSON Feature as produced by Django's geojson serializer.

    `geometry` and `properties` are passed through untyped - the schema
    documents the Feature envelope without constraining the geometry internals.
    """

    type: str
    id: int
    properties: dict
    geometry: dict | None


class GeoJSONFeatureCollectionOut(Schema):
    """A GeoJSON FeatureCollection (EPSG:4326) from Django's geojson serializer.

    Coordinates are WGS84 (EPSG:4326). Django's geojson serializer dropped the
    non-standard `crs` member in 5.0 (per RFC 7946), so the wire format is just
    `type` + `features`.
    """

    type: str
    features: list[GeoJSONFeatureOut]


class ApiTokenOut(Schema):
    """A personal access token, without its secret value."""

    id: int
    name: str
    prefix: str
    createdAt: datetime.datetime
    lastUsedAt: datetime.datetime | None


class ApiTokenCreateIn(Schema):
    name: str


class ApiTokenCreatedOut(ApiTokenOut):
    """Returned once on creation - carries the raw token, shown only this time."""

    token: str
