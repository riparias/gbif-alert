"""Public-facing API views"""
from django.conf import settings
from django.contrib.gis.gdal import GDALException
from django.contrib.gis.geos import GEOSException, GEOSGeometry
from django.core.exceptions import BadRequest
from django.core.paginator import Paginator
from django.db.models import Count, Exists, OuterRef
from django.http import JsonResponse, HttpRequest
from django.shortcuts import get_object_or_404
from gisserver.features import FeatureType, ServiceDescription, field  # type: ignore
from gisserver.types import XsdElement, XsdTypes  # type: ignore
from gisserver.views import WFSView  # type: ignore

from dashboard.models import (
    Alert,
    DATA_SRID,
    Observation,
    ObservationUnseen,
    Species,
)
from dashboard.views.deprecation import deprecated_endpoint
from dashboard.views.helpers import (
    model_to_json_list,
    filtered_observations_from_request,
    extract_int_request,
)

# What `order` accepts on the data page, each optionally prefixed with "-": the
# columns the pre-SPA observations table sorted on, plus the id default. An
# allow-list, since order_by() would otherwise sort on any related field.
_DATA_PAGE_ORDER_FIELDS = {
    "id",
    "pk",
    "gbif_id",
    "date",
    "species__name",
    "source_dataset__name",
}
_DATA_PAGE_MAX_LIMIT = 1000


@deprecated_endpoint(successor="/api/v2/observations/counter/")
def filtered_observations_counter_json(request: HttpRequest) -> JsonResponse:
    """Count the observations according to the filters received

    See dashboard/views/helpers.py (filtered_observations_from_request) for the observations filtering.

    parameters:
    - filters: same format than other endpoints: getting observations, map tiles, ...
    """
    qs = filtered_observations_from_request(request)
    return JsonResponse({"count": qs.count()})


@deprecated_endpoint(successor="/api/v2/observations/")
def filtered_observations_data_page_json(request: HttpRequest) -> JsonResponse:
    """Main endpoint to get paginated observations (data tables, ...)

    parameters:
    - filters: same format than other endpoints: getting observations, map tiles, ... (See `internal_api.py`'s docstring)
    - order: optional, observations order: one of id, pk, gbif_id, date, species__name, source_dataset__name,
      optionally prefixed with "-" for descending. Defaults to id.
    - mode: "normal" | "short". Defaults to normal. If short, only the most important fields are returned
    - limit: number of observations per page, 1 to 1000. Defaults to 50.
    - page_number: requested page number

    An invalid parameter returns a 400.

    response example (normal mode):

    {
      "results": [
        {
          "id": 1130128,
          "stableId": "58b86259157a6c9bd98f6fc8025bc51a796fdf7d",
          "gbifId": "4399020308",
          "lat": 50.62886099999997,
          "lon": 4.453551,
          "scientificName": "Vespa Velutina",
          "vernacularName": "",
          "datasetName": "DEMNA-DNE : Early warning system on Introduced Species in Wallonia",
          "date": "2023-08-21",
          "seenByCurrentUser": false
        },
        {
          "id": 1130129,
          "stableId": "c3356897d006583b8f22a3c5c655a54a348079d7",
          "gbifId": "4399020310",
          "lat": 50.61108599999998,
          "lon": 5.579655,
          "scientificName": "Vespa Velutina",
          "vernacularName": "",
          "datasetName": "DEMNA-DNE : Early warning system on Introduced Species in Wallonia",
          "date": "2023-08-21",
          "seenByCurrentUser": false
        },
        {
          "id": 1130144,
          "stableId": "873fb841920d13d9d55f1714bdccb7fa518c28e7",
          "gbifId": "4399020302",
          "lat": 50.667837999999996,
          "lon": 5.471714,
          "scientificName": "Vespa Velutina",
          "vernacularName": "",
          "datasetName": "DEMNA-DNE : Early warning system on Introduced Species in Wallonia",
          "date": "2023-08-21",
          "seenByCurrentUser": false
        }
      ],
      "pageNumber": 1,
      "firstPage": 1,
      "lastPage": 44436,
      "totalResultsCount": 133306
    }

    Notes:
        - If the page number is negative or greater than the number of pages, it returns the last page.
        - If no results are returned because of the filtering: totalResultsCount == 0 and results == []
    """

    # Always impose a deterministic order: paginating an unordered queryset can
    # return inconsistent pages (rows in arbitrary order). Default to ascending
    # id when the caller does not request a specific order.
    order = request.GET.get("order") or "id"
    if order.removeprefix("-") not in _DATA_PAGE_ORDER_FIELDS:
        raise BadRequest(f"Invalid order: {order!r}")
    limit = extract_int_request(request, "limit")
    if limit is None:
        limit = 50
    if not 1 <= limit <= _DATA_PAGE_MAX_LIMIT:
        raise BadRequest(f"Invalid limit: must be 1 to {_DATA_PAGE_MAX_LIMIT}")
    mode = request.GET.get("mode", "normal")
    if mode not in ("normal", "short"):
        raise BadRequest(f"Invalid mode: {mode!r}")
    page_number = extract_int_request(request, "page_number")

    observations = filtered_observations_from_request(request).order_by(order)

    paginator = Paginator(observations, limit)

    page = paginator.get_page(page_number)

    if mode == "normal":
        results = [obs.as_dict(for_user=request.user) for obs in page.object_list]
    else:
        results = [obs.as_short_dict() for obs in page.object_list]

    return JsonResponse(
        {
            "results": results,
            "pageNumber": page.number,  # Number of the current page
            "firstPage": page.paginator.page_range.start,
            # page_range is a python range, (last element not included!)
            "lastPage": page.paginator.page_range.stop - 1,
            "totalResultsCount": page.paginator.count,
        }
    )


@deprecated_endpoint(successor="/api/v2/species/")
def species_list_json(_) -> JsonResponse:
    """A list of all species known to the system, in JSON format

    Order: undetermined
    """
    return model_to_json_list(Species)


@deprecated_endpoint(successor="/api/v2/species/per-polygon/")
def species_per_polygon_json(request: HttpRequest) -> JsonResponse:
    """An object with species details and observations counter, for each species that occurs in the given polygon

    Method: GET

    Params:
        p: the polygon as a URL-encoded Well-know text string (EPSG:4326)

    Sample output:
    [
        {
        "id": 1,
        "scientificName": "Elodea nuttallii",
        "vernacularName": "",
        "gbifTaxonKey": 5329212,
        "groupCode": "PL",
        "observationCountInPolygon": 1
        },
        ...
    ]
    """
    p = request.GET.get("p")
    if not p:
        raise BadRequest("p parameter is required")
    try:
        # Unparseable text raises ValueError or GEOSException, coordinates
        # outside EPSG:4326 raise GDALException on the transform.
        feature = GEOSGeometry(p, srid=4326).transform(DATA_SRID, clone=True)
    except (ValueError, GEOSException, GDALException) as e:
        raise BadRequest(f"Invalid polygon: {e}") from e

    annotated_species = Species.objects.filter(
        observation__location__within=feature
    ).annotate(num_observations=Count("observation"))

    r = []
    for entry in annotated_species:
        d = entry.as_dict
        d["observationCountInPolygon"] = entry.num_observations
        r.append(d)

    return JsonResponse(r, safe=False)


# Unfortunately I can't make the  "flattened feature" approach of django-gisserver to
# work, so I have to define custom classes for all the "complex" fields I want to expose
# I also have to override the type in the constructor if it ius not an integer otherwise
# the metadata will be incorrect and values will appear as NULL in QGIS, for example.
# Beware: the interactions with model_attributes is quite messy and not well documented
# in the django-gisserver documentation. This is ugly, but this is the only way I found.
class XSDElementForceStringType(XsdElement):
    """Custom helper to force a string type in the XSD metadata"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.type = XsdTypes.string


class CustomXsdElementGBIFTaxonKey(XsdElement):
    def get_value(self, instance):
        return instance.species.gbif_taxon_key


class CustomXsdElementCOLTaxonKey(XSDElementForceStringType):
    """The COL XR taxon key, which drives downloads and occurrence matching.

    Subclasses the string-forcing helper rather than XsdElement: COL keys are
    alphanumeric ("C5KM"), unlike the integer legacy backbone key.
    """

    def get_value(self, instance):
        return instance.species.gbif_col_taxon_key


class CustomXsdElementScientificName(XSDElementForceStringType):
    def get_value(self, instance):
        return instance.species.name


def _vernacular_name_xsd_class(code: str) -> type[XSDElementForceStringType]:
    """The XSD element reading the species' vernacular name in language `code`
    (its django-modeltranslation column)."""

    class CustomXsdElementVernacularName(XSDElementForceStringType):
        def get_value(self, instance):
            return getattr(instance.species, f"vernacular_name_{code}")

    return CustomXsdElementVernacularName


class CustomXsdElementBasisOfRecord(XSDElementForceStringType):
    def get_value(self, instance):
        return instance.basis_of_record.name


class CustomXsdElementDatasetName(XSDElementForceStringType):
    def get_value(self, instance):
        return instance.source_dataset.name


class CustomXsdElementDataSetGBIFKey(XSDElementForceStringType):
    def get_value(self, instance):
        return instance.source_dataset.gbif_dataset_key


def observation_wfs_fields() -> list:
    """The observation columns served by both WFS endpoints (public and per-alert feed).

    A function rather than a constant: gisserver binds each field() object to a
    single FeatureType and refuses to reuse it, and the feed builds a new
    FeatureType per request.
    """
    return [
        "location",
        "gbif_id",
        "stable_id",
        "species_id",
        field(
            "species_gbif_key",
            model_attribute="species",
            xsd_class=CustomXsdElementGBIFTaxonKey,
        ),
        field(
            "species_col_key",
            model_attribute="species",
            xsd_class=CustomXsdElementCOLTaxonKey,
        ),
        field(
            "species_scientific_name",
            model_attribute="species",
            xsd_class=CustomXsdElementScientificName,
        ),
        # One column per language in settings.LANGUAGES.
        *[
            field(
                f"species_vernacular_name_{code}",
                model_attribute="species",
                xsd_class=_vernacular_name_xsd_class(code),
            )
            for code, _name in settings.LANGUAGES
        ],
        field(
            "dataset_name",
            model_attribute="source_dataset",
            xsd_class=CustomXsdElementDatasetName,
        ),
        field(
            "dataset_gbif_key",
            model_attribute="source_dataset",
            xsd_class=CustomXsdElementDataSetGBIFKey,
        ),
        field("observation_date", model_attribute="date"),
        "individual_count",
        "locality",
        "municipality",
        field(
            "basis_of_record",
            model_attribute="basis_of_record",
            xsd_class=CustomXsdElementBasisOfRecord,
        ),
        "recorded_by",
        "coordinate_uncertainty_in_meters",
        "references",
        "verified",
    ]


class ObservationsWFSView(WFSView):
    def get_service_description(self, service: str) -> ServiceDescription:
        # Without this, django-gisserver advertises the service as "Unnamed" in
        # GetCapabilities. Derive the title from the deployment's SITE_NAME, with
        # a sensible fallback when it is not configured.
        site_name = settings.GBIF_ALERT.get("SITE_NAME") or "GBIF Alert"
        return ServiceDescription(
            title=f"{site_name} - observations",
            abstract=(
                "Species observations served as an OGC Web Feature Service (WFS), "
                "for use in desktop GIS such as QGIS. Powered by GBIF Alert."
            ),
            keywords=["observations", "biodiversity", "species", "GBIF"],
            provider_name=site_name,
            provider_site="https://github.com/riparias/gbif-alert",
        )

    feature_types = [
        FeatureType(Observation.objects.all(), fields=observation_wfs_fields()),
    ]


class CustomXsdElementViewed(XsdElement):
    """Whether the alert owner has viewed the observation.

    Reads the `viewed` annotation AlertFeedWFSView puts on its queryset (one
    EXISTS subquery for the whole response, rather than a lookup per row).
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.type = XsdTypes.boolean

    def get_value(self, instance):
        return instance.viewed


class AlertFeedWFSView(ObservationsWFSView):
    """Read-only WFS of a single alert's observations, at a secret per-alert URL.

    The feed token in the URL is the only credential, so GIS clients can use it
    as a plain URL. Serving the feed never changes the owner's seen/unseen
    status: a GIS client refreshing a layer must not clear their triage list.
    """

    def setup(self, request, *args, **kwargs):
        # Looked up here rather than in dispatch(): overriding dispatch() would
        # drop the @csrf_exempt that WFS POST requests rely on.
        super().setup(request, *args, **kwargs)
        self.alert = get_object_or_404(Alert, feed_token=kwargs["feed_token"])

    def get_service_description(self, service: str) -> ServiceDescription:
        description = super().get_service_description(service)
        description.title = f"{description.provider_name} - {self.alert.name}"
        return description

    def get_feature_types(self) -> list[FeatureType]:
        unseen_by_owner = ObservationUnseen.objects.filter(
            observation=OuterRef("pk"), user=self.alert.user
        )
        return [
            FeatureType(
                self.alert.observations().annotate(viewed=~Exists(unseen_by_owner)),
                fields=[
                    *observation_wfs_fields(),
                    # model_attribute only needs to resolve to a real field;
                    # the value comes from the annotation.
                    field(
                        "viewed", model_attribute="id", xsd_class=CustomXsdElementViewed
                    ),
                ],
            )
        ]
