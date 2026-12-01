import datetime
import json
from pathlib import Path
from unittest.mock import patch

import pytest
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.gis.geos import MultiPolygon, Point, Polygon
from django.core import mail
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from dashboard.api_v2_schemas import FiltersQuery
from dashboard.management.commands.import_observations import SkipReason
from dashboard.models import (
    Alert,
    ApiToken,
    Area,
    AreaPart,
    BasisOfRecord,
    DataImport,
    Dataset,
    Observation,
    ObservationComment,
    ObservationImage,
    ObservationUnseen,
    Species,
)
from dashboard.views.helpers import observations_for_filters
from page_fragments.models import NEWS_PAGE_IDENTIFIER, PageFragment

pytestmark = pytest.mark.django_db

# A minimal polygon - geometry is irrelevant for these tests.
SIMPLE_POLYGON = MultiPolygon(Polygon(((0, 0), (0, 1), (1, 1), (0, 0)), srid=4326))

SAMPLE_DATA_DIR = Path(__file__).parent.parent / "various" / "sample_data"


# ---------------------------------------------------------------------------
# ApiV2FilterListsTests fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def filter_lists_data():
    """Fixture for the filter-lists tests (species, datasets, areas, basis-of-record, data-imports)."""
    User = get_user_model()

    area_owner = User.objects.create_user(
        username="area_owner", password="12345", email="area_owner@example.com"
    )
    other_user = User.objects.create_user(
        username="other_user", password="12345", email="other_user@example.com"
    )

    species = Species.objects.create(
        name="Procambarus fallax",
        vernacular_name="marbled crayfish",
        gbif_taxon_key=8879526,
        # Real COL XR key for this taxon (COL treats it as Procambarus virginalis).
        gbif_col_taxon_key="7WLYV",
    )
    species_no_tags = Species.objects.create(
        name="Orconectes virilis",
        vernacular_name="",
        gbif_taxon_key=2227064,
    )
    species.tags.add("invasive", "crustacean")

    dataset = Dataset.objects.create(
        name="Test dataset",
        gbif_dataset_key="4fa7b334-ce0d-4e88-aaae-2e0c138d049e",
    )

    basis_of_record = BasisOfRecord.objects.create(name="HUMAN_OBSERVATION")

    di = DataImport.objects.create(
        start=datetime.datetime(2024, 3, 15, 10, 0, 0, tzinfo=datetime.timezone.utc),
        end=datetime.datetime(2024, 3, 15, 11, 0, 0, tzinfo=datetime.timezone.utc),
        completed=True,
    )

    public_area = Area.objects.create(name="Public area", mpoly=SIMPLE_POLYGON)
    user_area = Area.objects.create(
        name="User area", owner=area_owner, mpoly=SIMPLE_POLYGON
    )

    return {
        "area_owner": area_owner,
        "other_user": other_user,
        "species": species,
        "species_no_tags": species_no_tags,
        "dataset": dataset,
        "basis_of_record": basis_of_record,
        "di": di,
        "public_area": public_area,
        "user_area": user_area,
    }


# --- /api/v2/species/ ---


def _every_language(**names: str) -> dict[str, str]:
    """A per-language dict as the API returns it: one key per language in
    settings.LANGUAGES, "" where nothing is set."""
    return {code: names.get(code, "") for code, _name in settings.LANGUAGES}


def test_species_list_status(client):
    response = client.get(reverse("api-v2:species_list"))
    assert response.status_code == 200


def test_species_list_camel_case_keys(client, filter_lists_data):
    """Field renames must produce camelCase JSON keys."""
    species = filter_lists_data["species"]
    response = client.get(reverse("api-v2:species_list"))
    species_data = [s for s in response.json() if s["id"] == species.pk]
    assert len(species_data) == 1
    entry = species_data[0]

    assert entry["id"] == species.pk
    assert entry["scientificName"] == "Procambarus fallax"
    # N6: three flat vernacular fields. The fixture sets vernacular_name (active
    # locale = en in tests), so only the English column is populated.
    assert entry["vernacularNameEn"] == "marbled crayfish"
    assert entry["vernacularNameNl"] == ""
    assert entry["vernacularNameFr"] == ""
    assert "vernacularName" not in entry
    assert entry["gbifTaxonKey"] == 8879526
    assert entry["gbifColTaxonKey"] == "7WLYV"
    assert sorted(entry["tags"]) == sorted(["invasive", "crustacean"])


def test_species_list_returns_three_vernacular_languages(client):
    """SpeciesOut exposes vernacularNameEn/Nl/Fr instead of a locale-dependent field (N6)."""
    sp = Species.objects.create(
        name="Testus trilingua",
        gbif_taxon_key=42424242,
        vernacular_name_en="english name",
        vernacular_name_nl="nl naam",
        vernacular_name_fr="nom fr",
    )
    data = client.get(reverse("api-v2:species_list")).json()
    row = next(r for r in data if r["id"] == sp.pk)
    assert row["vernacularNameEn"] == "english name"
    assert row["vernacularNameNl"] == "nl naam"
    assert row["vernacularNameFr"] == "nom fr"
    assert "vernacularName" not in row


def test_species_list_returns_vernacular_names_for_every_language(client):
    """vernacularNames has one entry per language in settings.LANGUAGES, so a
    language added to the site (nb here) reaches API clients without a schema
    change. The flat En/Nl/Fr fields stay, deprecated, for existing clients."""
    sp = Species.objects.create(
        name="Testus multilingua",
        gbif_taxon_key=42424243,
        vernacular_name_en="english name",
        vernacular_name_nb="norsk navn",
    )
    data = client.get(reverse("api-v2:species_list")).json()
    row = next(r for r in data if r["id"] == sp.pk)
    assert row["vernacularNames"] == _every_language(en="english name", nb="norsk navn")
    assert row["vernacularNameEn"] == "english name"


def test_species_list_empty_tags(client, filter_lists_data):
    """A species with no tags returns an empty list, not null."""
    species_no_tags = filter_lists_data["species_no_tags"]
    response = client.get(reverse("api-v2:species_list"))
    entry = next(s for s in response.json() if s["id"] == species_no_tags.pk)
    assert entry["tags"] == []


def test_species_per_polygon_returns_species_with_count(client, observations_data):
    """POST /species/per-polygon/ returns species in the polygon with their count (N1)."""
    # A FeatureCollection with a box around the fixture observation at
    # (4.35, 50.85) in EPSG:4326 (same GeoJSON shape as POST /areas/).
    geojson = {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "properties": {},
                "geometry": {
                    "type": "Polygon",
                    "coordinates": [
                        [
                            [4.0, 50.5],
                            [5.0, 50.5],
                            [5.0, 51.0],
                            [4.0, 51.0],
                            [4.0, 50.5],
                        ]
                    ],
                },
            }
        ],
    }
    resp = client.post(
        "/api/v2/species/per-polygon/",
        data={"geojson": geojson},
        content_type="application/json",
    )
    assert resp.status_code == 200
    rows = resp.json()
    sp = next(r for r in rows if r["id"] == observations_data["species"].pk)
    assert sp["observationCountInPolygon"] == 1
    assert "vernacularNameEn" in sp  # 3-lang shape (PR6a)
    # The other species' observation has no location -> not in any polygon.
    assert all(r["id"] != observations_data["other_species"].pk for r in rows)


def test_species_per_polygon_invalid_geojson_returns_422(client):
    resp = client.post(
        "/api/v2/species/per-polygon/",
        data={"geojson": {"type": "Nonsense"}},
        content_type="application/json",
    )
    assert resp.status_code == 422


# --- POST /api/v2/species/ (create, superuser only) ---


@pytest.fixture()
def superuser():
    User = get_user_model()
    return User.objects.create_superuser("boss", "boss@example.com", "pw")


def test_species_create_as_superuser_session_returns_201(client, superuser):
    """A superuser can create a species; the response is the created SpeciesOut."""
    client.force_login(superuser)
    resp = client.post(
        "/api/v2/species/",
        data={"scientificName": "Vespa velutina", "gbifTaxonKey": 1311527},
        content_type="application/json",
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["scientificName"] == "Vespa velutina"
    assert body["gbifTaxonKey"] == 1311527
    created = Species.objects.get(gbif_taxon_key=1311527)
    assert created.name == "Vespa velutina"
    assert body["id"] == created.pk


def test_species_create_with_only_col_key_returns_201(client, superuser):
    """A COL-only species is creatable - the point of issue #380."""
    client.force_login(superuser)
    resp = client.post(
        "/api/v2/species/",
        data={"scientificName": "Newly described sp.", "gbifColTaxonKey": "C5KM"},
        content_type="application/json",
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["gbifTaxonKey"] is None
    assert body["gbifColTaxonKey"] == "C5KM"


def test_species_create_with_only_legacy_key_still_returns_201(client, superuser):
    """The pre-existing client contract is unchanged."""
    client.force_login(superuser)
    resp = client.post(
        "/api/v2/species/",
        data={"scientificName": "Legacy sp.", "gbifTaxonKey": 1234567},
        content_type="application/json",
    )
    assert resp.status_code == 201
    assert resp.json()["gbifTaxonKey"] == 1234567


def test_species_create_without_any_key_returns_422(client, superuser):
    """Neither key is the one genuinely broken state."""
    client.force_login(superuser)
    resp = client.post(
        "/api/v2/species/",
        data={"scientificName": "Keyless sp."},
        content_type="application/json",
    )
    assert resp.status_code == 422
    assert "__all__" in resp.json()["errors"]


def test_species_list_serialises_a_null_legacy_key(client, superuser):
    """GET /species/ must not choke on a COL-only species."""
    Species.objects.create(name="Newly described sp.", gbif_col_taxon_key="C5KM")
    client.force_login(superuser)
    resp = client.get("/api/v2/species/")
    assert resp.status_code == 200
    row = next(r for r in resp.json() if r["scientificName"] == "Newly described sp.")
    assert row["gbifTaxonKey"] is None


def test_species_create_as_superuser_via_token_returns_201(client, superuser):
    """A superuser's bearer token can also create a species."""
    _, raw = ApiToken.create_for(superuser, "script")
    resp = client.post(
        "/api/v2/species/",
        data={"scientificName": "Xenopus laevis", "gbifTaxonKey": 5217334},
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {raw}",
    )
    assert resp.status_code == 201
    assert Species.objects.filter(gbif_taxon_key=5217334).exists()


def test_species_create_accepts_optional_col_taxon_key(client, superuser):
    """gbifColTaxonKey is optional on create and, when given, is persisted and
    returned - so an operator scripting species creation can supply the COL key
    up front instead of waiting for the conversion command to fill it."""
    client.force_login(superuser)
    resp = client.post(
        "/api/v2/species/",
        data={
            "scientificName": "Callosciurus erythraeus",
            "gbifTaxonKey": 2437394,
            "gbifColTaxonKey": "PW5V",
        },
        content_type="application/json",
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["gbifTaxonKey"] == 2437394
    assert body["gbifColTaxonKey"] == "PW5V"
    created = Species.objects.get(gbif_taxon_key=2437394)
    assert created.gbif_col_taxon_key == "PW5V"


def test_species_create_without_col_taxon_key_leaves_it_null(client, superuser):
    """Omitting gbifColTaxonKey on create leaves it null.

    Why: the field must stay optional so the existing create contract is not
    broken, and a species added before the conversion command runs is simply
    picked up by it later (null = not yet resolved).
    """
    client.force_login(superuser)
    resp = client.post(
        "/api/v2/species/",
        data={"scientificName": "Callosciurus nigrovittatus", "gbifTaxonKey": 2437400},
        content_type="application/json",
    )
    assert resp.status_code == 201
    assert resp.json()["gbifColTaxonKey"] is None
    created = Species.objects.get(gbif_taxon_key=2437400)
    assert created.gbif_col_taxon_key is None


def test_species_create_full_parity_fields_are_stored(client, superuser):
    """All admin-parity fields are persisted; imageSourceType is derived MANUAL."""
    client.force_login(superuser)
    resp = client.post(
        "/api/v2/species/",
        data={
            "scientificName": "Lithobates catesbeianus",
            "gbifTaxonKey": 2427091,
            "vernacularNameEn": "American bullfrog",
            "vernacularNameFr": "ouaouaron",
            "vernacularNameNl": "brulkikker",
            "tags": ["invasive", "amphibian"],
            "imageUrl": "https://example.org/frog.jpg",
            "imageSourceUrl": "https://example.org/frog-page",
            "imageAttribution": "A. Photographer",
            "imageLicense": "CC BY 4.0",
        },
        content_type="application/json",
    )
    assert resp.status_code == 201
    sp = Species.objects.get(gbif_taxon_key=2427091)
    assert sp.vernacular_name_en == "American bullfrog"
    assert sp.vernacular_name_fr == "ouaouaron"
    assert sp.vernacular_name_nl == "brulkikker"
    assert sorted(t.name for t in sp.tags.all()) == ["amphibian", "invasive"]
    assert sp.image_url == "https://example.org/frog.jpg"
    assert sp.image_source_url == "https://example.org/frog-page"
    assert sp.image_attribution == "A. Photographer"
    assert sp.image_license == "CC BY 4.0"
    # Derived server-side, mirroring SpeciesAdmin.save_model.
    assert sp.image_source_type == Species.ImageSourceType.MANUAL


def test_species_create_accepts_vernacular_names_per_language(client, superuser):
    """vernacularNames sets the name in any site language, including those the
    deprecated flat fields never covered (nb), and wins over a flat field sent
    for the same language."""
    client.force_login(superuser)
    resp = client.post(
        "/api/v2/species/",
        data={
            "scientificName": "Lithobates catesbeianus",
            "gbifTaxonKey": 2427091,
            "vernacularNameEn": "bullfrog (flat field)",
            "vernacularNames": {"en": "American bullfrog", "nb": "oksefrosk"},
        },
        content_type="application/json",
    )
    assert resp.status_code == 201
    sp = Species.objects.get(gbif_taxon_key=2427091)
    assert sp.vernacular_name_en == "American bullfrog"
    assert sp.vernacular_name_nb == "oksefrosk"
    assert resp.json()["vernacularNames"]["nb"] == "oksefrosk"


def test_species_create_unknown_language_code_returns_422(client, superuser):
    """A vernacularNames key that is not a site language is refused rather than
    silently ignored, so a typo in a language code does not lose the name."""
    client.force_login(superuser)
    resp = client.post(
        "/api/v2/species/",
        data={
            "scientificName": "Lithobates catesbeianus",
            "gbifTaxonKey": 2427091,
            "vernacularNames": {"xx": "unknown"},
        },
        content_type="application/json",
    )
    assert resp.status_code == 422
    assert "xx" in resp.content.decode()
    assert not Species.objects.filter(gbif_taxon_key=2427091).exists()


def test_species_create_without_image_leaves_source_type_empty(client, superuser):
    """No imageUrl -> imageSourceType stays empty (not MANUAL)."""
    client.force_login(superuser)
    resp = client.post(
        "/api/v2/species/",
        data={"scientificName": "Corbicula fluminea", "gbifTaxonKey": 2287100},
        content_type="application/json",
    )
    assert resp.status_code == 201
    sp = Species.objects.get(gbif_taxon_key=2287100)
    assert sp.image_source_type == ""


def test_species_create_as_regular_user_returns_403(client, filter_lists_data):
    """An authenticated non-superuser cannot create a species."""
    client.force_login(filter_lists_data["other_user"])
    resp = client.post(
        "/api/v2/species/",
        data={"scientificName": "Nope species", "gbifTaxonKey": 99990001},
        content_type="application/json",
    )
    assert resp.status_code == 403
    assert not Species.objects.filter(gbif_taxon_key=99990001).exists()


def test_species_create_anonymous_returns_401(client):
    """An anonymous request cannot create a species."""
    resp = client.post(
        "/api/v2/species/",
        data={"scientificName": "Nope species", "gbifTaxonKey": 99990002},
        content_type="application/json",
    )
    assert resp.status_code == 401
    assert not Species.objects.filter(gbif_taxon_key=99990002).exists()


def test_species_create_duplicate_taxon_key_returns_422(client, superuser):
    """A gbifTaxonKey that already exists is rejected with a per-field error."""
    Species.objects.create(name="Existing", gbif_taxon_key=7654321)
    client.force_login(superuser)
    resp = client.post(
        "/api/v2/species/",
        data={"scientificName": "Duplicate", "gbifTaxonKey": 7654321},
        content_type="application/json",
    )
    assert resp.status_code == 422
    assert "gbifTaxonKey" in resp.json()["errors"]
    assert Species.objects.filter(gbif_taxon_key=7654321).count() == 1


def test_species_create_blank_scientific_name_returns_422(client, superuser):
    """A blank scientificName is rejected with a per-field error."""
    client.force_login(superuser)
    resp = client.post(
        "/api/v2/species/",
        data={"scientificName": "", "gbifTaxonKey": 88880001},
        content_type="application/json",
    )
    assert resp.status_code == 422
    assert "scientificName" in resp.json()["errors"]
    assert not Species.objects.filter(gbif_taxon_key=88880001).exists()


# --- PATCH /api/v2/species/{species_id}/ ---


@pytest.fixture()
def patchable_species():
    """A fully-populated species to patch, so "unchanged" is observable."""
    species = Species.objects.create(
        name="Elodea nuttallii",
        gbif_taxon_key=5329212,
        gbif_col_taxon_key="6PZKT",
        vernacular_name_en="Nuttall's waterweed",
        vernacular_name_fr="elodee de Nuttall",
        vernacular_name_nl="smalle waterpest",
        image_url="https://example.org/elodea.jpg",
        image_source_url="https://example.org/elodea-page",
        image_attribution="A. Photographer",
        image_license="CC BY 4.0",
        image_source_type=Species.ImageSourceType.WIKIPEDIA,
    )
    species.tags.add("invasive", "plant")
    return species


def test_species_patch_replaces_tags(client, superuser, patchable_species):
    """Sending tags replaces the whole set - the way an operator adds one."""
    client.force_login(superuser)
    resp = client.patch(
        f"/api/v2/species/{patchable_species.pk}/",
        data={"tags": ["invasive", "plant", "aquatic"]},
        content_type="application/json",
    )
    assert resp.status_code == 200
    assert sorted(resp.json()["tags"]) == ["aquatic", "invasive", "plant"]
    patchable_species.refresh_from_db()
    assert sorted(t.name for t in patchable_species.tags.all()) == [
        "aquatic",
        "invasive",
        "plant",
    ]


def test_species_patch_empty_tags_list_clears_tags(
    client, superuser, patchable_species
):
    """An empty list is a value, not an omission: it removes every tag."""
    client.force_login(superuser)
    resp = client.patch(
        f"/api/v2/species/{patchable_species.pk}/",
        data={"tags": []},
        content_type="application/json",
    )
    assert resp.status_code == 200
    assert resp.json()["tags"] == []
    assert patchable_species.tags.count() == 0


def test_species_patch_omitted_fields_are_unchanged(
    client, superuser, patchable_species
):
    """Only what is sent changes; everything else keeps its stored value."""
    client.force_login(superuser)
    resp = client.patch(
        f"/api/v2/species/{patchable_species.pk}/",
        data={"tags": ["aquatic"]},
        content_type="application/json",
    )
    assert resp.status_code == 200
    patchable_species.refresh_from_db()
    assert patchable_species.name == "Elodea nuttallii"
    assert patchable_species.gbif_taxon_key == 5329212
    assert patchable_species.gbif_col_taxon_key == "6PZKT"
    assert patchable_species.vernacular_name_en == "Nuttall's waterweed"
    assert patchable_species.image_url == "https://example.org/elodea.jpg"
    assert patchable_species.image_license == "CC BY 4.0"


def test_species_patch_updates_scalar_fields(client, superuser, patchable_species):
    """Every admin-parity field is writable through the patch."""
    client.force_login(superuser)
    resp = client.patch(
        f"/api/v2/species/{patchable_species.pk}/",
        data={
            "scientificName": "Elodea nuttallii (Planch.) H.St.John",
            "gbifTaxonKey": 5329299,
            "gbifColTaxonKey": "6PZKX",
            "vernacularNameEn": "western waterweed",
            "vernacularNameFr": "elodee a feuilles etroites",
            "vernacularNameNl": "smalle waterpest (nl)",
            "imageSourceUrl": "https://example.org/other-page",
            "imageAttribution": "B. Photographer",
            "imageLicense": "CC0",
        },
        content_type="application/json",
    )
    assert resp.status_code == 200
    patchable_species.refresh_from_db()
    assert patchable_species.name == "Elodea nuttallii (Planch.) H.St.John"
    assert patchable_species.gbif_taxon_key == 5329299
    assert patchable_species.gbif_col_taxon_key == "6PZKX"
    assert patchable_species.vernacular_name_en == "western waterweed"
    assert patchable_species.vernacular_name_fr == "elodee a feuilles etroites"
    assert patchable_species.vernacular_name_nl == "smalle waterpest (nl)"
    assert patchable_species.image_source_url == "https://example.org/other-page"
    assert patchable_species.image_attribution == "B. Photographer"
    assert patchable_species.image_license == "CC0"


def test_species_patch_vernacular_names_updates_only_given_languages(
    client, superuser, patchable_species
):
    """Only the languages present in vernacularNames change, and "" clears one:
    a client can add the Norwegian name without resending the others."""
    client.force_login(superuser)
    resp = client.patch(
        f"/api/v2/species/{patchable_species.pk}/",
        data={"vernacularNames": {"nb": "smal vasspest", "fr": ""}},
        content_type="application/json",
    )
    assert resp.status_code == 200
    patchable_species.refresh_from_db()
    assert patchable_species.vernacular_name_nb == "smal vasspest"
    assert patchable_species.vernacular_name_fr == ""
    assert patchable_species.vernacular_name_en == "Nuttall's waterweed"
    assert patchable_species.vernacular_name_nl == "smalle waterpest"


def test_species_patch_response_is_the_updated_species(
    client, superuser, patchable_species
):
    """The 200 body is the same SpeciesOut shape the list endpoint returns."""
    client.force_login(superuser)
    resp = client.patch(
        f"/api/v2/species/{patchable_species.pk}/",
        data={"vernacularNameEn": "renamed"},
        content_type="application/json",
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["id"] == patchable_species.pk
    assert body["scientificName"] == "Elodea nuttallii"
    assert body["vernacularNameEn"] == "renamed"
    assert body["gbifColTaxonKey"] == "6PZKT"


def test_species_patch_via_token(client, superuser, patchable_species):
    """A superuser's bearer token can patch too - this is a scripting endpoint."""
    _, raw = ApiToken.create_for(superuser, "script")
    resp = client.patch(
        f"/api/v2/species/{patchable_species.pk}/",
        data={"tags": ["scripted"]},
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {raw}",
    )
    assert resp.status_code == 200
    assert [t.name for t in patchable_species.tags.all()] == ["scripted"]


def test_species_patch_as_regular_user_returns_403(
    client, filter_lists_data, patchable_species
):
    """An authenticated non-superuser cannot patch a species."""
    client.force_login(filter_lists_data["other_user"])
    resp = client.patch(
        f"/api/v2/species/{patchable_species.pk}/",
        data={"tags": ["nope"]},
        content_type="application/json",
    )
    assert resp.status_code == 403
    assert patchable_species.tags.count() == 2


def test_species_patch_anonymous_returns_401(client, patchable_species):
    """An anonymous request cannot patch a species."""
    resp = client.patch(
        f"/api/v2/species/{patchable_species.pk}/",
        data={"tags": ["nope"]},
        content_type="application/json",
    )
    assert resp.status_code == 401
    assert patchable_species.tags.count() == 2


def test_species_patch_unknown_id_returns_404(client, superuser):
    """Patching a species that does not exist is a 404."""
    client.force_login(superuser)
    resp = client.patch(
        "/api/v2/species/999999/",
        data={"tags": ["nope"]},
        content_type="application/json",
    )
    assert resp.status_code == 404


def test_species_patch_duplicate_taxon_key_returns_422(
    client, superuser, patchable_species
):
    """Moving onto another species' gbifTaxonKey is a per-field validation error."""
    Species.objects.create(name="Occupied", gbif_taxon_key=7654321)
    client.force_login(superuser)
    resp = client.patch(
        f"/api/v2/species/{patchable_species.pk}/",
        data={"gbifTaxonKey": 7654321},
        content_type="application/json",
    )
    assert resp.status_code == 422
    assert "gbifTaxonKey" in resp.json()["errors"]
    patchable_species.refresh_from_db()
    assert patchable_species.gbif_taxon_key == 5329212


def test_species_patch_blank_scientific_name_returns_422(
    client, superuser, patchable_species
):
    """A blank scientificName is rejected, as it is on create."""
    client.force_login(superuser)
    resp = client.patch(
        f"/api/v2/species/{patchable_species.pk}/",
        data={"scientificName": ""},
        content_type="application/json",
    )
    assert resp.status_code == 422
    assert "scientificName" in resp.json()["errors"]
    patchable_species.refresh_from_db()
    assert patchable_species.name == "Elodea nuttallii"


def test_species_patch_clearing_the_only_taxon_key_returns_422(client, superuser):
    """A species must keep at least one taxon key, so clearing the last one fails."""
    species = Species.objects.create(name="COL only sp.", gbif_col_taxon_key="C5KM")
    client.force_login(superuser)
    resp = client.patch(
        f"/api/v2/species/{species.pk}/",
        data={"gbifColTaxonKey": ""},
        content_type="application/json",
    )
    assert resp.status_code == 422
    assert "__all__" in resp.json()["errors"]
    species.refresh_from_db()
    assert species.gbif_col_taxon_key == "C5KM"


def test_species_patch_new_image_url_sets_source_type_manual(
    client, superuser, patchable_species
):
    """A hand-edited image URL becomes MANUAL, so auto-populate leaves it alone."""
    client.force_login(superuser)
    resp = client.patch(
        f"/api/v2/species/{patchable_species.pk}/",
        data={"imageUrl": "https://example.org/hand-picked.jpg"},
        content_type="application/json",
    )
    assert resp.status_code == 200
    patchable_species.refresh_from_db()
    assert patchable_species.image_url == "https://example.org/hand-picked.jpg"
    assert patchable_species.image_source_type == Species.ImageSourceType.MANUAL


def test_species_patch_unchanged_image_url_keeps_source_type(
    client, superuser, patchable_species
):
    """Re-sending the stored URL is not an edit, so provenance is untouched.

    Why: a client doing a read-modify-write round-trip would otherwise flip
    every auto-populated image to MANUAL just by echoing it back.
    """
    client.force_login(superuser)
    resp = client.patch(
        f"/api/v2/species/{patchable_species.pk}/",
        data={
            "imageUrl": "https://example.org/elodea.jpg",
            "imageAttribution": "Corrected credit",
        },
        content_type="application/json",
    )
    assert resp.status_code == 200
    patchable_species.refresh_from_db()
    assert patchable_species.image_source_type == Species.ImageSourceType.WIKIPEDIA


def test_species_patch_clearing_image_url_resets_source_type(
    client, superuser, patchable_species
):
    """Clearing the URL clears provenance with it."""
    client.force_login(superuser)
    resp = client.patch(
        f"/api/v2/species/{patchable_species.pk}/",
        data={"imageUrl": ""},
        content_type="application/json",
    )
    assert resp.status_code == 200
    patchable_species.refresh_from_db()
    assert patchable_species.image_url == ""
    assert patchable_species.image_source_type == ""


# --- /api/v2/datasets/ ---


def test_datasets_list_status(client):
    response = client.get(reverse("api-v2:datasets_list"))
    assert response.status_code == 200


def test_datasets_list_gbif_key_resolver(client, filter_lists_data):
    """gbifDatasetKey must be taken from Dataset.gbif_dataset_key, not a non-existent field."""
    dataset = filter_lists_data["dataset"]
    response = client.get(reverse("api-v2:datasets_list"))
    entry = next(d for d in response.json() if d["id"] == dataset.pk)

    assert entry["gbifDatasetKey"] == "4fa7b334-ce0d-4e88-aaae-2e0c138d049e"
    assert entry["name"] == "Test dataset"


# --- /api/v2/areas/ ---


def test_areas_list_anonymous_sees_only_public(client, filter_lists_data):
    public_area = filter_lists_data["public_area"]
    user_area = filter_lists_data["user_area"]
    response = client.get(reverse("api-v2:areas_list"))
    assert response.status_code == 200
    ids = [a["id"] for a in response.json()]
    assert public_area.pk in ids
    assert user_area.pk not in ids


def test_areas_list_owner_sees_own_and_public(client, filter_lists_data):
    public_area = filter_lists_data["public_area"]
    user_area = filter_lists_data["user_area"]
    client.login(username="area_owner", password="12345")
    response = client.get(reverse("api-v2:areas_list"))
    ids = [a["id"] for a in response.json()]
    assert public_area.pk in ids
    assert user_area.pk in ids


def test_areas_list_other_user_sees_only_public(client, filter_lists_data):
    public_area = filter_lists_data["public_area"]
    user_area = filter_lists_data["user_area"]
    client.login(username="other_user", password="12345")
    response = client.get(reverse("api-v2:areas_list"))
    ids = [a["id"] for a in response.json()]
    assert public_area.pk in ids
    assert user_area.pk not in ids


def test_areas_list_is_user_specific_field(client, filter_lists_data):
    """isUserSpecific must reflect area ownership correctly."""
    public_area = filter_lists_data["public_area"]
    user_area = filter_lists_data["user_area"]
    client.login(username="area_owner", password="12345")
    response = client.get(reverse("api-v2:areas_list"))
    by_id = {a["id"]: a for a in response.json()}
    assert not by_id[public_area.pk]["isUserSpecific"]
    assert by_id[user_area.pk]["isUserSpecific"]


# --- /api/v2/basis-of-record/ ---


def test_basis_of_record_list_status(client):
    response = client.get(reverse("api-v2:basis_of_record_list"))
    assert response.status_code == 200


def test_basis_of_record_list_fields(client, filter_lists_data):
    basis_of_record = filter_lists_data["basis_of_record"]
    response = client.get(reverse("api-v2:basis_of_record_list"))
    entry = next(b for b in response.json() if b["id"] == basis_of_record.pk)
    assert entry["name"] == "HUMAN_OBSERVATION"


# --- /api/v2/data-imports/ ---


def test_data_imports_list_status(client):
    response = client.get(reverse("api-v2:data_imports_list"))
    assert response.status_code == 200


def test_data_imports_list_computed_name(client, filter_lists_data):
    """name is computed as 'Data import #N', not a model field."""
    di = filter_lists_data["di"]
    response = client.get(reverse("api-v2:data_imports_list"))
    entry = next(d for d in response.json() if d["id"] == di.pk)
    assert entry["name"] == f"Data import #{di.pk}"


def test_data_imports_list_start_timestamp(client, filter_lists_data):
    """startedAt is present and formatted as an ISO datetime string."""
    di = filter_lists_data["di"]
    response = client.get(reverse("api-v2:data_imports_list"))
    entry = next(d for d in response.json() if d["id"] == di.pk)
    assert entry["startedAt"] == "2024-03-15T10:00:00Z"


def test_data_imports_list_does_not_load_skipped_observations(
    client, filter_lists_data
):
    """The list returns every import ever made, so the per-row skip details
    (tens of KB each) must stay out of its query."""
    with CaptureQueriesContext(connection) as ctx:
        client.get(reverse("api-v2:data_imports_list"))
    assert not any('"skipped_observations"' in q["sql"] for q in ctx.captured_queries)


# --- /api/v2/data-imports/{id}/skipped-observations/ ---


def _skipped_observations_url(data_import_id: int) -> str:
    return reverse(
        "api-v2:data_import_skipped_observations",
        kwargs={"data_import_id": data_import_id},
    )


def test_data_import_skipped_observations_most_common_reason_first(
    client, filter_lists_data
):
    di = filter_lists_data["di"]
    di.skipped_observations = {
        "missing_year": [4],
        "occurrence_status_not_present": [7, 8],
    }
    di.save()

    response = client.get(_skipped_observations_url(di.pk))

    assert response.status_code == 200
    assert response.json() == [
        {"reason": "occurrence_status_not_present", "gbifIds": [7, 8]},
        {"reason": "missing_year", "gbifIds": [4]},
    ]


def test_data_import_skipped_observations_not_recorded_is_null(
    client, filter_lists_data
):
    """Imports from before the details were recorded answer null, so the page
    can tell them apart from an import that skipped nothing ([])."""
    di = filter_lists_data["di"]  # skipped_observations left at None

    response = client.get(_skipped_observations_url(di.pk))

    assert response.status_code == 200
    assert response.json() is None


def test_data_import_skipped_observations_unknown_import_404(client):
    response = client.get(_skipped_observations_url(999999))
    assert response.status_code == 404


def test_skip_reasons_are_documented_as_an_enum(client):
    """/api/v2/docs lists every reason the import can store. Also the guard
    that keeps SkipReasonCode in sync with SkipReason: an undeclared reason
    would otherwise fail response validation in production."""
    schema = client.get("/api/v2/openapi.json").json()
    props = schema["components"]["schemas"]["SkippedReasonOut"]["properties"]
    assert set(props["reason"]["enum"]) == set(SkipReason)


# ---------------------------------------------------------------------------
# ApiV2ObservationsTests fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def observations_data():
    """Fixture for the observations list tests."""
    User = get_user_model()
    user = User.objects.create_user(
        username="obs_user", password="12345", email="obs_user@example.com"
    )

    species = Species.objects.create(
        name="Procambarus fallax",
        vernacular_name="marbled crayfish",
        gbif_taxon_key=8879526,
    )
    other_species = Species.objects.create(
        name="Vespa velutina",
        vernacular_name="Asian hornet",
        gbif_taxon_key=1311477,
    )
    dataset = Dataset.objects.create(
        name="Test dataset",
        gbif_dataset_key="4fa7b334-ce0d-4e88-aaae-2e0c138d049e",
    )
    basis_of_record = BasisOfRecord.objects.create(name="HUMAN_OBSERVATION")
    di = DataImport.objects.create(
        start=datetime.datetime(2024, 3, 15, 10, 0, 0, tzinfo=datetime.timezone.utc)
    )

    obs = Observation.objects.create(
        gbif_id="123",
        occurrence_id="occ:123",
        species=species,
        source_dataset=dataset,
        date=datetime.date(2024, 3, 10),
        data_import=di,
        initial_data_import=di,
        basis_of_record=basis_of_record,
        location=Point(4.35, 50.85, srid=4326),
    )
    obs_other_species = Observation.objects.create(
        gbif_id="456",
        occurrence_id="occ:456",
        species=other_species,
        source_dataset=dataset,
        date=datetime.date(2024, 3, 9),
        data_import=di,
        initial_data_import=di,
        basis_of_record=basis_of_record,
    )

    return {
        "user": user,
        "species": species,
        "other_species": other_species,
        "dataset": dataset,
        "basis_of_record": basis_of_record,
        "di": di,
        "obs": obs,
        "obs_other_species": obs_other_species,
    }


# --- Basic HTTP / shape ---


def test_observations_list_status(client):
    response = client.get(reverse("api-v2:observations_list"))
    assert response.status_code == 200


def test_observations_list_response_shape(client, observations_data):
    """Response must have 'count', 'speciesCount', 'datasetsCount', and 'items' at the top level."""
    response = client.get(reverse("api-v2:observations_list"))
    data = response.json()
    assert "count" in data
    assert "speciesCount" in data
    assert "datasetsCount" in data
    assert "items" in data
    assert isinstance(data["count"], int)
    assert isinstance(data["speciesCount"], int)
    assert isinstance(data["datasetsCount"], int)
    assert isinstance(data["items"], list)


def test_species_count_reflects_distinct_species(client, observations_data):
    """speciesCount must equal the number of distinct species in the result set."""
    response = client.get(reverse("api-v2:observations_list"))
    data = response.json()
    assert data["speciesCount"] == 2
    assert data["datasetsCount"] == 1


def test_species_count_respects_filters(client, observations_data):
    """speciesCount must drop when a species filter reduces the result set."""
    species = observations_data["species"]
    response = client.get(
        reverse("api-v2:observations_list"), {"speciesIds": species.pk}
    )
    data = response.json()
    assert data["speciesCount"] == 1
    assert data["datasetsCount"] == 1


def test_counts_are_zero_when_no_results(client, observations_data):
    """speciesCount and datasetsCount must both be 0 when the filter matches nothing."""
    response = client.get(reverse("api-v2:observations_list"), {"speciesIds": 999999})
    data = response.json()
    assert data["count"] == 0
    assert data["speciesCount"] == 0
    assert data["datasetsCount"] == 0


# --- Compact id-list spelling (dashboard.id_lists) ---


def test_compact_range_matches_repeated_params(client, observations_data):
    """`?speciesIds=<a>-<b>` selects the same set as one param per id."""
    species = observations_data["species"]
    other = observations_data["other_species"]
    low, high = sorted([species.pk, other.pk])

    repeated = client.get(
        reverse("api-v2:observations_list"), {"speciesIds": [species.pk, other.pk]}
    ).json()
    compact = client.get(
        reverse("api-v2:observations_list"), {"speciesIds": f"{low}-{high}"}
    ).json()

    assert compact["count"] == repeated["count"]
    assert compact["speciesCount"] == repeated["speciesCount"] == 2


def test_compact_comma_list_filters(client, observations_data):
    """A comma-separated list is equivalent to repeating the parameter."""
    species = observations_data["species"]
    response = client.get(
        reverse("api-v2:observations_list"), {"speciesIds": f"{species.pk},999999"}
    )
    assert response.json()["speciesCount"] == 1


def test_malformed_id_list_is_rejected(client, observations_data):
    response = client.get(
        reverse("api-v2:observations_list"), {"speciesIds": "not-an-id"}
    )
    assert response.status_code == 422


def test_oversized_range_is_rejected(client, observations_data):
    """A range wide enough to exhaust memory is refused, not expanded."""
    response = client.get(
        reverse("api-v2:observations_list"), {"speciesIds": "1-999999"}
    )
    assert response.status_code == 422


def test_observations_list_camel_case_keys(client, observations_data):
    """All expected camelCase keys must be present in each item."""
    obs = observations_data["obs"]
    response = client.get(reverse("api-v2:observations_list"))
    item = next(i for i in response.json()["items"] if i["id"] == obs.pk)
    for key in (
        "id",
        "stableId",
        "gbifId",
        "lat",
        "lon",
        "scientificName",
        "vernacularNameEn",
        "vernacularNameNl",
        "vernacularNameFr",
        "datasetName",
        "date",
        "municipality",
        "verified",
        "identificationVerificationStatus",
        "basisOfRecordId",
        "basisOfRecordName",
    ):
        assert key in item, f"Missing key: {key}"


def test_observations_list_new_fields(client, observations_data):
    """municipality, verified, and identificationVerificationStatus must be present with correct values."""
    obs = observations_data["obs"]
    response = client.get(reverse("api-v2:observations_list"))
    item = next(i for i in response.json()["items"] if i["id"] == obs.pk)
    assert item["municipality"] == ""
    assert item["verified"] is False
    assert item["identificationVerificationStatus"] == ""
    # basis-of-record is exposed as both an id (joins to /basis-of-record/) and a
    # denormalized name, consistent with datasetName.
    assert item["basisOfRecordId"] == observations_data["basis_of_record"].pk
    assert item["basisOfRecordName"] == observations_data["basis_of_record"].name
    assert "basisOfRecord" not in item


def test_observation_detail_basis_of_record_id_and_name(
    client, observation_detail_data
):
    """ObservationDetailOut returns both basisOfRecordId and basisOfRecordName."""
    obs = observation_detail_data["obs"]
    bor = observation_detail_data["basis_of_record"]
    data = client.get(f"/api/v2/observations/{obs.stable_id}/").json()
    assert data["basisOfRecordId"] == bor.pk
    assert data["basisOfRecordName"] == bor.name
    assert "basisOfRecord" not in data


def test_observations_list_field_values(client, observations_data):
    """Field values must match the observation data."""
    obs = observations_data["obs"]
    response = client.get(reverse("api-v2:observations_list"))
    item = next(i for i in response.json()["items"] if i["id"] == obs.pk)
    assert item["scientificName"] == "Procambarus fallax"
    assert item["vernacularNameEn"] == "marbled crayfish"
    assert item["datasetName"] == "Test dataset"
    assert item["date"] == "2024-03-10"
    assert item["gbifId"] == "123"
    # lat/lon are present (location was set)
    assert item["lat"] is not None
    assert item["lon"] is not None


def test_observations_list_null_location(client, observations_data):
    """An observation without a location must return null lat and lon."""
    obs_other_species = observations_data["obs_other_species"]
    response = client.get(reverse("api-v2:observations_list"))
    item = next(i for i in response.json()["items"] if i["id"] == obs_other_species.pk)
    assert item["lat"] is None
    assert item["lon"] is None


# --- viewedByCurrentUser ---


def test_seen_by_current_user_is_null_for_anonymous(client, observations_data):
    """Anonymous users get null for viewedByCurrentUser."""
    obs = observations_data["obs"]
    response = client.get(reverse("api-v2:observations_list"))
    item = next(i for i in response.json()["items"] if i["id"] == obs.pk)
    assert item["viewedByCurrentUser"] is None


def test_seen_by_current_user_true_when_no_unseen_record(client, observations_data):
    """Observation with no ObservationUnseen entry is considered seen."""
    obs = observations_data["obs"]
    client.login(username="obs_user", password="12345")
    response = client.get(reverse("api-v2:observations_list"))
    item = next(i for i in response.json()["items"] if i["id"] == obs.pk)
    assert item["viewedByCurrentUser"]


def test_seen_by_current_user_false_when_unseen_record_exists(
    client, observations_data
):
    """Observation with an ObservationUnseen entry is considered unseen."""
    obs = observations_data["obs"]
    user = observations_data["user"]
    ObservationUnseen.objects.create(observation=obs, user=user)
    client.login(username="obs_user", password="12345")
    response = client.get(reverse("api-v2:observations_list"))
    item = next(i for i in response.json()["items"] if i["id"] == obs.pk)
    assert not item["viewedByCurrentUser"]


def test_status_filter_uses_viewed_vocabulary(client, observations_data):
    """The status filter accepts viewed/notViewed (mapped to internal seen/unseen)."""
    obs = observations_data["obs"]
    user = observations_data["user"]
    ObservationUnseen.objects.create(
        observation=obs, user=user
    )  # obs is now "not viewed"
    client.login(username="obs_user", password="12345")
    url = reverse("api-v2:observations_list")

    not_viewed = {
        i["id"] for i in client.get(url, {"status": "notViewed"}).json()["items"]
    }
    assert obs.pk in not_viewed

    viewed = {i["id"] for i in client.get(url, {"status": "viewed"}).json()["items"]}
    assert obs.pk not in viewed


def test_status_filter_ignores_other_users_unseen_records(client, observations_data):
    """The status filter must only look at the *current* user's unseen records.

    Guards the shape of the underlying query: the filter has to be anchored on
    user_id, not merely on "an unseen row exists for this observation". An
    observation another user has not seen is still "viewed" for us.
    """
    obs = observations_data["obs"]
    User = get_user_model()
    other_user = User.objects.create_user(
        username="someone_else", password="12345", email="someone_else@example.com"
    )
    # Only the *other* user has this observation flagged as unseen.
    ObservationUnseen.objects.create(observation=obs, user=other_user)

    client.login(username="obs_user", password="12345")
    url = reverse("api-v2:observations_list")

    not_viewed = {
        i["id"] for i in client.get(url, {"status": "notViewed"}).json()["items"]
    }
    assert obs.pk not in not_viewed

    viewed = {i["id"] for i in client.get(url, {"status": "viewed"}).json()["items"]}
    assert obs.pk in viewed


def test_status_filter_scopes_seen_and_unseen_per_user(client, observations_data):
    """Two users, two different unseen sets: each must get their own answer."""
    obs = observations_data["obs"]
    obs_other = observations_data["obs_other_species"]
    user = observations_data["user"]
    User = get_user_model()
    other_user = User.objects.create_user(
        username="someone_else", password="12345", email="someone_else@example.com"
    )
    ObservationUnseen.objects.create(observation=obs, user=user)
    ObservationUnseen.objects.create(observation=obs_other, user=other_user)

    url = reverse("api-v2:observations_list")

    client.login(username="obs_user", password="12345")
    assert {
        i["id"] for i in client.get(url, {"status": "notViewed"}).json()["items"]
    } == {obs.pk}
    assert {i["id"] for i in client.get(url, {"status": "viewed"}).json()["items"]} == {
        obs_other.pk
    }

    client.login(username="someone_else", password="12345")
    assert {
        i["id"] for i in client.get(url, {"status": "notViewed"}).json()["items"]
    } == {obs_other.pk}
    assert {i["id"] for i in client.get(url, {"status": "viewed"}).json()["items"]} == {
        obs.pk
    }


def test_invalid_enum_filter_values_are_rejected(client, observations_data):
    """Closed-choice filters are now Literal-typed, so junk values are rejected."""
    url = reverse("api-v2:observations_list")
    assert client.get(url, {"status": "bogus"}).status_code == 422
    assert client.get(url, {"verifiedFilter": "bogus"}).status_code == 422
    # A valid value still works.
    assert client.get(url, {"verifiedFilter": "verified"}).status_code == 200


# --- Pagination ---


def test_pagination_count_reflects_total(client, observations_data):
    """count must reflect total matching observations, not just current page."""
    response = client.get(reverse("api-v2:observations_list"))
    assert response.json()["count"] == 2


def test_pagination_page_size_respected(client, observations_data):
    """pageSize=1 must return exactly 1 item."""
    response = client.get(
        reverse("api-v2:observations_list"), {"pageSize": 1, "page": 1}
    )
    data = response.json()
    assert len(data["items"]) == 1
    assert data["count"] == 2


def test_pagination_second_page(client, observations_data):
    """Page 2 with pageSize=1 returns the second observation."""
    response_p1 = client.get(
        reverse("api-v2:observations_list"), {"pageSize": 1, "page": 1}
    )
    response_p2 = client.get(
        reverse("api-v2:observations_list"), {"pageSize": 1, "page": 2}
    )
    id_p1 = response_p1.json()["items"][0]["id"]
    id_p2 = response_p2.json()["items"][0]["id"]
    assert id_p1 != id_p2


def test_pagination_metadata(client, observations_data):
    """The response echoes page/pageSize/totalPages and has-next/previous flags."""
    # 2 observations, pageSize 1 -> 2 pages.
    p1 = client.get(
        reverse("api-v2:observations_list"), {"pageSize": 1, "page": 1}
    ).json()
    assert (p1["page"], p1["pageSize"], p1["totalPages"]) == (1, 1, 2)
    assert p1["hasNextPage"] is True
    assert p1["hasPreviousPage"] is False

    p2 = client.get(
        reverse("api-v2:observations_list"), {"pageSize": 1, "page": 2}
    ).json()
    assert (p2["page"], p2["totalPages"]) == (2, 2)
    assert p2["hasNextPage"] is False
    assert p2["hasPreviousPage"] is True


def test_pagination_metadata_no_results(client, observations_data):
    """With no matches, totalPages is 0 and there is no next page."""
    data = client.get(
        reverse("api-v2:observations_list"), {"speciesIds": 999999}
    ).json()
    assert data["count"] == 0
    assert data["totalPages"] == 0
    assert data["hasNextPage"] is False


def test_page_size_over_max_returns_400(client, observations_data):
    resp = client.get(reverse("api-v2:observations_list"), {"pageSize": 101})
    assert resp.status_code == 400
    assert "pageSize" in resp.json()["detail"]


def test_page_size_below_one_returns_400(client, observations_data):
    resp = client.get(reverse("api-v2:observations_list"), {"pageSize": 0})
    assert resp.status_code == 400


def test_page_below_one_returns_400(client, observations_data):
    resp = client.get(reverse("api-v2:observations_list"), {"page": 0})
    assert resp.status_code == 400


def test_page_size_at_max_is_accepted(client, observations_data):
    """The boundary value 100 is still valid (no off-by-one)."""
    resp = client.get(reverse("api-v2:observations_list"), {"pageSize": 100})
    assert resp.status_code == 200


def test_observations_counter_matches_list_count(client, observations_data):
    """GET /observations/counter/ returns the same count as the full list (M7)."""
    total = client.get(reverse("api-v2:observations_list")).json()["count"]
    resp = client.get("/api/v2/observations/counter/")
    assert resp.status_code == 200
    assert resp.json() == {"count": total}


def test_observations_counter_respects_filters(client, observations_data):
    sp = observations_data["species"]
    resp = client.get("/api/v2/observations/counter/", {"speciesIds": sp.pk})
    assert resp.status_code == 200
    assert resp.json()["count"] == 1


def test_counter_route_not_shadowed_by_detail(client, observations_data):
    """/observations/counter/ resolves to the counter, not observation_detail('counter')."""
    resp = client.get("/api/v2/observations/counter/")
    assert resp.status_code == 200
    assert "count" in resp.json()


# --- Filter wiring ---


def test_species_filter(client, observations_data):
    """speciesIds filter must restrict results to matching observations."""
    species = observations_data["species"]
    obs = observations_data["obs"]
    response = client.get(
        reverse("api-v2:observations_list"), {"speciesIds": species.pk}
    )
    data = response.json()
    assert data["count"] == 1
    assert data["items"][0]["id"] == obs.pk


def test_gbif_id_type_split_is_documented(client):
    """The OpenAPI schema explains the gbifTaxonKey(int)/gbifId(str) split (N9)."""
    schema = client.get("/api/v2/openapi.json").json()
    props = schema["components"]["schemas"]
    assert "intrinsic" in props["ObservationOut"]["properties"]["gbifId"]["description"]
    assert (
        "intrinsic" in props["SpeciesOut"]["properties"]["gbifTaxonKey"]["description"]
    )
    # gbifTaxonKey is integer-or-null (nullable since a COL-only species has
    # none); gbifId stays a plain string.
    assert {"type": "integer"} in props["SpeciesOut"]["properties"]["gbifTaxonKey"][
        "anyOf"
    ]
    assert props["ObservationOut"]["properties"]["gbifId"]["type"] == "string"


def test_observations_filter_by_dataset_ids(client, observations_data):
    """The v2 observations list filters on the renamed `datasetIds` query param."""
    dataset = observations_data["dataset"]
    # Both observations belong to this single dataset.
    matching = client.get(
        reverse("api-v2:observations_list"), {"datasetIds": dataset.pk}
    )
    assert matching.json()["count"] == 2
    # A non-existent dataset id matches nothing.
    none = client.get(reverse("api-v2:observations_list"), {"datasetIds": 999999})
    assert none.json()["count"] == 0


def test_observations_old_datasets_ids_param_is_ignored(client, observations_data):
    """The old misspelled `datasetsIds` param no longer filters (Ninja drops unknown params)."""
    all_count = client.get(reverse("api-v2:observations_list")).json()["count"]
    # The old name is unknown after the rename -> silently ignored, so the count
    # is unchanged rather than filtered down to a single dataset.
    resp = client.get(reverse("api-v2:observations_list"), {"datasetsIds": 999999})
    assert resp.json()["count"] == all_count


# ---------------------------------------------------------------------------
# ApiV2HistogramTests fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def histogram_data():
    """Fixture for the histogram endpoint tests."""
    species = Species.objects.create(name="Procambarus fallax", gbif_taxon_key=8879526)
    other_species = Species.objects.create(
        name="Vespa velutina", gbif_taxon_key=1311477
    )
    dataset = Dataset.objects.create(
        name="Test dataset",
        gbif_dataset_key="4fa7b334-ce0d-4e88-aaae-2e0c138d049e",
    )
    basis_of_record = BasisOfRecord.objects.create(name="HUMAN_OBSERVATION")
    di = DataImport.objects.create(
        start=datetime.datetime(2024, 1, 1, tzinfo=datetime.timezone.utc)
    )
    # Two observations in different months
    obs_jan = Observation.objects.create(
        gbif_id="h1",
        occurrence_id="occ:h1",
        species=species,
        source_dataset=dataset,
        date=datetime.date(2024, 1, 15),
        data_import=di,
        initial_data_import=di,
        basis_of_record=basis_of_record,
    )
    obs_mar = Observation.objects.create(
        gbif_id="h2",
        occurrence_id="occ:h2",
        species=species,
        source_dataset=dataset,
        date=datetime.date(2024, 3, 10),
        data_import=di,
        initial_data_import=di,
        basis_of_record=basis_of_record,
    )
    obs_other_species = Observation.objects.create(
        gbif_id="h3",
        occurrence_id="occ:h3",
        species=other_species,
        source_dataset=dataset,
        date=datetime.date(2024, 2, 5),
        data_import=di,
        initial_data_import=di,
        basis_of_record=basis_of_record,
    )

    return {
        "species": species,
        "other_species": other_species,
        "dataset": dataset,
        "basis_of_record": basis_of_record,
        "di": di,
        "obs_jan": obs_jan,
        "obs_mar": obs_mar,
        "obs_other_species": obs_other_species,
    }


def test_histogram_status(client):
    response = client.get(reverse("api-v2:observations_histogram"))
    assert response.status_code == 200


def test_histogram_response_is_list(client):
    response = client.get(reverse("api-v2:observations_histogram"))
    assert isinstance(response.json(), list)


def test_histogram_entry_shape(client, histogram_data):
    """Each entry must have year, month, count keys."""
    response = client.get(reverse("api-v2:observations_histogram"))
    for entry in response.json():
        assert "year" in entry
        assert "month" in entry
        assert "count" in entry


def test_histogram_chronological_order(client, histogram_data):
    """Entries must be in ascending chronological order."""
    response = client.get(reverse("api-v2:observations_histogram"))
    entries = response.json()
    dates = [(e["year"], e["month"]) for e in entries]
    assert dates == sorted(dates)


def test_histogram_counts_by_month(client, histogram_data):
    """Each month must report the correct observation count."""
    response = client.get(reverse("api-v2:observations_histogram"))
    by_month = {(e["year"], e["month"]): e["count"] for e in response.json()}
    assert by_month[(2024, 1)] == 1
    assert by_month[(2024, 2)] == 1
    assert by_month[(2024, 3)] == 1


def test_histogram_respects_date_filters(client, histogram_data):
    """startDate/endDate params must restrict which observations are counted."""
    # Exclude January by starting from February
    response = client.get(
        reverse("api-v2:observations_histogram"),
        {"startDate": "2024-02-01", "endDate": "2024-12-31"},
    )
    by_month = {(e["year"], e["month"]): e["count"] for e in response.json()}
    assert (2024, 1) not in by_month
    assert (2024, 2) in by_month
    assert by_month[(2024, 2)] == 1


def test_histogram_species_filter(client, histogram_data):
    """speciesIds filter must restrict which observations are counted."""
    species = histogram_data["species"]
    response = client.get(
        reverse("api-v2:observations_histogram"),
        {"speciesIds": species.pk},
    )
    by_month = {(e["year"], e["month"]): e["count"] for e in response.json()}
    # February only has obs_other_species, so it should be absent or 0
    assert (2024, 2) not in by_month


# ---------------------------------------------------------------------------
# ApiV2ObservationsSortingTests fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def sorting_data():
    """Fixture for the observations sorting tests."""
    species_alpha = Species.objects.create(
        name="Anas platyrhynchos",
        gbif_taxon_key=2498252,
        vernacular_name_en="Mallard",  # alphabetically AFTER Common pochard
        vernacular_name_fr="Canard colvert",
    )
    species_zeta = Species.objects.create(
        name="Zeta vulgaris",
        gbif_taxon_key=9999999,
        vernacular_name_en="Common pochard",  # alphabetically BEFORE Mallard
        vernacular_name_fr="Fuligule milouin",
    )
    dataset_alpha = Dataset.objects.create(
        name="Alpha dataset",
        gbif_dataset_key="aaaaaaaa-0000-0000-0000-000000000001",
    )
    dataset_zeta = Dataset.objects.create(
        name="Zeta dataset",
        gbif_dataset_key="zzzzzzzz-0000-0000-0000-000000000002",
    )
    basis = BasisOfRecord.objects.create(name="HUMAN_OBSERVATION")
    di = DataImport.objects.create(
        start=datetime.datetime(2024, 1, 1, tzinfo=datetime.timezone.utc)
    )
    obs_alpha = Observation.objects.create(
        gbif_id="sort1",
        occurrence_id="occ:sort1",
        species=species_alpha,
        source_dataset=dataset_alpha,
        date=datetime.date(2024, 1, 1),
        data_import=di,
        initial_data_import=di,
        basis_of_record=basis,
    )
    obs_zeta = Observation.objects.create(
        gbif_id="sort2",
        occurrence_id="occ:sort2",
        species=species_zeta,
        source_dataset=dataset_zeta,
        date=datetime.date(2024, 6, 15),
        data_import=di,
        initial_data_import=di,
        basis_of_record=basis,
    )

    return {
        "species_alpha": species_alpha,
        "species_zeta": species_zeta,
        "dataset_alpha": dataset_alpha,
        "dataset_zeta": dataset_zeta,
        "basis": basis,
        "di": di,
        "obs_alpha": obs_alpha,
        "obs_zeta": obs_zeta,
    }


def _sorting_ids(client, **params):
    """Return the ordered list of observation ids from a GET request."""
    response = client.get(reverse("api-v2:observations_list"), params)
    assert response.status_code == 200
    return [item["id"] for item in response.json()["items"]]


# --- date ---


def test_default_order_is_date_descending(client, sorting_data):
    """With no sort params the newest observation must come first."""
    obs_alpha = sorting_data["obs_alpha"]
    obs_zeta = sorting_data["obs_zeta"]
    ids = _sorting_ids(client)
    assert ids.index(obs_zeta.pk) < ids.index(obs_alpha.pk)


def test_order_by_date_descending_explicit(client, sorting_data):
    """orderBy=date&orderDir=desc puts the newest observation first."""
    obs_alpha = sorting_data["obs_alpha"]
    obs_zeta = sorting_data["obs_zeta"]
    ids = _sorting_ids(client, orderBy="date", orderDir="desc")
    assert ids.index(obs_zeta.pk) < ids.index(obs_alpha.pk)


def test_order_by_date_ascending(client, sorting_data):
    """orderBy=date&orderDir=asc puts the oldest observation first."""
    obs_alpha = sorting_data["obs_alpha"]
    obs_zeta = sorting_data["obs_zeta"]
    ids = _sorting_ids(client, orderBy="date", orderDir="asc")
    assert ids.index(obs_alpha.pk) < ids.index(obs_zeta.pk)


# --- scientificName ---


def test_order_by_scientific_name_ascending(client, sorting_data):
    """orderBy=scientificName&orderDir=asc puts Anas before Zeta."""
    obs_alpha = sorting_data["obs_alpha"]
    obs_zeta = sorting_data["obs_zeta"]
    ids = _sorting_ids(client, orderBy="scientificName", orderDir="asc")
    assert ids.index(obs_alpha.pk) < ids.index(obs_zeta.pk)


def test_order_by_scientific_name_descending(client, sorting_data):
    """orderBy=scientificName&orderDir=desc puts Zeta before Anas."""
    obs_alpha = sorting_data["obs_alpha"]
    obs_zeta = sorting_data["obs_zeta"]
    ids = _sorting_ids(client, orderBy="scientificName", orderDir="desc")
    assert ids.index(obs_zeta.pk) < ids.index(obs_alpha.pk)


# --- vernacularName ---


def test_order_by_vernacular_name_ascending_uses_active_locale(client, sorting_data):
    """orderBy=vernacularName&orderDir=asc orders by the request's active vernacular locale.

    species_zeta has English vernacular 'Common pochard' (sorts BEFORE);
    species_alpha has 'Mallard' (sorts AFTER). Default test locale is 'en'.
    """
    obs_alpha = sorting_data["obs_alpha"]
    obs_zeta = sorting_data["obs_zeta"]
    ids = _sorting_ids(client, orderBy="vernacularName", orderDir="asc")
    assert ids.index(obs_zeta.pk) < ids.index(obs_alpha.pk)


def test_order_by_vernacular_name_descending(client, sorting_data):
    """orderBy=vernacularName&orderDir=desc reverses the asc order."""
    obs_alpha = sorting_data["obs_alpha"]
    obs_zeta = sorting_data["obs_zeta"]
    ids = _sorting_ids(client, orderBy="vernacularName", orderDir="desc")
    assert ids.index(obs_alpha.pk) < ids.index(obs_zeta.pk)


def test_order_by_vernacular_name_falls_back_to_scientific_when_missing(
    client, sorting_data
):
    """When a species has no vernacular in the active locale, the scientific name
    is used as the sort key instead.

    We empty species_alpha's English vernacular ('Mallard') and re-fetch in 'en'.
    Now species_alpha's effective sort key is 'Anas platyrhynchos' (its scientific
    name, alphabetically before species_zeta's 'Common pochard'), so obs_alpha
    sorts first.
    """
    obs_alpha = sorting_data["obs_alpha"]
    obs_zeta = sorting_data["obs_zeta"]
    species_alpha = sorting_data["species_alpha"]
    species_alpha.vernacular_name_en = ""
    species_alpha.save()

    ids = _sorting_ids(client, orderBy="vernacularName", orderDir="asc")
    assert ids.index(obs_alpha.pk) < ids.index(obs_zeta.pk)


def test_order_by_vernacular_name_uses_french_when_lang_is_french(client, sorting_data):
    """Switching the request locale to French changes the vernacular column used.

    species_alpha FR vernacular: 'Canard colvert' (sorts BEFORE);
    species_zeta  FR vernacular: 'Fuligule milouin' (sorts AFTER).
    Opposite of the English order asserted in test_order_by_vernacular_name_ascending_uses_active_locale.
    """
    obs_alpha = sorting_data["obs_alpha"]
    obs_zeta = sorting_data["obs_zeta"]

    response = client.get(
        reverse("api-v2:observations_list"),
        {"orderBy": "vernacularName", "orderDir": "asc"},
        HTTP_ACCEPT_LANGUAGE="fr",
    )
    assert response.status_code == 200
    ids = [item["id"] for item in response.json()["items"]]
    assert ids.index(obs_alpha.pk) < ids.index(obs_zeta.pk)


# --- datasetName ---


def test_order_by_dataset_name_ascending(client, sorting_data):
    """orderBy=datasetName&orderDir=asc puts Alpha dataset before Zeta dataset."""
    obs_alpha = sorting_data["obs_alpha"]
    obs_zeta = sorting_data["obs_zeta"]
    ids = _sorting_ids(client, orderBy="datasetName", orderDir="asc")
    assert ids.index(obs_alpha.pk) < ids.index(obs_zeta.pk)


def test_order_by_dataset_name_descending(client, sorting_data):
    """orderBy=datasetName&orderDir=desc puts Zeta dataset before Alpha dataset."""
    obs_alpha = sorting_data["obs_alpha"]
    obs_zeta = sorting_data["obs_zeta"]
    ids = _sorting_ids(client, orderBy="datasetName", orderDir="desc")
    assert ids.index(obs_zeta.pk) < ids.index(obs_alpha.pk)


# --- robustness ---


def test_unknown_order_by_returns_400(client, sorting_data):
    """An unrecognised orderBy is rejected with 400 listing the accepted values (M8)."""
    response = client.get(
        reverse("api-v2:observations_list"), {"orderBy": "nonExistentField"}
    )
    assert response.status_code == 400
    detail = response.json()["detail"]
    assert "orderBy" in detail
    assert "date" in detail  # the accepted values are listed


def test_unknown_order_dir_returns_400(client, sorting_data):
    """An orderDir other than asc/desc is rejected with 400 (M8)."""
    response = client.get(
        reverse("api-v2:observations_list"),
        {"orderBy": "date", "orderDir": "INVALID"},
    )
    assert response.status_code == 400
    assert "orderDir" in response.json()["detail"]


# ---------------------------------------------------------------------------
# ApiV2ObservationDetailTests fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def observation_detail_data():
    """Fixture for the observation detail endpoint tests."""
    User = get_user_model()
    user = User.objects.create_user(
        username="detail_user", password="12345", email="detail_user@example.com"
    )
    commenter = User.objects.create_user(
        username="commenter", password="12345", email="commenter@example.com"
    )

    species = Species.objects.create(
        name="Harmonia axyridis",
        vernacular_name="harlequin ladybird",
        gbif_taxon_key=1234567,
    )
    dataset = Dataset.objects.create(
        name="Detail dataset",
        gbif_dataset_key="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
    )
    basis_of_record = BasisOfRecord.objects.create(name="HUMAN_OBSERVATION")
    di = DataImport.objects.create(
        start=datetime.datetime(2024, 1, 1, tzinfo=datetime.timezone.utc)
    )
    obs = Observation.objects.create(
        gbif_id="999",
        occurrence_id="occ:999",
        species=species,
        source_dataset=dataset,
        date=datetime.date(2024, 5, 1),
        data_import=di,
        initial_data_import=di,
        basis_of_record=basis_of_record,
        location=Point(4.35, 50.85, srid=4326),
    )

    return {
        "user": user,
        "commenter": commenter,
        "species": species,
        "dataset": dataset,
        "basis_of_record": basis_of_record,
        "di": di,
        "obs": obs,
    }


# --- Basic HTTP / shape ---


def test_detail_404_for_unknown_stable_id(client):
    response = client.get("/api/v2/observations/nonexistent/")
    assert response.status_code == 404


def test_detail_status_200(client, observation_detail_data):
    obs = observation_detail_data["obs"]
    response = client.get(f"/api/v2/observations/{obs.stable_id}/")
    assert response.status_code == 200


def test_detail_camel_case_keys(client, observation_detail_data):
    """All expected camelCase keys must be present in the response."""
    obs = observation_detail_data["obs"]
    response = client.get(f"/api/v2/observations/{obs.stable_id}/")
    data = response.json()
    for key in (
        "id",
        "stableId",
        "gbifId",
        "lat",
        "lon",
        "scientificName",
        "vernacularNameEn",
        "vernacularNameNl",
        "vernacularNameFr",
        "datasetName",
        "gbifDatasetKey",
        "date",
        "basisOfRecordId",
        "basisOfRecordName",
        "viewedByCurrentUser",
        "canBeMarkedNotViewed",
        "comments",
    ):
        assert key in data, f"Missing key: {key}"


def test_detail_verified_by_dataset_override(client, observation_detail_data, settings):
    """verifiedByDatasetOverride is True only when the dataset override explains
    the stored `verified` flag (set at import, so the two can disagree after a
    settings change)."""
    obs = observation_detail_data["obs"]
    url = f"/api/v2/observations/{obs.stable_id}/"
    key = obs.source_dataset.gbif_dataset_key
    assert obs.verified is False

    def with_overrides(always=(), never=()):
        settings.GBIF_ALERT = {
            **settings.GBIF_ALERT,
            "ALWAYS_VERIFIED_DATASET_KEYS": frozenset(always),
            "NEVER_VERIFIED_DATASET_KEYS": frozenset(never),
        }
        return client.get(url).json()["verifiedByDatasetOverride"]

    assert with_overrides() is False
    assert with_overrides(never=[key]) is True
    # Dataset now "always verified", but the stored flag still says unverified
    assert with_overrides(always=[key]) is False


def test_detail_field_values(client, observation_detail_data):
    obs = observation_detail_data["obs"]
    response = client.get(f"/api/v2/observations/{obs.stable_id}/")
    data = response.json()
    assert data["stableId"] == obs.stable_id
    assert data["scientificName"] == "Harmonia axyridis"
    assert data["vernacularNameEn"] == "harlequin ladybird"
    assert data["datasetName"] == "Detail dataset"
    assert data["date"] == "2024-05-01"


def test_detail_initial_data_import_is_object(client, observation_detail_data):
    """initialDataImport is a structured object, not an opaque string repr."""
    obs = observation_detail_data["obs"]
    di = observation_detail_data["di"]
    data = client.get(f"/api/v2/observations/{obs.stable_id}/").json()
    assert data["initialDataImport"] == {
        "id": di.pk,
        "name": f"Data import #{di.pk}",
        "startedAt": "2024-01-01T00:00:00Z",
    }


def test_detail_omits_admin_url_even_for_superuser(client, observation_detail_data):
    """The staff-only admin URL is no longer exposed on the public endpoint."""
    User = get_user_model()
    User.objects.create_superuser("super", "super@example.com", "pw")
    client.login(username="super", password="pw")
    obs = observation_detail_data["obs"]
    data = client.get(f"/api/v2/observations/{obs.stable_id}/").json()
    assert "adminUrl" not in data


# --- canBeMarkedNotViewed ---


def test_can_be_marked_unseen_false_for_anonymous(client, observation_detail_data):
    obs = observation_detail_data["obs"]
    response = client.get(f"/api/v2/observations/{obs.stable_id}/")
    assert not response.json()["canBeMarkedNotViewed"]


def test_can_be_marked_unseen_false_when_no_matching_alert(
    client, observation_detail_data
):
    """Authenticated user with no alerts: cannot mark unseen."""
    obs = observation_detail_data["obs"]
    user = observation_detail_data["user"]
    client.force_login(user)
    response = client.get(f"/api/v2/observations/{obs.stable_id}/")
    assert not response.json()["canBeMarkedNotViewed"]


def test_can_be_marked_unseen_true_when_alert_matches(client, observation_detail_data):
    """Authenticated user with a matching alert: can mark unseen."""
    obs = observation_detail_data["obs"]
    user = observation_detail_data["user"]
    client.force_login(user)
    alert = Alert.objects.create(
        user=user, email_notifications_frequency=Alert.DAILY_EMAILS
    )
    alert.species.add(obs.species)
    response = client.get(f"/api/v2/observations/{obs.stable_id}/")
    assert response.json()["canBeMarkedNotViewed"]


# --- comments ---


def test_comments_returned_with_author_username(client, observation_detail_data):
    """Comments list must include the author's username."""
    obs = observation_detail_data["obs"]
    commenter = observation_detail_data["commenter"]
    ObservationComment.objects.create(
        observation=obs, author=commenter, text="Nice find!"
    )
    response = client.get(f"/api/v2/observations/{obs.stable_id}/")
    comments = response.json()["comments"]
    assert len(comments) == 1
    assert comments[0]["authorUsername"] == "commenter"
    assert comments[0]["text"] == "Nice find!"


def test_comments_empty_list_when_none(client, observation_detail_data):
    obs = observation_detail_data["obs"]
    response = client.get(f"/api/v2/observations/{obs.stable_id}/")
    assert response.json()["comments"] == []


def test_observation_add_comment_anonymous_returns_401(client, observation_detail_data):
    """Anonymous users may not post comments. They get 401, not 403."""
    obs = observation_detail_data["obs"]
    resp = client.post(
        f"/api/v2/observations/{obs.stable_id}/comments/",
        data={"text": "Anonymous attempt"},
        content_type="application/json",
    )
    assert resp.status_code == 401


def test_add_comment_empty_text_returns_422(client, observation_detail_data):
    """Empty (whitespace-only) comment text is semantically invalid: 422 (N3)."""
    obs = observation_detail_data["obs"]
    user = observation_detail_data["user"]
    client.force_login(user)
    resp = client.post(
        f"/api/v2/observations/{obs.stable_id}/comments/",
        data={"text": "   "},
        content_type="application/json",
    )
    assert resp.status_code == 422
    assert "detail" in resp.json()


def test_observation_mark_unseen_anonymous_returns_401(client, observation_detail_data):
    """Anonymous users get 401 from mark-unseen, not 403."""
    obs = observation_detail_data["obs"]
    resp = client.post(f"/api/v2/observations/{obs.stable_id}/mark-as-not-viewed/")
    assert resp.status_code == 401


def test_observation_mark_unseen_no_matching_alert_returns_403(
    client, observation_detail_data
):
    """Authenticated user with no matching alert cannot mark unseen: 403."""
    user = observation_detail_data["user"]
    obs = observation_detail_data["obs"]
    client.force_login(user)
    resp = client.post(f"/api/v2/observations/{obs.stable_id}/mark-as-not-viewed/")
    assert resp.status_code == 403


# --- M11: GET side-effect removal + single mark-as-viewed ---


def test_get_detail_does_not_mark_as_seen(client, observation_detail_data):
    """A GET on the detail endpoint must not mutate per-user seen state (M11)."""
    obs = observation_detail_data["obs"]
    user = observation_detail_data["user"]
    ObservationUnseen.objects.create(observation=obs, user=user)
    client.force_login(user)
    resp = client.get(f"/api/v2/observations/{obs.stable_id}/")
    assert resp.status_code == 200
    # The unseen marker is still there - the GET did not mark it seen.
    assert ObservationUnseen.objects.filter(observation=obs, user=user).exists()
    assert resp.json()["viewedByCurrentUser"] is False


def test_mark_as_seen_single_anonymous_returns_401(client, observation_detail_data):
    obs = observation_detail_data["obs"]
    resp = client.post(f"/api/v2/observations/{obs.stable_id}/mark-as-viewed/")
    assert resp.status_code == 401


def test_mark_as_seen_single_marks_observation_seen(client, observation_detail_data):
    obs = observation_detail_data["obs"]
    user = observation_detail_data["user"]
    ObservationUnseen.objects.create(observation=obs, user=user)
    client.force_login(user)
    resp = client.post(f"/api/v2/observations/{obs.stable_id}/mark-as-viewed/")
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}
    assert not ObservationUnseen.objects.filter(observation=obs, user=user).exists()


def test_mark_as_seen_single_unknown_stable_id_returns_404(
    client, observation_detail_data
):
    user = observation_detail_data["user"]
    client.force_login(user)
    resp = client.post("/api/v2/observations/does-not-exist/mark-as-viewed/")
    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# ApiV2ObservationsMunicipalityVerifiedSortTests fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def municipality_sort_data():
    """Fixture for the municipality/verified sorting tests."""
    species = Species.objects.create(name="Testus sorticus", gbif_taxon_key=9990001)
    dataset = Dataset.objects.create(
        name="Sort test dataset",
        gbif_dataset_key="11111111-0000-0000-0000-000000000099",
    )
    basis = BasisOfRecord.objects.create(name="HUMAN_OBSERVATION")
    di = DataImport.objects.create(
        start=datetime.datetime(2024, 1, 1, tzinfo=datetime.timezone.utc)
    )
    obs_gent = Observation.objects.create(
        gbif_id="munis1",
        occurrence_id="occ:munis1",
        species=species,
        source_dataset=dataset,
        date=datetime.date(2024, 1, 1),
        data_import=di,
        initial_data_import=di,
        basis_of_record=basis,
        municipality="Gent",
        verified=True,
    )
    obs_mons = Observation.objects.create(
        gbif_id="munis2",
        occurrence_id="occ:munis2",
        species=species,
        source_dataset=dataset,
        date=datetime.date(2024, 1, 2),
        data_import=di,
        initial_data_import=di,
        basis_of_record=basis,
        municipality="Mons",
        verified=False,
    )

    return {
        "species": species,
        "dataset": dataset,
        "basis": basis,
        "di": di,
        "obs_gent": obs_gent,
        "obs_mons": obs_mons,
    }


def _municipality_ids(client, **params):
    """Return the ordered list of observation ids from a GET request."""
    response = client.get(reverse("api-v2:observations_list"), params)
    assert response.status_code == 200
    return [item["id"] for item in response.json()["items"]]


def test_order_by_municipality_ascending(client, municipality_sort_data):
    """orderBy=municipality&orderDir=asc puts Gent before Mons."""
    obs_gent = municipality_sort_data["obs_gent"]
    obs_mons = municipality_sort_data["obs_mons"]
    ids = _municipality_ids(client, orderBy="municipality", orderDir="asc")
    assert ids.index(obs_gent.pk) < ids.index(obs_mons.pk)


def test_order_by_municipality_descending(client, municipality_sort_data):
    """orderBy=municipality&orderDir=desc puts Mons before Gent."""
    obs_gent = municipality_sort_data["obs_gent"]
    obs_mons = municipality_sort_data["obs_mons"]
    ids = _municipality_ids(client, orderBy="municipality", orderDir="desc")
    assert ids.index(obs_mons.pk) < ids.index(obs_gent.pk)


def test_order_by_verified_ascending(client, municipality_sort_data):
    """orderBy=verified&orderDir=asc puts False (obs_mons) before True (obs_gent)."""
    obs_gent = municipality_sort_data["obs_gent"]
    obs_mons = municipality_sort_data["obs_mons"]
    ids = _municipality_ids(client, orderBy="verified", orderDir="asc")
    assert ids.index(obs_mons.pk) < ids.index(obs_gent.pk)


def test_order_by_verified_descending(client, municipality_sort_data):
    """orderBy=verified&orderDir=desc puts True (obs_gent) before False (obs_mons)."""
    obs_gent = municipality_sort_data["obs_gent"]
    obs_mons = municipality_sort_data["obs_mons"]
    ids = _municipality_ids(client, orderBy="verified", orderDir="desc")
    assert ids.index(obs_gent.pk) < ids.index(obs_mons.pk)


# ---------------------------------------------------------------------------
# ApiV2AlertTests fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def alert_data():
    """Fixture for the alerts CRUD endpoint tests."""
    User = get_user_model()
    user = User.objects.create_user(
        username="alertuser", password="12345", email="alert@example.com"
    )
    other_user = User.objects.create_user(
        username="otheruser", password="12345", email="other@example.com"
    )
    sp1 = Species.objects.create(name="Procambarus fallax", gbif_taxon_key=8879526)
    sp2 = Species.objects.create(name="Orconectes virilis", gbif_taxon_key=2227064)
    alert = Alert.objects.create(
        name="My alert #1", user=user, email_notifications_frequency="N"
    )
    alert.species.add(sp1)

    return {
        "user": user,
        "other_user": other_user,
        "sp1": sp1,
        "sp2": sp2,
        "alert": alert,
    }


# --- /api/v2/alerts/ (list) ---


def test_alerts_list_requires_auth(client):
    response = client.get("/api/v2/alerts/")
    assert response.status_code == 401


def test_alerts_list_returns_own_alerts(client, alert_data):
    client.login(username="alertuser", password="12345")
    response = client.get("/api/v2/alerts/")
    assert response.status_code == 200
    data = response.json()
    assert len(data) == 1
    assert data[0]["name"] == "My alert #1"
    assert "speciesIds" in data[0]
    assert "notViewedCount" in data[0]
    # N10: timestamp follows the createdAt/*Timestamp convention.
    assert "lastEmailSentAt" in data[0]
    assert "lastEmailSentOn" not in data[0]


def test_alerts_list_does_not_include_other_users_alerts(client, alert_data):
    other_user = alert_data["other_user"]
    sp1 = alert_data["sp1"]
    other_alert = Alert.objects.create(
        name="Other alert", user=other_user, email_notifications_frequency="N"
    )
    other_alert.species.add(sp1)
    client.login(username="alertuser", password="12345")
    response = client.get("/api/v2/alerts/")
    assert len(response.json()) == 1


# --- POST /api/v2/alerts/ (create) ---


def test_alert_create_success(client, alert_data):
    user = alert_data["user"]
    sp1 = alert_data["sp1"]
    client.login(username="alertuser", password="12345")
    payload = json.dumps({"name": "New alert", "speciesIds": [sp1.pk]})
    response = client.post("/api/v2/alerts/", payload, content_type="application/json")
    assert response.status_code == 201
    assert Alert.objects.filter(name="New alert", user=user).exists()


def test_alert_create_no_species_returns_422(client, alert_data):
    client.login(username="alertuser", password="12345")
    payload = json.dumps({"name": "Bad alert", "speciesIds": []})
    response = client.post("/api/v2/alerts/", payload, content_type="application/json")
    assert response.status_code == 422
    data = response.json()
    assert data["detail"] == "Validation failed"
    assert "species" in data["errors"]


def test_alert_create_requires_auth(client, alert_data):
    sp1 = alert_data["sp1"]
    payload = json.dumps({"name": "Unauth alert", "speciesIds": [sp1.pk]})
    response = client.post("/api/v2/alerts/", payload, content_type="application/json")
    assert response.status_code == 401


# --- GET /api/v2/alerts/{alert_id}/ (detail) ---


def test_alert_detail_returns_correct_fields(client, alert_data):
    alert = alert_data["alert"]
    sp1 = alert_data["sp1"]
    client.login(username="alertuser", password="12345")
    response = client.get(f"/api/v2/alerts/{alert.pk}/")
    assert response.status_code == 200
    data = response.json()
    assert data["name"] == "My alert #1"
    assert data["speciesIds"] == [sp1.pk]
    # N5: AlertOut carries raw ids/enums, not pre-formatted display strings.
    for dropped in (
        "speciesList",
        "datasetsList",
        "basisOfRecordList",
        "verifiedFilterDisplay",
        "emailNotificationsFrequencyDisplay",
        "areaDescription",
        "datasetNames",
        "areaNames",
    ):
        assert dropped not in data, f"{dropped} should have been dropped from AlertOut"
    assert data["datasetIds"] == []
    assert "emailNotificationsFrequency" in data
    assert "speciesDetails" in data


def test_alert_species_details_have_three_vernacular_languages(client, alert_data):
    """AlertOut.speciesDetails carries vernacularNameEn/Nl/Fr (N6 follow-up)."""
    alert = alert_data["alert"]
    client.login(username="alertuser", password="12345")
    sd = client.get(f"/api/v2/alerts/{alert.pk}/").json()["speciesDetails"][0]
    assert "vernacularNameEn" in sd
    assert "vernacularNameNl" in sd
    assert "vernacularNameFr" in sd
    assert "vernacularName" not in sd


def test_alert_species_details_have_vernacular_names(client, alert_data):
    """AlertOut.speciesDetails carries the per-language vernacularNames too:
    the alert pages pick the active language from it."""
    alert = alert_data["alert"]
    client.login(username="alertuser", password="12345")
    sd = client.get(f"/api/v2/alerts/{alert.pk}/").json()["speciesDetails"][0]
    assert set(sd["vernacularNames"]) == {code for code, _name in settings.LANGUAGES}


def test_alert_detail_wrong_user_returns_404(client, alert_data):
    alert = alert_data["alert"]
    client.login(username="otheruser", password="12345")
    response = client.get(f"/api/v2/alerts/{alert.pk}/")
    assert response.status_code == 404


# --- PUT /api/v2/alerts/{alert_id}/ (update) ---


def test_alert_update_success(client, alert_data):
    alert = alert_data["alert"]
    sp1 = alert_data["sp1"]
    sp2 = alert_data["sp2"]
    client.login(username="alertuser", password="12345")
    payload = json.dumps({"name": "Renamed alert", "speciesIds": [sp1.pk, sp2.pk]})
    response = client.put(
        f"/api/v2/alerts/{alert.pk}/", payload, content_type="application/json"
    )
    assert response.status_code == 200
    alert.refresh_from_db()
    assert alert.name == "Renamed alert"
    assert alert.species.count() == 2


def test_alert_update_wrong_user_returns_404(client, alert_data):
    alert = alert_data["alert"]
    sp1 = alert_data["sp1"]
    client.login(username="otheruser", password="12345")
    payload = json.dumps({"name": "Hacked", "speciesIds": [sp1.pk]})
    response = client.put(
        f"/api/v2/alerts/{alert.pk}/", payload, content_type="application/json"
    )
    assert response.status_code == 404


# --- DELETE /api/v2/alerts/{alert_id}/ ---


def test_alert_delete_success(client, alert_data):
    user = alert_data["user"]
    sp1 = alert_data["sp1"]
    to_delete = Alert.objects.create(
        name="To delete", user=user, email_notifications_frequency="N"
    )
    to_delete.species.add(sp1)
    client.login(username="alertuser", password="12345")
    response = client.delete(f"/api/v2/alerts/{to_delete.pk}/")
    assert response.status_code == 204
    assert not Alert.objects.filter(pk=to_delete.pk).exists()


def test_alert_delete_wrong_user_returns_404(client, alert_data):
    alert = alert_data["alert"]
    client.login(username="otheruser", password="12345")
    response = client.delete(f"/api/v2/alerts/{alert.pk}/")
    assert response.status_code == 404
    assert Alert.objects.filter(pk=alert.pk).exists()


# --- POST/DELETE /api/v2/alerts/{alert_id}/feed/ ---


def test_alert_feed_url_is_null_until_enabled(client, alert_data):
    """Feeds are opt-in: no secret URL may exist for an alert whose owner never
    asked for one."""
    client.login(username="alertuser", password="12345")
    response = client.get(f"/api/v2/alerts/{alert_data['alert'].pk}/")
    assert response.json()["feedUrl"] is None


def test_alert_feed_enable_returns_an_absolute_working_url(client, alert_data):
    """The URL is pasted as-is into GIS clients and scripts, so it must be
    absolute, and it must be the one the WFS route actually serves."""
    alert = alert_data["alert"]
    client.login(username="alertuser", password="12345")
    response = client.post(f"/api/v2/alerts/{alert.pk}/feed/")
    assert response.status_code == 200
    feed_url = response.json()["feedUrl"]
    alert.refresh_from_db()
    assert feed_url == f"http://testserver/api/wfs/alerts/{alert.feed_token}"
    assert client.get(f"/api/v2/alerts/{alert.pk}/").json()["feedUrl"] == feed_url
    assert (
        client.get(f"{feed_url}?SERVICE=WFS&REQUEST=GetCapabilities").status_code == 200
    )


def test_alert_feed_enable_again_regenerates_the_url(client, alert_data):
    """Enabling an enabled feed is how a leaked URL is replaced: the response
    carries a new URL, and the old one stops working."""
    alert = alert_data["alert"]
    client.login(username="alertuser", password="12345")
    first = client.post(f"/api/v2/alerts/{alert.pk}/feed/").json()["feedUrl"]
    second = client.post(f"/api/v2/alerts/{alert.pk}/feed/").json()["feedUrl"]
    assert first != second
    assert client.get(f"{first}?SERVICE=WFS&REQUEST=GetCapabilities").status_code == 404


def test_alert_feed_disable(client, alert_data):
    """Disabling removes the token, so the URL is dead and the alert no longer
    advertises one."""
    alert = alert_data["alert"]
    client.login(username="alertuser", password="12345")
    feed_url = client.post(f"/api/v2/alerts/{alert.pk}/feed/").json()["feedUrl"]
    response = client.delete(f"/api/v2/alerts/{alert.pk}/feed/")
    assert response.status_code == 204
    alert.refresh_from_db()
    assert alert.feed_token is None
    assert client.get(f"/api/v2/alerts/{alert.pk}/").json()["feedUrl"] is None
    assert (
        client.get(f"{feed_url}?SERVICE=WFS&REQUEST=GetCapabilities").status_code == 404
    )


def test_alert_feed_wrong_user_returns_404(client, alert_data):
    """Another user must not be able to create, rotate or kill someone else's
    feed (the token would expose that user's seen/unseen status), and gets the
    same 404 as for any alert they do not own."""
    alert = alert_data["alert"]
    alert.enable_feed()
    token = alert.feed_token
    client.login(username="otheruser", password="12345")
    assert client.post(f"/api/v2/alerts/{alert.pk}/feed/").status_code == 404
    assert client.delete(f"/api/v2/alerts/{alert.pk}/feed/").status_code == 404
    alert.refresh_from_db()
    assert alert.feed_token == token


def test_alert_feed_requires_auth(client, alert_data):
    """Anonymous requests get 401, not a redirect or a 404, like the other
    alert endpoints, so scripts can tell a missing token from a wrong id."""
    alert = alert_data["alert"]
    assert client.post(f"/api/v2/alerts/{alert.pk}/feed/").status_code == 401
    assert client.delete(f"/api/v2/alerts/{alert.pk}/feed/").status_code == 401


# --- GET /api/v2/spa/alerts/suggest-name/ ---


def test_suggest_name_returns_first_available(client, alert_data):
    # "My alert #1" is taken; next should be "My alert #2"
    client.login(username="alertuser", password="12345")
    response = client.get("/api/v2/spa/alerts/suggest-name/")
    assert response.status_code == 200
    assert response.json()["name"] == "My alert #2"


# --- GET /api/v2/alerts/notification-frequencies/ ---


def test_notification_frequencies_list(client):
    response = client.get("/api/v2/alerts/notification-frequencies/")
    assert response.status_code == 200
    data = response.json()
    ids = [f["id"] for f in data]
    assert "N" in ids
    assert "D" in ids
    assert "W" in ids
    assert "M" in ids


def test_alert_create_duplicate_name_returns_422(client, alert_data):
    """Creating an alert with a name already owned by this user returns 422."""
    sp1 = alert_data["sp1"]
    client.login(username="alertuser", password="12345")
    # "My alert #1" already exists in alert_data
    payload = json.dumps({"name": "My alert #1", "speciesIds": [sp1.pk]})
    response = client.post("/api/v2/alerts/", payload, content_type="application/json")
    assert response.status_code == 422
    data = response.json()
    assert data["detail"] == "Validation failed"
    assert "errors" in data


def test_alert_create_approaching_mode_without_area_returns_422(client, alert_data):
    """Creating an alert with areaFilterMode='approaching' but no areaIds returns 422."""
    sp1 = alert_data["sp1"]
    client.login(username="alertuser", password="12345")
    payload = json.dumps(
        {
            "name": "Approaching alert",
            "speciesIds": [sp1.pk],
            "areaFilterMode": "approaching",
            "areaIds": [],
        }
    )
    response = client.post("/api/v2/alerts/", payload, content_type="application/json")
    assert response.status_code == 422
    data = response.json()
    assert data["detail"] == "Validation failed"
    assert "area_filter_mode" in data["errors"]


# ---------------------------------------------------------------------------
# ApiV2AreaEndpointsTests fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def area_endpoints_data():
    """Fixture for the area CRUD/GeoJSON endpoint tests."""
    User = get_user_model()
    owner = User.objects.create_user(
        username="owner", password="pass", email="owner@example.com"
    )
    other = User.objects.create_user(
        username="other", password="pass", email="other@example.com"
    )
    area = Area.objects.create(
        name="My area",
        owner=owner,
        mpoly=SIMPLE_POLYGON,
    )

    return {
        "owner": owner,
        "other": other,
        "area": area,
    }


# --- GET /api/v2/areas/{id}/geojson/ ---


def test_geojson_returns_200_for_owner(client, area_endpoints_data):
    area = area_endpoints_data["area"]
    client.login(username="owner", password="pass")
    response = client.get(f"/api/v2/areas/{area.pk}/geojson/")
    assert response.status_code == 200


def test_geojson_returns_geojson_content_type(client, area_endpoints_data):
    area = area_endpoints_data["area"]
    client.login(username="owner", password="pass")
    response = client.get(f"/api/v2/areas/{area.pk}/geojson/")
    assert "application/json" in response.get("Content-Type", "")


def test_geojson_body_is_feature_collection(client, area_endpoints_data):
    area = area_endpoints_data["area"]
    client.login(username="owner", password="pass")
    response = client.get(f"/api/v2/areas/{area.pk}/geojson/")
    data = response.json()
    assert data["type"] == "FeatureCollection"
    assert len(data["features"]) == 1


def test_geojson_returns_403_for_unrelated_user(client, area_endpoints_data):
    """User cannot fetch GeoJSON for another user's private area."""
    area = area_endpoints_data["area"]
    client.login(username="other", password="pass")
    response = client.get(f"/api/v2/areas/{area.pk}/geojson/")
    assert response.status_code == 403


def test_geojson_returns_404_for_nonexistent(client, area_endpoints_data):
    client.login(username="owner", password="pass")
    response = client.get("/api/v2/areas/99999/geojson/")
    assert response.status_code == 404


# --- POST /api/v2/areas/from-file/ ---


def test_create_area_returns_201(client, area_endpoints_data):
    client.login(username="owner", password="pass")
    gpkg = SAMPLE_DATA_DIR / "polygon_4326.gpkg"
    with open(gpkg, "rb") as f:
        response = client.post(
            "/api/v2/areas/from-file/",
            {"name": "New area", "data_file": f},
        )
    assert response.status_code == 201


def test_create_area_persists_in_db(client, area_endpoints_data):
    owner = area_endpoints_data["owner"]
    client.login(username="owner", password="pass")
    gpkg = SAMPLE_DATA_DIR / "polygon_4326.gpkg"
    with open(gpkg, "rb") as f:
        client.post(
            "/api/v2/areas/from-file/", {"name": "Persisted area", "data_file": f}
        )
    assert Area.objects.filter(name="Persisted area", owner=owner).exists()


def test_create_area_response_shape(client, area_endpoints_data):
    client.login(username="owner", password="pass")
    gpkg = SAMPLE_DATA_DIR / "polygon_4326.gpkg"
    with open(gpkg, "rb") as f:
        response = client.post(
            "/api/v2/areas/from-file/",
            {"name": "Shape test", "data_file": f},
        )
    data = response.json()
    assert "id" in data
    assert "name" in data
    assert "isUserSpecific" in data
    assert data["isUserSpecific"]


def test_create_area_wrong_geometry_returns_422(client, area_endpoints_data):
    """Uploading a point GeoPackage (wrong geometry type) returns 422."""
    client.login(username="owner", password="pass")
    gpkg = SAMPLE_DATA_DIR / "point.gpkg"
    with open(gpkg, "rb") as f:
        response = client.post(
            "/api/v2/areas/from-file/", {"name": "Bad", "data_file": f}
        )
    assert response.status_code == 422
    assert "detail" in response.json()


def test_create_area_too_many_features_returns_422(client, area_endpoints_data):
    client.login(username="owner", password="pass")
    gpkg = SAMPLE_DATA_DIR / "polygon_4326_too_many_features.gpkg"
    with open(gpkg, "rb") as f:
        response = client.post(
            "/api/v2/areas/from-file/", {"name": "Bad", "data_file": f}
        )
    assert response.status_code == 422


def test_create_area_requires_authentication(client):
    gpkg = SAMPLE_DATA_DIR / "polygon_4326.gpkg"
    with open(gpkg, "rb") as f:
        response = client.post(
            "/api/v2/areas/from-file/", {"name": "Unauth", "data_file": f}
        )
    assert response.status_code == 401


# --- DELETE /api/v2/areas/{id}/ ---


def test_delete_area_returns_204(client, area_endpoints_data):
    owner = area_endpoints_data["owner"]
    area = Area.objects.create(name="To delete", owner=owner, mpoly=SIMPLE_POLYGON)
    client.login(username="owner", password="pass")
    response = client.delete(f"/api/v2/areas/{area.pk}/")
    assert response.status_code == 204


def test_delete_area_removes_from_db(client, area_endpoints_data):
    owner = area_endpoints_data["owner"]
    area = Area.objects.create(name="Gone", owner=owner, mpoly=SIMPLE_POLYGON)
    client.login(username="owner", password="pass")
    client.delete(f"/api/v2/areas/{area.pk}/")
    assert not Area.objects.filter(pk=area.pk).exists()


def test_delete_area_returns_404_for_nonexistent(client, area_endpoints_data):
    client.login(username="owner", password="pass")
    response = client.delete("/api/v2/areas/99999/")
    assert response.status_code == 404


def test_delete_area_returns_404_for_other_user_area(client, area_endpoints_data):
    """Cannot delete another user's area."""
    other = area_endpoints_data["other"]
    area = Area.objects.create(name="Other's", owner=other, mpoly=SIMPLE_POLYGON)
    client.login(username="owner", password="pass")
    response = client.delete(f"/api/v2/areas/{area.pk}/")
    assert response.status_code == 404


def test_delete_area_with_alert_returns_409(client, area_endpoints_data):
    """Area referenced by an alert returns 409 with a detail message."""
    owner = area_endpoints_data["owner"]
    area = Area.objects.create(name="Has alert", owner=owner, mpoly=SIMPLE_POLYGON)
    sp = Species.objects.create(name="Procambarus fallax", gbif_taxon_key=8879526)
    alert = Alert.objects.create(
        name="Alert", user=owner, email_notifications_frequency="N"
    )
    alert.species.add(sp)
    alert.areas.add(area)

    client.login(username="owner", password="pass")
    response = client.delete(f"/api/v2/areas/{area.pk}/")
    assert response.status_code == 409
    assert "detail" in response.json()
    assert Area.objects.filter(pk=area.pk).exists()


def test_delete_area_requires_authentication(client, area_endpoints_data):
    area = area_endpoints_data["area"]
    response = client.delete(f"/api/v2/areas/{area.pk}/")
    assert response.status_code == 401


# ---------------------------------------------------------------------------
# ApiV2AuthTests fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def auth_data():
    """Fixture for the auth endpoint tests."""
    User = get_user_model()
    user = User.objects.create_user(
        username="testuser",
        password="correctpassword",
        email="test@example.com",
    )
    return {"user": user}


# --- signin ---


def test_signin_success(client, auth_data):
    resp = client.post(
        "/api/v2/auth/signin/",
        data={"username": "testuser", "password": "correctpassword"},
        content_type="application/json",
    )
    assert resp.status_code == 200
    assert resp.json()["username"] == "testuser"


def test_signin_wrong_password(client, auth_data):
    resp = client.post(
        "/api/v2/auth/signin/",
        data={"username": "testuser", "password": "wrong"},
        content_type="application/json",
    )
    assert resp.status_code == 401
    assert "detail" in resp.json()


def test_signin_nonexistent_user(client):
    resp = client.post(
        "/api/v2/auth/signin/",
        data={"username": "nobody", "password": "x"},
        content_type="application/json",
    )
    assert resp.status_code == 401


@pytest.mark.django_db
def test_signin_500_does_not_email_password_to_admins(client, settings):
    """The admin error email must not carry frame locals (they hold the password).

    Guards "include_html": False on the mail_admins handler: Django's HTML error
    report renders per-frame local variables, and neither @sensitive_variables
    nor pydantic's SecretStr can scrub all of them (django-ninja and Django's
    auth backend both hold the cleartext password in frames of their own).
    """
    settings.ADMINS = [("Admin", "admin@example.com")]
    client.raise_request_exception = False
    with patch("dashboard.api_v2.authenticate", side_effect=RuntimeError("boom")):
        resp = client.post(
            "/api/v2/auth/signin/",
            data={"username": "testuser", "password": "s3cret-canary-pw"},
            content_type="application/json",
        )
    assert resp.status_code == 500
    assert len(mail.outbox) == 1
    message = mail.outbox[0]
    assert "s3cret-canary-pw" not in message.body
    assert not getattr(message, "alternatives", [])


# --- signup ---


def test_signup_success(client):
    User = get_user_model()
    resp = client.post(
        "/api/v2/auth/signup/",
        data={
            "username": "newuser",
            "email": "new@example.com",
            "language": "en",
            "password1": "Secure1234!",
            "password2": "Secure1234!",
        },
        content_type="application/json",
    )
    assert resp.status_code == 201
    assert resp.json()["username"] == "newuser"
    assert User.objects.filter(username="newuser").exists()


def test_signup_duplicate_username(client, auth_data):
    resp = client.post(
        "/api/v2/auth/signup/",
        data={
            "username": "testuser",  # already exists
            "email": "other@example.com",
            "language": "en",
            "password1": "Secure1234!",
            "password2": "Secure1234!",
        },
        content_type="application/json",
    )
    assert resp.status_code == 422
    assert resp.json()["detail"] == "Validation failed"
    assert "username" in resp.json()["errors"]


def test_signup_password_mismatch(client):
    resp = client.post(
        "/api/v2/auth/signup/",
        data={
            "username": "anotheruser",
            "email": "a@example.com",
            "language": "en",
            "password1": "Secure1234!",
            "password2": "Different!",
        },
        content_type="application/json",
    )
    assert resp.status_code == 422
    assert resp.json()["detail"] == "Validation failed"
    assert "errors" in resp.json()


def test_signup_camelcase_names_persisted(client):
    """Signup accepts firstName/lastName and persists them to the user."""
    User = get_user_model()
    resp = client.post(
        "/api/v2/auth/signup/",
        data={
            "username": "cameluser",
            "firstName": "Ada",
            "lastName": "Lovelace",
            "email": "ada@example.com",
            "language": "en",
            "password1": "Secure1234!",
            "password2": "Secure1234!",
        },
        content_type="application/json",
    )
    assert resp.status_code == 201
    u = User.objects.get(username="cameluser")
    assert u.first_name == "Ada"
    assert u.last_name == "Lovelace"


def test_signup_validation_errors_use_camelcase_keys(client, auth_data):
    """A signup failure returns error keys in the API's camelCase names, not Django's."""
    # Duplicate username forces a form error; ensure no snake_case name leaks.
    resp = client.post(
        "/api/v2/auth/signup/",
        data={
            "username": "testuser",  # already exists (auth_data fixture)
            "firstName": "X",
            "lastName": "Y",
            "email": "x@example.com",
            "language": "en",
            "password1": "Secure1234!",
            "password2": "Secure1234!",
        },
        content_type="application/json",
    )
    assert resp.status_code == 422
    keys = resp.json()["errors"].keys()
    assert "first_name" not in keys
    assert "last_name" not in keys


# --- signout ---


def test_signout_clears_session(client, auth_data):
    user = auth_data["user"]
    client.force_login(user)
    # Sanity check: the session is authenticated before signing out.
    assert client.get("/api/v2/profile/").status_code == 200

    resp = client.post("/api/v2/auth/signout/")
    assert resp.status_code == 204

    # The session is now anonymous: an auth-required endpoint rejects it.
    assert client.get("/api/v2/profile/").status_code == 401


# --- password-change ---


def test_password_change_success(client, auth_data):
    user = auth_data["user"]
    client.force_login(user)
    resp = client.post(
        "/api/v2/auth/password-change/",
        data={
            "oldPassword": "correctpassword",
            "newPassword1": "NewSecure5678!",
            "newPassword2": "NewSecure5678!",
        },
        content_type="application/json",
    )
    assert resp.status_code == 204


def test_password_change_wrong_old_password(client, auth_data):
    user = auth_data["user"]
    client.force_login(user)
    resp = client.post(
        "/api/v2/auth/password-change/",
        data={
            "oldPassword": "wrong",
            "newPassword1": "NewSecure5678!",
            "newPassword2": "NewSecure5678!",
        },
        content_type="application/json",
    )
    assert resp.status_code == 422
    assert resp.json()["detail"] == "Validation failed"
    assert "oldPassword" in resp.json()["errors"]


def test_password_change_unauthenticated(client):
    resp = client.post(
        "/api/v2/auth/password-change/",
        data={
            "oldPassword": "x",
            "newPassword1": "y",
            "newPassword2": "y",
        },
        content_type="application/json",
    )
    assert resp.status_code == 401


def test_password_change_mismatch(client, auth_data):
    user = auth_data["user"]
    client.force_login(user)
    resp = client.post(
        "/api/v2/auth/password-change/",
        data={
            "oldPassword": "correctpassword",
            "newPassword1": "NewSecure5678!",
            "newPassword2": "DifferentPassword!",
        },
        content_type="application/json",
    )
    assert resp.status_code == 422
    assert resp.json()["detail"] == "Validation failed"
    assert "newPassword2" in resp.json()["errors"]


# --- news/mark-visited ---


def test_news_mark_visited_authenticated(client, auth_data):
    user = auth_data["user"]
    client.force_login(user)
    resp = client.post(
        "/api/v2/spa/news/mark-visited/", content_type="application/json"
    )
    assert resp.status_code == 204


def test_news_mark_visited_anonymous(client):
    resp = client.post(
        "/api/v2/spa/news/mark-visited/", content_type="application/json"
    )
    assert resp.status_code == 204


# --- user-status ---


def test_user_status_anonymous(client):
    """Anonymous users see no navbar dots."""
    resp = client.get("/api/v2/spa/user-status/")
    assert resp.status_code == 200
    assert resp.json() == {
        "hasUnseenNews": False,
        "hasAlertsWithUnseenObservations": False,
    }


@patch("dashboard.models.User.has_unseen_news", True)
@patch("dashboard.models.User.has_alerts_with_unseen_observations", True)
def test_user_status_authenticated_all_true(client, auth_data):
    client.force_login(auth_data["user"])
    resp = client.get("/api/v2/spa/user-status/")
    assert resp.status_code == 200
    assert resp.json() == {
        "hasUnseenNews": True,
        "hasAlertsWithUnseenObservations": True,
    }


def test_user_status_reflects_news_visit(client, auth_data):
    """Visiting the news page flips hasUnseenNews - this is what clears the dot."""
    user = auth_data["user"]
    client.force_login(user)
    PageFragment.objects.update_or_create(
        identifier=NEWS_PAGE_IDENTIFIER, defaults={"content_en": "Something new"}
    )

    assert client.get("/api/v2/spa/user-status/").json()["hasUnseenNews"] is True

    client.post("/api/v2/spa/news/mark-visited/", content_type="application/json")

    assert client.get("/api/v2/spa/user-status/").json()["hasUnseenNews"] is False


# --- profile ---


def test_profile_get(client, auth_data):
    user = auth_data["user"]
    client.force_login(user)
    resp = client.get("/api/v2/profile/")
    assert resp.status_code == 200
    data = resp.json()
    assert data["username"] == "testuser"
    assert "firstName" in data
    assert "delayValue" in data
    assert "delayUnit" in data


def test_profile_get_unauthenticated(client):
    resp = client.get("/api/v2/profile/")
    assert resp.status_code == 401


def test_profile_put_success(client, auth_data):
    user = auth_data["user"]
    client.force_login(user)
    resp = client.put(
        "/api/v2/profile/",
        data={
            "firstName": "Alice",
            "lastName": "Smith",
            "email": "alice@example.com",
            "language": "en",
            "delayValue": 2,
            "delayUnit": "weeks",
        },
        content_type="application/json",
    )
    assert resp.status_code == 200
    assert resp.json()["firstName"] == "Alice"
    user.refresh_from_db()
    assert user.notification_delay_days == 14


def test_profile_put_unauthenticated(client):
    resp = client.put(
        "/api/v2/profile/",
        data={
            "firstName": "X",
            "lastName": "",
            "email": "x@example.com",
            "language": "en",
            "delayValue": 1,
            "delayUnit": "days",
        },
        content_type="application/json",
    )
    assert resp.status_code == 401


def test_profile_put_duplicate_email(client, auth_data):
    User = get_user_model()
    User.objects.create_user(
        username="other", password="pass", email="other@example.com"
    )
    user = auth_data["user"]
    client.force_login(user)
    resp = client.put(
        "/api/v2/profile/",
        data={
            "firstName": "Test",
            "lastName": "User",
            "email": "other@example.com",
            "language": "en",
            "delayValue": 1,
            "delayUnit": "days",
        },
        content_type="application/json",
    )
    assert resp.status_code == 422
    assert resp.json()["detail"] == "Validation failed"
    assert "email" in resp.json()["errors"]


def test_profile_put_invalid_delay_unit(client, auth_data):
    user = auth_data["user"]
    client.force_login(user)
    resp = client.put(
        "/api/v2/profile/",
        data={
            "firstName": "Test",
            "lastName": "User",
            "email": "testuser@example.com",
            "language": "en",
            "delayValue": 1,
            "delayUnit": "fortnights",
        },
        content_type="application/json",
    )
    assert resp.status_code == 422
    assert resp.json()["detail"] == "Validation failed"
    assert "delayUnit" in resp.json()["errors"]


def test_profile_get_returns_the_language_in_use(client, auth_data, enabled_languages):
    """The profile reports the language the user's emails are sent in, not the
    raw stored value. Accounts created outside the sign-up form keep the model
    default "en-us", and older profiles a language the site has since
    disabled: the profile page only offers enabled languages, so either would
    show an empty language select."""
    enabled_languages("nl", "pt")
    client.force_login(auth_data["user"])  # created with the default, "en-us"

    assert client.get("/api/v2/profile/").json()["language"] == "nl"


def test_profile_put_rejects_a_language_the_site_has_not_enabled(
    client, auth_data, enabled_languages
):
    """The profile only stores an enabled language, as sign-up already does
    through its form choices. The API is reachable directly, and a stored
    disabled (or made-up, or over-long) language would at best be silently
    replaced in the emails and at worst fail the save."""
    enabled_languages("en", "pt")
    user = auth_data["user"]
    client.force_login(user)
    resp = client.put(
        "/api/v2/profile/",
        data={
            "firstName": "Test",
            "lastName": "User",
            "email": "testuser@example.com",
            "language": "fr",
            "delayValue": 1,
            "delayUnit": "days",
        },
        content_type="application/json",
    )
    assert resp.status_code == 422
    assert "language" in resp.json()["errors"]
    user.refresh_from_db()
    assert user.language != "fr"


# --- account delete ---


def test_delete_account_success(client):
    User = get_user_model()
    user2 = User.objects.create_user(
        username="todelete", password="pass", email="del@example.com"
    )
    client.force_login(user2)
    resp = client.delete("/api/v2/account/")
    assert resp.status_code == 204
    assert not User.objects.filter(username="todelete").exists()


def test_delete_account_with_custom_area(client):
    """A user's private areas (and their pieces) go with the account, even
    when one of their own alerts uses it; public areas are untouched."""
    User = get_user_model()
    user = User.objects.create_user(
        username="todelete", password="pass", email="del@example.com"
    )
    square = MultiPolygon(Polygon(((0, 0), (0, 1), (1, 1), (0, 0))), srid=3857)
    private_area = Area.objects.create(owner=user, name="mine", mpoly=square)
    private_area.tags.add("my tag")
    public_area = Area.objects.create(name="public", mpoly=square)
    alert = Alert.objects.create(user=user)
    alert.areas.add(private_area, public_area)

    client.force_login(user)
    resp = client.delete("/api/v2/account/")

    assert resp.status_code == 204
    assert not User.objects.filter(username="todelete").exists()
    assert not Area.objects.filter(pk=private_area.pk).exists()
    assert not AreaPart.objects.filter(area_id=private_area.pk).exists()
    assert Area.objects.filter(pk=public_area.pk).exists()


# ---------------------------------------------------------------------------
# POST /api/v2/observations/mark-as-viewed/ (bulk mark)
# ---------------------------------------------------------------------------


def test_mark_all_as_seen_anonymous_returns_401(client, observations_data):
    """Anonymous users may not bulk-mark observations."""
    resp = client.post("/api/v2/observations/mark-as-viewed/")
    assert resp.status_code == 401


def test_mark_all_as_seen_authenticated_returns_queued(
    client, observations_data, monkeypatch
):
    """An authenticated POST enqueues the job and returns queued=true."""
    from dashboard.views import jobs

    calls = []

    def fake_delay(filters_payload, user_id):
        # What reaches Redis must be plain data: JSON-serialisable, no models.
        json.dumps(filters_payload)
        rebuilt = observations_for_filters(FiltersQuery(**filters_payload), user)
        calls.append({"count": rebuilt.count(), "user_id": user_id})

    monkeypatch.setattr(jobs.mark_many_observations_as_seen, "delay", fake_delay)

    user = observations_data["user"]
    client.force_login(user)
    resp = client.post(
        "/api/v2/observations/mark-as-viewed/", data={}, content_type="application/json"
    )

    assert resp.status_code == 200
    # count = matching observations currently UNSEEN by the user (N2). The fixture
    # creates no ObservationUnseen rows, so nothing is newly-marked here.
    assert resp.json() == {"queued": True, "count": 0}
    assert len(calls) == 1
    assert calls[0]["count"] == 2  # the job still receives both matching observations
    assert calls[0]["user_id"] == user.pk


def test_mark_all_as_seen_returns_count_of_unseen(
    client, observations_data, monkeypatch
):
    """count reports how many matching observations were unseen (N2)."""
    from dashboard.views import jobs

    monkeypatch.setattr(
        jobs.mark_many_observations_as_seen, "delay", lambda payload, user_id: None
    )

    user = observations_data["user"]
    for o in (observations_data["obs"], observations_data["obs_other_species"]):
        ObservationUnseen.objects.create(observation=o, user=user)
    client.force_login(user)
    resp = client.post(
        "/api/v2/observations/mark-as-viewed/",
        data={"status": "all"},
        content_type="application/json",
    )
    assert resp.status_code == 200
    assert resp.json() == {"queued": True, "count": 2}


def test_mark_all_as_seen_respects_species_filter(
    client, observations_data, monkeypatch
):
    """A species filter narrows the queryset that gets handed to the job."""
    from dashboard.views import jobs

    captured: dict = {}

    def fake_delay(filters_payload, user_id):
        rebuilt = observations_for_filters(FiltersQuery(**filters_payload), user)
        captured["ids"] = sorted(rebuilt.values_list("pk", flat=True))

    monkeypatch.setattr(jobs.mark_many_observations_as_seen, "delay", fake_delay)

    user = observations_data["user"]
    species = observations_data["species"]
    target_obs = observations_data["obs"]
    other_obs = observations_data["obs_other_species"]

    client.force_login(user)
    resp = client.post(
        "/api/v2/observations/mark-as-viewed/",
        data={"speciesIds": [species.pk]},
        content_type="application/json",
    )

    assert resp.status_code == 200
    assert captured["ids"] == [target_obs.pk]
    assert other_obs.pk not in captured["ids"]


# ---------------------------------------------------------------------------
# Shared error schemas (PR1)
# ---------------------------------------------------------------------------


def test_detail_error_out_schema_shape():
    """DetailErrorOut wraps a single human-readable string."""
    from dashboard.api_v2_schemas import DetailErrorOut

    obj = DetailErrorOut(detail="Something went wrong")
    assert obj.detail == "Something went wrong"


def test_validation_error_out_schema_shape():
    """ValidationErrorOut carries a top-level detail and a per-field errors map."""
    from dashboard.api_v2_schemas import ValidationErrorOut

    obj = ValidationErrorOut(
        detail="Validation failed",
        errors={"speciesIds": ["At least one species must be selected"]},
    )
    assert obj.detail == "Validation failed"
    assert obj.errors == {"speciesIds": ["At least one species must be selected"]}


# ---------------------------------------------------------------------------
# SPA-only namespace (PR3)
# ---------------------------------------------------------------------------


def test_api_v2_spa_instance_exists_and_is_marked_internal():
    """The SPA helper API is a separate NinjaAPI marked as non-public."""
    from ninja import NinjaAPI

    from dashboard.api_v2 import api_v2, api_v2_spa

    assert isinstance(api_v2_spa, NinjaAPI)
    # Distinct namespace so django-ninja does not raise at startup.
    assert api_v2_spa.urls_namespace == "api-v2-spa"
    assert api_v2.urls_namespace != api_v2_spa.urls_namespace
    # Description warns consumers it is not part of the public contract.
    assert "not part of the public API contract" in api_v2_spa.description


def test_spa_openapi_schema_is_served_and_marked_internal(client):
    """The SPA helper API serves its own OpenAPI schema at /api/v2/spa/."""
    resp = client.get("/api/v2/spa/openapi.json")
    assert resp.status_code == 200
    schema = resp.json()
    assert "not part of the public API contract" in schema["info"]["description"]


def test_page_fragment_returns_html_under_spa_namespace(client):
    """page-fragments is served under /api/v2/spa/ and returns rendered HTML."""
    # Set all three language fields so the result is locale-independent
    # (an empty language falls back to English).
    PageFragment.objects.create(
        identifier="welcome_text",
        content_en="# Hello",
        content_nl="# Hello",
        content_fr="# Hello",
    )
    resp = client.get("/api/v2/spa/page-fragments/welcome_text/")
    assert resp.status_code == 200
    assert "Hello" in resp.json()["html"]


def test_page_fragment_missing_returns_empty_html_under_spa_namespace(client):
    """A missing fragment yields {"html": ""} rather than a 404."""
    resp = client.get("/api/v2/spa/page-fragments/does_not_exist/")
    assert resp.status_code == 200
    assert resp.json()["html"] == ""


def test_relocated_endpoints_gone_from_public_namespace(client, alert_data):
    """The four in-scope endpoints (3 relocated, 1 deleted) no longer answer under /api/v2/.

    suggest-name returns 422 (not 404) because Ninja matches the path against
    the existing /alerts/{alert_id}/ route with "suggest-name" as a non-integer
    param - this is expected Ninja validation behaviour, not a successful response.
    """
    alert = alert_data["alert"]
    client.login(username="alertuser", password="12345")

    # suggest-name is gone; Ninja returns 422 (param type mismatch on {alert_id})
    # rather than 404 because /alerts/{alert_id}/ still exists. Assert a 4xx
    # client error (not == 422) so the test survives a future route change, while
    # still failing on a 2xx (endpoint accidentally re-added) or a 5xx server error.
    suggest_status = client.get("/api/v2/alerts/suggest-name/").status_code
    assert 400 <= suggest_status < 500, (
        f"suggest-name should return a client error on the public namespace "
        f"(got {suggest_status})"
    )

    # as-filters was deleted (dead code), so it is gone from the public surface too.
    assert client.get(f"/api/v2/alerts/{alert.pk}/as-filters/").status_code == 404
    assert (
        client.post(
            "/api/v2/news/mark-visited/", content_type="application/json"
        ).status_code
        == 404
    )
    assert client.get("/api/v2/page-fragments/welcome_text/").status_code == 404


def test_public_schema_excludes_relocated_endpoints(client):
    """The public /api/v2/ OpenAPI paths no longer mention the in-scope endpoints.

    django-ninja renders the full mount prefix into the path keys, so they look
    like /api/v2/alerts/. The anchor assertion below guards against a future
    ninja change to that format silently making the exclusion checks vacuous.
    """
    resp = client.get("/api/v2/openapi.json")
    assert resp.status_code == 200
    public_paths = set(resp.json()["paths"].keys())

    # Anchor: a known public endpoint must be present in the expected key format.
    assert "/api/v2/alerts/" in public_paths

    assert "/api/v2/alerts/suggest-name/" not in public_paths
    assert (
        "/api/v2/alerts/{alert_id}/as-filters/" not in public_paths
    )  # deleted entirely
    assert "/api/v2/news/mark-visited/" not in public_paths
    assert "/api/v2/page-fragments/{identifier}/" not in public_paths


def test_spa_schema_includes_relocated_endpoints(client):
    """The SPA schema is where the three relocated endpoints now live.

    django-ninja renders the full mount prefix into the SPA schema's path keys,
    so each path starts with /api/v2/spa/.
    """
    resp = client.get("/api/v2/spa/openapi.json")
    assert resp.status_code == 200
    spa_paths = set(resp.json()["paths"].keys())

    assert "/api/v2/spa/alerts/suggest-name/" in spa_paths
    assert "/api/v2/spa/news/mark-visited/" in spa_paths
    assert "/api/v2/spa/page-fragments/{identifier}/" in spa_paths
    # as-filters was deleted, not relocated - it must NOT reappear here.
    assert "/api/v2/spa/alerts/{alert_id}/as-filters/" not in spa_paths


# ---------------------------------------------------------------------------
# Typed response schemas (PR2)
# ---------------------------------------------------------------------------


def test_simple_dict_out_schemas_shapes():
    """The small status/value schemas carry exactly one typed field each."""
    from dashboard.api_v2_schemas import (
        AlertNameSuggestionOut,
        OkOut,
        PageFragmentOut,
        QueuedOut,
    )

    assert QueuedOut(queued=True, count=0).queued is True
    assert OkOut(ok=True).ok is True
    assert PageFragmentOut(html="<p>hi</p>").html == "<p>hi</p>"
    assert AlertNameSuggestionOut(name="My alert #1").name == "My alert #1"


def test_geojson_feature_collection_schema_shape():
    """The FeatureCollection schema nests features (type + features, no crs)."""
    from dashboard.api_v2_schemas import (
        GeoJSONFeatureCollectionOut,
        GeoJSONFeatureOut,
    )

    fc = GeoJSONFeatureCollectionOut(
        type="FeatureCollection",
        features=[
            GeoJSONFeatureOut(
                type="Feature",
                id=1,
                properties={"pk": "1"},
                geometry={
                    "type": "Polygon",
                    "coordinates": [[[0, 0], [0, 1], [1, 1], [0, 0]]],
                },
            )
        ],
    )
    assert fc.type == "FeatureCollection"
    assert fc.features[0].geometry["type"] == "Polygon"
    # Django 5.x dropped the non-standard crs member (RFC 7946).
    assert "crs" not in fc.model_dump()


def test_area_geojson_response_is_unchanged_after_typing(client, area_endpoints_data):
    """Typing the response with a Schema must not drop keys (e.g. the feature id).

    The endpoint output must remain byte-identical to Django's raw geojson
    serializer output.
    """
    from django.core.serializers import serialize

    area = area_endpoints_data["area"]
    client.login(username="owner", password="pass")

    resp = client.get(f"/api/v2/areas/{area.pk}/geojson/")
    assert resp.status_code == 200

    expected = json.loads(serialize("geojson", [area], srid=4326))
    assert resp.json() == expected
    # Guard the feature id, which a naive schema would drop.
    assert "id" in resp.json()["features"][0]


# ---------------------------------------------------------------------------
# API token authentication (B1)
# ---------------------------------------------------------------------------


def test_token_write_works_without_csrf(observation_detail_data):
    """A Bearer-token write succeeds even under strict CSRF (token path skips CSRF)."""
    from django.test import Client

    user = observation_detail_data["user"]
    obs = observation_detail_data["obs"]
    _, raw = ApiToken.create_for(user, "test")
    csrf_client = Client(enforce_csrf_checks=True)
    resp = csrf_client.post(
        f"/api/v2/observations/{obs.stable_id}/mark-as-viewed/",
        HTTP_AUTHORIZATION=f"Bearer {raw}",
    )
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}


def test_session_write_still_requires_csrf(observation_detail_data):
    """A cookie-auth write with no CSRF token is still rejected (session stays protected)."""
    from django.test import Client

    user = observation_detail_data["user"]
    obs = observation_detail_data["obs"]
    csrf_client = Client(enforce_csrf_checks=True)
    csrf_client.force_login(user)
    resp = csrf_client.post(f"/api/v2/observations/{obs.stable_id}/mark-as-viewed/")
    assert resp.status_code == 403


def test_invalid_token_returns_401(client, observation_detail_data):
    """A present-but-invalid bearer token returns 401, not a confusing CSRF 403."""
    obs = observation_detail_data["obs"]
    resp = client.post(
        f"/api/v2/observations/{obs.stable_id}/mark-as-viewed/",
        HTTP_AUTHORIZATION="Bearer not-a-real-token",
    )
    assert resp.status_code == 401


def test_token_acts_as_its_owner(client, alert_data):
    """A token authenticates as its owning user (acts-as-user, not scoped)."""
    user = alert_data["user"]
    sp1 = alert_data["sp1"]
    _, raw = ApiToken.create_for(user, "t")
    resp = client.post(
        "/api/v2/alerts/",
        data={"name": "Via token", "speciesIds": [sp1.pk]},
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {raw}",
    )
    assert resp.status_code == 201
    assert Alert.objects.get(name="Via token").user == user


def test_token_last_used_at_is_updated(client, observation_detail_data):
    obs = observation_detail_data["obs"]
    user = observation_detail_data["user"]
    token, raw = ApiToken.create_for(user, "t")
    assert token.last_used_at is None
    client.post(
        f"/api/v2/observations/{obs.stable_id}/mark-as-viewed/",
        HTTP_AUTHORIZATION=f"Bearer {raw}",
    )
    token.refresh_from_db()
    assert token.last_used_at is not None


def test_token_last_used_at_is_not_rewritten_on_every_request(
    client, observation_detail_data
):
    """last_used_at is a coarse "is this token alive" signal: a script hitting
    the API in a loop must not turn every request into a write. Within the
    window the stored value is kept; past it, it is refreshed."""
    token, raw = ApiToken.create_for(observation_detail_data["user"], "t")
    recent = timezone.now() - datetime.timedelta(minutes=1)
    ApiToken.objects.filter(pk=token.pk).update(last_used_at=recent)

    client.get("/api/v2/profile/", HTTP_AUTHORIZATION=f"Bearer {raw}")
    token.refresh_from_db()
    assert token.last_used_at == recent

    stale = timezone.now() - datetime.timedelta(minutes=30)
    ApiToken.objects.filter(pk=token.pk).update(last_used_at=stale)
    client.get("/api/v2/profile/", HTTP_AUTHORIZATION=f"Bearer {raw}")
    token.refresh_from_db()
    assert token.last_used_at > stale


def test_token_of_inactive_user_returns_401(client, observation_detail_data):
    """Deactivating an account must revoke its API access, as it does for
    sessions: session auth drops inactive users in authenticate(), and token
    auth must not be the back door around that."""
    user = observation_detail_data["user"]
    token, raw = ApiToken.create_for(user, "t")
    user.is_active = False
    user.save()

    resp = client.get("/api/v2/profile/", HTTP_AUTHORIZATION=f"Bearer {raw}")

    assert resp.status_code == 401
    token.refresh_from_db()
    assert token.last_used_at is None  # a refused request is not a use


def test_token_works_again_once_user_is_reactivated(client, observation_detail_data):
    user = observation_detail_data["user"]
    _, raw = ApiToken.create_for(user, "t")
    user.is_active = False
    user.save()
    assert (
        client.get("/api/v2/profile/", HTTP_AUTHORIZATION=f"Bearer {raw}").status_code
        == 401
    )

    user.is_active = True
    user.save()

    assert (
        client.get("/api/v2/profile/", HTTP_AUTHORIZATION=f"Bearer {raw}").status_code
        == 200
    )


# --- token management endpoints ---


def test_api_token_create_returns_raw_once_then_authenticates(client, auth_data):
    user = auth_data["user"]
    client.force_login(user)
    resp = client.post(
        "/api/v2/api-tokens/",
        data={"name": "my laptop"},
        content_type="application/json",
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["name"] == "my laptop"
    assert "token" in body and body["token"]  # raw token returned once
    assert body["prefix"] and body["token"].startswith(body["prefix"])
    # The returned raw token actually authenticates.
    raw = body["token"]
    me = client.get("/api/v2/profile/", HTTP_AUTHORIZATION=f"Bearer {raw}")
    assert me.status_code == 200


def test_api_token_create_requires_a_name(client, auth_data):
    """A token name is mandatory: empty/whitespace/missing -> 422."""
    client.force_login(auth_data["user"])
    for bad in ("", "   "):
        resp = client.post(
            "/api/v2/api-tokens/",
            data={"name": bad},
            content_type="application/json",
        )
        assert resp.status_code == 422, bad
    # A missing name field is also rejected (schema-required).
    resp = client.post("/api/v2/api-tokens/", data={}, content_type="application/json")
    assert resp.status_code == 422


def test_api_token_list_never_exposes_the_key(client, auth_data):
    user = auth_data["user"]
    ApiToken.create_for(user, "a")
    client.force_login(user)
    resp = client.get("/api/v2/api-tokens/")
    assert resp.status_code == 200
    rows = resp.json()
    assert len(rows) == 1
    assert "token" not in rows[0]
    assert set(rows[0]) == {"id", "name", "prefix", "createdAt", "lastUsedAt"}


def test_api_token_list_requires_auth(client):
    assert client.get("/api/v2/api-tokens/").status_code == 401


def test_api_token_delete_revokes(client, observation_detail_data):
    user = observation_detail_data["user"]
    obs = observation_detail_data["obs"]
    token, raw = ApiToken.create_for(user, "t")
    client.force_login(user)
    resp = client.delete(f"/api/v2/api-tokens/{token.pk}/")
    assert resp.status_code == 204
    # The revoked token no longer authenticates.
    after = client.post(
        f"/api/v2/observations/{obs.stable_id}/mark-as-viewed/",
        HTTP_AUTHORIZATION=f"Bearer {raw}",
    )
    assert after.status_code == 401


def test_api_token_cannot_delete_another_users_token(client, auth_data):
    User = get_user_model()
    owner = auth_data["user"]
    other = User.objects.create_user(username="other2", password="x", email="o2@e.com")
    token, _ = ApiToken.create_for(owner, "t")
    client.force_login(other)
    resp = client.delete(f"/api/v2/api-tokens/{token.pk}/")
    assert resp.status_code == 404
    assert ApiToken.objects.filter(pk=token.pk).exists()


# --- OpenAPI error-response completeness ---
#
# The view code can return implicit error responses (401 on auth failure, 403 on
# a session write missing its CSRF token, 404 on a missing/not-owned object). We
# declare these in each endpoint's `response=` map so the public OpenAPI schema
# is honest about them. The runtime behaviours are exercised by the tests above;
# these guard that the *schema* keeps advertising them. Status keys are ints, and
# every one of these error responses uses the DetailErrorOut envelope.
#
# Paths are relative to the API root (no /api/v2 prefix), matching the schema.
ERROR_RESPONSE_EXPECTATIONS = [
    ("/species/", "post", {401, 403}),
    ("/areas/{area_id}/geojson/", "get", {403, 404}),
    ("/areas/", "post", {401, 403, 409}),
    ("/areas/from-file/", "post", {401, 403, 409}),
    ("/areas/{area_id}/", "patch", {401, 403, 404, 409}),
    ("/areas/{area_id}/", "delete", {401, 403, 404}),
    ("/observations/mark-as-viewed/", "post", {401, 403}),
    ("/observations/{stable_id}/", "get", {404}),
    ("/observations/{stable_id}/comments/", "post", {401, 403, 404}),
    ("/observations/{stable_id}/mark-as-viewed/", "post", {401, 403, 404}),
    ("/observations/{stable_id}/mark-as-not-viewed/", "post", {401, 403, 404}),
    ("/alerts/", "get", {401}),
    ("/alerts/", "post", {401, 403}),
    ("/alerts/{alert_id}/", "get", {401, 404}),
    ("/alerts/{alert_id}/", "put", {401, 403, 404}),
    ("/alerts/{alert_id}/", "delete", {401, 403, 404}),
    ("/auth/password-change/", "post", {401, 403}),
    ("/profile/", "get", {401}),
    ("/profile/", "put", {401, 403}),
    ("/account/", "delete", {401, 403}),
    ("/api-tokens/", "get", {401}),
    ("/api-tokens/", "post", {401, 403}),
    ("/api-tokens/{token_id}/", "delete", {401, 403, 404}),
]


@pytest.mark.parametrize("path, method, expected_codes", ERROR_RESPONSE_EXPECTATIONS)
def test_openapi_declares_error_responses(path, method, expected_codes):
    """Each endpoint's OpenAPI entry advertises its error responses as DetailErrorOut."""
    from dashboard.api_v2 import api_v2

    schema = api_v2.get_openapi_schema()
    responses = schema["paths"][f"/api/v2{path}"][method]["responses"]
    declared = set(responses.keys())
    assert (
        expected_codes <= declared
    ), f"{method.upper()} {path} missing {expected_codes - declared} in OpenAPI"
    for code in expected_codes:
        ref = responses[code]["content"]["application/json"]["schema"]["$ref"]
        assert ref.endswith(
            "/DetailErrorOut"
        ), f"{method.upper()} {path} response {code} should be DetailErrorOut, got {ref}"


# --- /api/v2/alert-templates/ ---


@pytest.fixture()
def template_data():
    from dashboard.models import AlertTemplate

    User = get_user_model()
    op = User.objects.create_user(username="op", password="12345", email="op@e.com")
    sp = Species.objects.create(name="Procambarus fallax", gbif_taxon_key=8879526)
    alert = Alert.objects.create(
        name="seed", user=op, email_notifications_frequency="N"
    )
    alert.species.add(sp)
    tpl = AlertTemplate.create_from_alert(alert, created_by=op)
    tpl.name_en = "Amphibians near X"
    tpl.name_fr = "Amphibiens pres de X"
    tpl.name_nl = "Amfibieen bij X"
    tpl.description_en = "All amphibians within 50 km"
    tpl.save()
    return {"op": op, "sp": sp, "template": tpl}


def test_templates_list_requires_auth(client):
    response = client.get("/api/v2/alert-templates/")
    assert response.status_code == 401


def test_templates_list_returns_flat_language_fields(client, template_data):
    client.login(username="op", password="12345")
    response = client.get("/api/v2/alert-templates/")
    assert response.status_code == 200
    row = response.json()[0]
    assert row["nameEn"] == "Amphibians near X"
    assert row["nameFr"] == "Amphibiens pres de X"
    assert row["nameNl"] == "Amfibieen bij X"
    assert row["descriptionEn"] == "All amphibians within 50 km"
    assert row["speciesIds"] == [template_data["sp"].pk]
    assert "speciesDetails" in row
    # alert-only fields are absent
    assert "emailNotificationsFrequency" not in row
    assert "notViewedCount" not in row


def test_templates_list_returns_names_for_every_language(client, template_data):
    """names and descriptions have one entry per site language (nb included),
    so the template cards show the active language with no code per language."""
    tpl = template_data["template"]
    tpl.name_nb = "Amfibier naer X"
    tpl.save()
    client.login(username="op", password="12345")
    row = client.get("/api/v2/alert-templates/").json()[0]
    assert row["names"] == _every_language(
        en="Amphibians near X",
        fr="Amphibiens pres de X",
        nl="Amfibieen bij X",
        nb="Amfibier naer X",
    )
    assert row["descriptions"] == _every_language(en="All amphibians within 50 km")


def test_templates_list_respects_display_order(client):
    """The list is ordered by the operator-configured display_order (Meta.ordering),
    regardless of creation order - this is the order the carousel renders."""
    from dashboard.models import AlertTemplate

    User = get_user_model()
    op = User.objects.create_user(username="op", password="12345", email="op@e.com")
    sp = Species.objects.create(name="Procambarus fallax", gbif_taxon_key=8879526)

    def make_template(order):
        alert = Alert.objects.create(
            name=f"seed-{order}", user=op, email_notifications_frequency="N"
        )
        alert.species.add(sp)
        tpl = AlertTemplate.create_from_alert(alert, created_by=op)
        tpl.display_order = order
        tpl.save()
        return tpl

    # Create out of order; the endpoint must return them sorted by display_order.
    t30 = make_template(30)
    t10 = make_template(10)
    t20 = make_template(20)

    client.login(username="op", password="12345")
    response = client.get("/api/v2/alert-templates/")
    assert response.status_code == 200
    ids = [row["id"] for row in response.json()]
    assert ids == [t10.pk, t20.pk, t30.pk]


# --- POST /api/v2/alerts/from-template/ ---


def test_from_template_creates_independent_alert(client, template_data):
    op = template_data["op"]
    tpl = template_data["template"]
    client.login(username="op", password="12345")
    payload = json.dumps(
        {"templateId": tpl.pk, "name": "My copy", "emailNotificationsFrequency": "D"}
    )
    response = client.post(
        "/api/v2/alerts/from-template/", payload, content_type="application/json"
    )
    assert response.status_code == 201
    data = response.json()
    assert data["name"] == "My copy"
    assert data["emailNotificationsFrequency"] == "D"
    assert data["speciesIds"] == [template_data["sp"].pk]
    created = Alert.objects.get(pk=data["id"])
    assert created.user == op
    assert created.created_from_template == tpl


def test_from_template_duplicate_name_returns_422(client, template_data):
    tpl = template_data["template"]
    client.login(username="op", password="12345")
    # "seed" already exists as an alert name for this user (from the fixture)
    payload = json.dumps({"templateId": tpl.pk, "name": "seed"})
    response = client.post(
        "/api/v2/alerts/from-template/", payload, content_type="application/json"
    )
    assert response.status_code == 422
    assert "Validation failed" == response.json()["detail"]


def test_from_template_requires_auth(client, template_data):
    tpl = template_data["template"]
    payload = json.dumps({"templateId": tpl.pk, "name": "x"})
    response = client.post(
        "/api/v2/alerts/from-template/", payload, content_type="application/json"
    )
    assert response.status_code == 401


def test_from_template_unknown_template_returns_404(client, template_data):
    client.login(username="op", password="12345")
    payload = json.dumps({"templateId": 999999, "name": "x"})
    response = client.post(
        "/api/v2/alerts/from-template/", payload, content_type="application/json"
    )
    assert response.status_code == 404


# --- POST /api/v2/spa/alerts/{id}/publish-as-template/ ---


def test_publish_as_template_forbidden_for_non_superuser(client, alert_data):
    alert = alert_data["alert"]
    client.login(username="alertuser", password="12345")  # not a superuser
    response = client.post(f"/api/v2/spa/alerts/{alert.pk}/publish-as-template/")
    assert response.status_code == 403


def test_publish_as_template_creates_template_for_superuser(client, alert_data):
    from dashboard.models import AlertTemplate

    User = get_user_model()
    op = User.objects.create_superuser(
        username="root", password="12345", email="r@e.com"
    )
    alert = alert_data["alert"]  # owned by alertuser; a superuser may promote any alert
    client.login(username="root", password="12345")
    response = client.post(f"/api/v2/spa/alerts/{alert.pk}/publish-as-template/")
    assert response.status_code == 201
    tpl = AlertTemplate.objects.get(pk=response.json()["id"])
    assert tpl.created_by == op
    assert set(tpl.species.all()) == set(alert.species.all())


def test_publish_as_template_requires_auth(client, alert_data):
    alert = alert_data["alert"]
    response = client.post(f"/api/v2/spa/alerts/{alert.pk}/publish-as-template/")
    assert response.status_code == 401


# ---------------------------------------------------------------------------
# Area visibility on alerts and templates. An alert may only reference areas
# its user can see (public, or their own); area ids are sequential so a
# foreign private area is trivially guessable, and even without the geometry
# its filtering effect would leak. A template must only reference public
# areas since every user copies it.
# ---------------------------------------------------------------------------


@pytest.fixture
def area_visibility_data(alert_data):
    poly = _square_4326(4.30, 50.80, 4.40, 50.90)
    return {
        **alert_data,
        "public_area": Area.objects.create(name="Public", mpoly=poly),
        "own_area": Area.objects.create(
            name="Mine", mpoly=poly, owner=alert_data["user"]
        ),
        "foreign_area": Area.objects.create(
            name="Theirs", mpoly=poly, owner=alert_data["other_user"]
        ),
    }


def _alert_payload(d, area):
    return {"name": "Area check", "speciesIds": [d["sp1"].pk], "areaIds": [area.pk]}


def test_alert_create_rejects_foreign_private_area(client, area_visibility_data):
    d = area_visibility_data
    client.login(username="alertuser", password="12345")
    response = client.post(
        "/api/v2/alerts/",
        data=_alert_payload(d, d["foreign_area"]),
        content_type="application/json",
    )
    assert response.status_code == 422
    assert "areas" in response.json()["errors"]
    assert not Alert.objects.filter(name="Area check").exists()


def test_alert_update_rejects_foreign_private_area(client, area_visibility_data):
    d = area_visibility_data
    client.login(username="alertuser", password="12345")
    response = client.put(
        f"/api/v2/alerts/{d['alert'].pk}/",
        data=_alert_payload(d, d["foreign_area"]),
        content_type="application/json",
    )
    assert response.status_code == 422
    assert "areas" in response.json()["errors"]
    d["alert"].refresh_from_db()
    assert d["alert"].areas.count() == 0


@pytest.mark.parametrize("area_key", ["public_area", "own_area"])
def test_alert_create_accepts_visible_areas(client, area_visibility_data, area_key):
    d = area_visibility_data
    client.login(username="alertuser", password="12345")
    response = client.post(
        "/api/v2/alerts/",
        data=_alert_payload(d, d[area_key]),
        content_type="application/json",
    )
    assert response.status_code == 201
    assert response.json()["areaIds"] == [d[area_key].pk]


def test_publish_as_template_refuses_alert_with_private_area(
    client, area_visibility_data
):
    from dashboard.models import AlertTemplate

    d = area_visibility_data
    d["alert"].areas.add(d["own_area"])
    get_user_model().objects.create_superuser(
        username="root", password="12345", email="r@e.com"
    )
    client.login(username="root", password="12345")
    response = client.post(f"/api/v2/spa/alerts/{d['alert'].pk}/publish-as-template/")
    assert response.status_code == 422
    assert "areas" in response.json()["errors"]
    assert AlertTemplate.objects.count() == 0


def test_publish_as_template_accepts_alert_with_public_area(
    client, area_visibility_data
):
    from dashboard.models import AlertTemplate

    d = area_visibility_data
    d["alert"].areas.add(d["public_area"])
    get_user_model().objects.create_superuser(
        username="root", password="12345", email="r@e.com"
    )
    client.login(username="root", password="12345")
    response = client.post(f"/api/v2/spa/alerts/{d['alert'].pk}/publish-as-template/")
    assert response.status_code == 201
    assert list(AlertTemplate.objects.get().areas.all()) == [d["public_area"]]


def test_create_from_template_with_private_area_is_rejected(
    client, area_visibility_data
):
    """Defense in depth: a template that somehow references a private area
    (created through the ORM or the admin) must not copy it into another
    user's alert."""
    from dashboard.models import AlertTemplate

    d = area_visibility_data
    tpl = AlertTemplate.objects.create(name="leaky", created_by=d["other_user"])
    tpl.species.add(d["sp1"])
    tpl.areas.add(d["foreign_area"])
    client.login(username="alertuser", password="12345")
    response = client.post(
        "/api/v2/alerts/from-template/",
        data={
            "templateId": tpl.pk,
            "name": "From leaky",
            "emailNotificationsFrequency": "N",
        },
        content_type="application/json",
    )
    assert response.status_code == 422
    assert "areas" in response.json()["errors"]
    assert not Alert.objects.filter(name="From leaky").exists()


# ---------------------------------------------------------------------------
# GET /api/v2/observations/species-breakdown/
# ---------------------------------------------------------------------------


@pytest.fixture
def breakdown_data():
    """Three observations of species A, one of species B - both on the same
    dataset. A second dataset carries its own species (species C) so tests
    can exercise the dataset filter without disturbing the A/B counts the
    other tests here rely on."""
    species_a = Species.objects.create(
        name="Procambarus fallax",
        gbif_taxon_key=8879526,
        vernacular_name_en="Marbled crayfish",
        vernacular_name_nl="Marmerkreeft",
        vernacular_name_fr="Ecrevisse marbree",
    )
    species_b = Species.objects.create(
        name="Vespa velutina",
        gbif_taxon_key=1311477,
        vernacular_name_en="Asian hornet",
        vernacular_name_nl="Aziatische hoornaar",
        vernacular_name_fr="Frelon asiatique",
    )
    species_c = Species.objects.create(
        name="Herpestes javanicus",
        gbif_taxon_key=4265185,
        vernacular_name_en="Small Indian mongoose",
        vernacular_name_nl="Kleine mangoeste",
        vernacular_name_fr="Mangouste indienne",
    )
    dataset = Dataset.objects.create(
        name="Test dataset",
        gbif_dataset_key="4fa7b334-ce0d-4e88-aaae-2e0c138d049e",
    )
    dataset_2 = Dataset.objects.create(
        name="Second test dataset",
        gbif_dataset_key="8b1730c5-7e0b-4b8a-9a1a-8f6e6c2f9b7d",
    )
    basis_of_record = BasisOfRecord.objects.create(name="HUMAN_OBSERVATION")
    di = DataImport.objects.create(
        start=datetime.datetime(2024, 1, 1, tzinfo=datetime.timezone.utc)
    )
    for i in range(3):
        Observation.objects.create(
            gbif_id=f"b{i}",
            occurrence_id=f"occ:b{i}",
            species=species_a,
            source_dataset=dataset,
            date=datetime.date(2024, 1, 15),
            data_import=di,
            initial_data_import=di,
            basis_of_record=basis_of_record,
        )
    Observation.objects.create(
        gbif_id="b3",
        occurrence_id="occ:b3",
        species=species_b,
        source_dataset=dataset,
        date=datetime.date(2024, 6, 20),
        data_import=di,
        initial_data_import=di,
        basis_of_record=basis_of_record,
    )
    Observation.objects.create(
        gbif_id="b4",
        occurrence_id="occ:b4",
        species=species_c,
        source_dataset=dataset_2,
        # Deliberately before the 2024-05-01 cutoff used by the date-filter
        # test below, so that test's expectations stay unaffected by this
        # dataset's addition.
        date=datetime.date(2024, 2, 1),
        data_import=di,
        initial_data_import=di,
        basis_of_record=basis_of_record,
    )
    return {
        "species_a": species_a,
        "species_b": species_b,
        "species_c": species_c,
        "dataset": dataset,
        "dataset_2": dataset_2,
    }


def test_species_breakdown_empty_returns_empty_list(client):
    """No observations at all: an empty list, not an error."""
    response = client.get(reverse("api-v2:observations_species_breakdown"))
    assert response.status_code == 200
    assert response.json() == []


def test_species_breakdown_counts_and_order(client, breakdown_data):
    """Entries are ranked by count descending; ties (here species B and C,
    both at 1) fall back to species_id ascending, matching creation order."""
    response = client.get(reverse("api-v2:observations_species_breakdown"))
    payload = response.json()
    assert [(e["scientificName"], e["count"]) for e in payload] == [
        ("Procambarus fallax", 3),
        ("Vespa velutina", 1),
        ("Herpestes javanicus", 1),
    ]


def test_species_breakdown_entry_shape(client, breakdown_data):
    """Each entry carries the id, the scientific name, all three vernacular
    columns in the right fields, and the count - the fields SpeciesBreakdown.vue
    reads. The fixture species carry distinct per-language vernacular names, so
    an fr/nl transposition in the response builder would fail this."""
    response = client.get(reverse("api-v2:observations_species_breakdown"))
    payload = response.json()
    entry = next(e for e in payload if e["scientificName"] == "Procambarus fallax")
    assert set(entry) == {
        "id",
        "scientificName",
        "vernacularNameEn",
        "vernacularNameNl",
        "vernacularNameFr",
        "vernacularNames",
        "count",
    }
    assert entry["vernacularNameEn"] == "Marbled crayfish"
    assert entry["vernacularNameNl"] == "Marmerkreeft"
    assert entry["vernacularNameFr"] == "Ecrevisse marbree"


def test_species_breakdown_respects_species_filter(client, breakdown_data):
    """A species filter narrows the breakdown to that species."""
    species_b = breakdown_data["species_b"]
    response = client.get(
        reverse("api-v2:observations_species_breakdown"),
        {"speciesIds": species_b.pk},
    )
    assert [(e["scientificName"], e["count"]) for e in response.json()] == [
        ("Vespa velutina", 1)
    ]


def test_species_breakdown_respects_date_filter(client, breakdown_data):
    """A date range narrows the breakdown. Species B is the only June record."""
    response = client.get(
        reverse("api-v2:observations_species_breakdown"),
        {"startDate": "2024-05-01"},
    )
    assert [(e["scientificName"], e["count"]) for e in response.json()] == [
        ("Vespa velutina", 1)
    ]


def test_species_breakdown_respects_dataset_filter(client, breakdown_data):
    """A dataset filter narrows the breakdown to species observed in that
    dataset. Species C is the only one on the second dataset."""
    dataset_2 = breakdown_data["dataset_2"]
    response = client.get(
        reverse("api-v2:observations_species_breakdown"),
        {"datasetIds": dataset_2.pk},
    )
    assert [(e["scientificName"], e["count"]) for e in response.json()] == [
        ("Herpestes javanicus", 1)
    ]


def test_species_breakdown_species_with_no_matches_is_absent(client, breakdown_data):
    """A species with zero matching observations does not appear at all,
    rather than appearing with count 0."""
    response = client.get(
        reverse("api-v2:observations_species_breakdown"),
        {"startDate": "2024-05-01"},
    )
    assert "Procambarus fallax" not in [e["scientificName"] for e in response.json()]


# ---------------------------------------------------------------------------
# GET /api/v2/observations/dataset-breakdown/
# ---------------------------------------------------------------------------


def test_dataset_breakdown_empty_returns_empty_list(client):
    """No observations at all: an empty list, not an error."""
    response = client.get(reverse("api-v2:observations_dataset_breakdown"))
    assert response.status_code == 200
    assert response.json() == []


def test_dataset_breakdown_counts_and_order(client, breakdown_data):
    """Entries are ranked by count descending: four observations on the first
    dataset, one on the second."""
    response = client.get(reverse("api-v2:observations_dataset_breakdown"))
    assert [(e["name"], e["count"]) for e in response.json()] == [
        ("Test dataset", 4),
        ("Second test dataset", 1),
    ]


def test_dataset_breakdown_entry_shape(client, breakdown_data):
    """Each entry carries the id, name, GBIF key and count - the fields
    DatasetBreakdown.vue reads."""
    response = client.get(reverse("api-v2:observations_dataset_breakdown"))
    entry = next(e for e in response.json() if e["name"] == "Test dataset")
    assert set(entry) == {"id", "name", "gbifDatasetKey", "count"}
    assert entry["id"] == breakdown_data["dataset"].pk
    assert entry["gbifDatasetKey"] == "4fa7b334-ce0d-4e88-aaae-2e0c138d049e"


def test_dataset_breakdown_respects_species_filter(client, breakdown_data):
    """A species filter narrows the breakdown to the datasets that species is
    observed in, with only that species' observations counted."""
    response = client.get(
        reverse("api-v2:observations_dataset_breakdown"),
        {"speciesIds": breakdown_data["species_b"].pk},
    )
    assert [(e["name"], e["count"]) for e in response.json()] == [("Test dataset", 1)]


def test_dataset_breakdown_dataset_with_no_matches_is_absent(client, breakdown_data):
    """A dataset with zero matching observations does not appear at all,
    rather than appearing with count 0. Only the first dataset has a June
    record."""
    response = client.get(
        reverse("api-v2:observations_dataset_breakdown"),
        {"startDate": "2024-05-01"},
    )
    assert [(e["name"], e["count"]) for e in response.json()] == [("Test dataset", 1)]


def test_species_breakdown_respects_unseen_status_filter(client, breakdown_data):
    """status=notViewed (the external vocabulary for the internal "unseen"
    state - see api_status_to_internal) restricts the breakdown to the
    requesting user's unseen rows. This is the only filter that joins a
    per-user table, so it is worth its own test."""
    User = get_user_model()
    user = User.objects.create_user(username="breakdown_user", password="pw")
    # Exactly one of the three Procambarus observations is unseen for them.
    unseen_obs = Observation.objects.filter(species=breakdown_data["species_a"]).first()
    ObservationUnseen.objects.create(observation=unseen_obs, user=user)

    client.force_login(user)
    response = client.get(
        reverse("api-v2:observations_species_breakdown"), {"status": "notViewed"}
    )
    assert [(e["scientificName"], e["count"]) for e in response.json()] == [
        ("Procambarus fallax", 1)
    ]


# ---------------------------------------------------------------------------
# An area filter naming no existing area matches no observation, in every
# area filter mode. Inside mode gets this for free from the area-parts join;
# approaching/both must not crash on the empty union of areas.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "query",
    [
        "?areaIds=999999",
        "?areaIds=999999&areaFilterMode=approaching&approachingDistanceKm=10",
        "?areaIds=999999&areaFilterMode=both&approachingDistanceKm=10",
    ],
)
def test_counter_with_unknown_area_returns_zero(client, observations_data, query):
    response = client.get(reverse("api-v2:observations_counter") + query)
    assert response.status_code == 200
    assert response.json() == {"count": 0}


# ---------------------------------------------------------------------------
# Aggregates under an area filter: the area-parts join yields one row per
# matching part, so an observation inside two overlapping areas (or on a shared
# ST_Subdivide edge) appears twice. Grouped counts must count distinct
# observations, like the counter endpoint and the map tiles already do.
# ---------------------------------------------------------------------------


def _square_4326(x0, y0, x1, y1):
    return MultiPolygon(
        Polygon(((x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)), srid=4326),
        srid=4326,
    )


@pytest.fixture
def overlapping_areas_data():
    species = Species.objects.create(name="Overlapus testus", gbif_taxon_key=9999201)
    dataset = Dataset.objects.create(
        name="Overlap dataset", gbif_dataset_key="dddd0000-0000-1111-2222-333344445555"
    )
    basis_of_record = BasisOfRecord.objects.create(name="HUMAN_OBSERVATION_OVERLAP")
    di = DataImport.objects.create(
        start=datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc)
    )
    obs = Observation.objects.create(
        gbif_id="ov1",
        occurrence_id="occ:ov1",
        species=species,
        source_dataset=dataset,
        date=datetime.date(2026, 3, 5),
        data_import=di,
        initial_data_import=di,
        basis_of_record=basis_of_record,
        location=Point(4.35, 50.85, srid=4326),
    )
    area_1 = Area.objects.create(
        name="Overlap A", mpoly=_square_4326(4.30, 50.80, 4.40, 50.90)
    )
    # Overlaps area_1, and the observation sits in the overlap
    area_2 = Area.objects.create(
        name="Overlap B", mpoly=_square_4326(4.32, 50.82, 4.42, 50.92)
    )
    return {"species": species, "obs": obs, "area_1": area_1, "area_2": area_2}


def test_histogram_counts_each_observation_once_under_overlapping_area_filter(
    client, overlapping_areas_data
):
    d = overlapping_areas_data
    query = f"?areaIds={d['area_1'].pk}&areaIds={d['area_2'].pk}"
    response = client.get(reverse("api-v2:observations_histogram") + query)
    assert response.status_code == 200
    assert response.json() == [{"year": 2026, "month": 3, "count": 1}]


def test_species_breakdown_counts_each_observation_once_under_overlapping_area_filter(
    client, overlapping_areas_data
):
    d = overlapping_areas_data
    query = f"?areaIds={d['area_1'].pk}&areaIds={d['area_2'].pk}"
    response = client.get(reverse("api-v2:observations_species_breakdown") + query)
    assert response.status_code == 200
    rows = response.json()
    assert [(row["id"], row["count"]) for row in rows] == [(d["species"].pk, 1)]


# --- Observation images ---

# A real occurrence and image (riparias/gbif-alert#430). The thumbnail URL below
# was checked against the live GBIF image cache, which keys a media item on the
# md5 of its identifier.
REAL_GBIF_ID = "6320328664"
REAL_IMAGE_IDENTIFIER = (
    "https://inaturalist-open-data.s3.amazonaws.com/photos/589310386/original.jpg"
)
REAL_THUMBNAIL_URL = (
    "https://api.gbif.org/v1/image/cache/200x/occurrence/6320328664"
    "/media/1b45d464452e771d224e541d5e9994ff"
)


def _add_image(obs, identifier="https://example.org/a.jpg", **fields):
    return ObservationImage.objects.create(
        observation=obs, identifier=identifier, **fields
    )


def test_observation_detail_images(client, observations_data):
    """All images, in import order, each with a GBIF-cache thumbnail and the
    fields needed to credit and link back to the source."""
    obs = observations_data["obs"]
    obs.gbif_id = REAL_GBIF_ID
    obs.save()
    _add_image(
        obs,
        identifier=REAL_IMAGE_IDENTIFIER,
        references="https://www.inaturalist.org/photos/589310386",
        license="http://creativecommons.org/licenses/by-nc/4.0/",
        attribution="Marleen 61",
    )
    _add_image(obs, identifier="https://example.org/second.jpg")

    images = client.get(f"/api/v2/observations/{obs.stable_id}/").json()["images"]

    assert images[0] == {
        "thumbnailUrl": REAL_THUMBNAIL_URL,
        "originalUrl": REAL_IMAGE_IDENTIFIER,
        "sourceUrl": "https://www.inaturalist.org/photos/589310386",
        "attribution": "Marleen 61",
        "license": "http://creativecommons.org/licenses/by-nc/4.0/",
    }
    assert [i["originalUrl"] for i in images] == [
        REAL_IMAGE_IDENTIFIER,
        "https://example.org/second.jpg",
    ]


def test_observation_detail_without_images(client, observations_data):
    obs = observations_data["obs"]
    data = client.get(f"/api/v2/observations/{obs.stable_id}/").json()
    assert data["images"] == []


def test_observations_list_first_image(client, observations_data):
    """Each row carries its first image (import order), or null."""
    obs = observations_data["obs"]
    obs.gbif_id = REAL_GBIF_ID
    obs.save()
    _add_image(obs, identifier=REAL_IMAGE_IDENTIFIER, attribution="Marleen 61")
    _add_image(obs, identifier="https://example.org/second.jpg")

    items = {
        i["id"]: i
        for i in client.get(reverse("api-v2:observations_list")).json()["items"]
    }

    first = items[obs.pk]["firstImage"]
    assert first["thumbnailUrl"] == REAL_THUMBNAIL_URL
    assert first["originalUrl"] == REAL_IMAGE_IDENTIFIER
    assert first["attribution"] == "Marleen 61"
    assert items[observations_data["obs_other_species"].pk]["firstImage"] is None


def test_observations_list_images_cost_one_query(client, observations_data):
    """First images are fetched for the whole page at once, whatever the number
    of observations - or images - on it."""
    url = reverse("api-v2:observations_list")
    _add_image(observations_data["obs"])
    with CaptureQueriesContext(connection) as one_with_images:
        client.get(url)

    for n in range(5):
        _add_image(
            observations_data["obs_other_species"], f"https://example.org/{n}.jpg"
        )
    with CaptureQueriesContext(connection) as both_with_images:
        client.get(url)

    assert len(both_with_images.captured_queries) == len(
        one_with_images.captured_queries
    )


def test_observation_detail_image_count_does_not_add_queries(client, observations_data):
    """Building each image's thumbnail URL must not fetch its observation again."""
    obs = observations_data["obs"]
    url = f"/api/v2/observations/{obs.stable_id}/"
    _add_image(obs)
    with CaptureQueriesContext(connection) as one_image:
        client.get(url)

    for n in range(5):
        _add_image(obs, f"https://example.org/{n}.jpg")
    with CaptureQueriesContext(connection) as six_images:
        client.get(url)

    assert len(six_images.captured_queries) == len(one_image.captured_queries)


# --- Gallery ---


def _with_photo(obs, identifier="https://example.org/a.jpg", **fields):
    """Give obs a photo the way the import does: the image and the flag."""
    _add_image(obs, identifier, **fields)
    Observation.objects.filter(pk=obs.pk).update(has_images=True)


def test_gallery_leaves_out_observations_without_photos(client, observations_data):
    obs = observations_data["obs"]
    _with_photo(obs)

    data = client.get(reverse("api-v2:observations_gallery")).json()

    assert data["count"] == 1
    assert [i["stableId"] for i in data["items"]] == [obs.stable_id]


def test_gallery_is_newest_first(client, observations_data):
    d = observations_data
    _with_photo(d["obs_other_species"])  # 2024-03-09
    _with_photo(d["obs"])  # 2024-03-10

    items = client.get(reverse("api-v2:observations_gallery")).json()["items"]

    assert [i["stableId"] for i in items] == [
        d["obs"].stable_id,
        d["obs_other_species"].stable_id,
    ]


def test_gallery_item_carries_species_date_and_first_photo(client, observations_data):
    obs = observations_data["obs"]
    obs.gbif_id = REAL_GBIF_ID
    obs.save()
    _with_photo(obs, REAL_IMAGE_IDENTIFIER, attribution="Marleen 61")
    _add_image(obs, "https://example.org/second.jpg")

    item = client.get(reverse("api-v2:observations_gallery")).json()["items"][0]

    assert set(item) == {
        "stableId",
        "scientificName",
        "vernacularNameEn",
        "vernacularNameNl",
        "vernacularNameFr",
        "vernacularNames",
        "date",
        "image",
    }
    assert item["stableId"] == obs.stable_id
    assert item["scientificName"] == "Procambarus fallax"
    assert item["vernacularNameEn"] == "marbled crayfish"
    assert item["date"] == "2024-03-10"
    assert item["image"] == {
        "thumbnailUrl": REAL_THUMBNAIL_URL,
        "originalUrl": REAL_IMAGE_IDENTIFIER,
        "sourceUrl": "",
        "attribution": "Marleen 61",
        "license": "",
    }


def test_gallery_applies_the_filters(client, observations_data):
    d = observations_data
    _with_photo(d["obs"])
    _with_photo(d["obs_other_species"])

    data = client.get(
        reverse("api-v2:observations_gallery") + f"?speciesIds={d['other_species'].pk}"
    ).json()

    assert data["count"] == 1
    assert [i["stableId"] for i in data["items"]] == [d["obs_other_species"].stable_id]


def test_gallery_pages(client, observations_data):
    d = observations_data
    _with_photo(d["obs"])
    _with_photo(d["obs_other_species"])

    data = client.get(
        reverse("api-v2:observations_gallery") + "?page=2&pageSize=1"
    ).json()

    assert data["count"] == 2
    assert [i["stableId"] for i in data["items"]] == [d["obs_other_species"].stable_id]


@pytest.mark.parametrize("query", ["pageSize=0", "pageSize=101", "page=0"])
def test_gallery_rejects_invalid_paging(client, query):
    response = client.get(reverse("api-v2:observations_gallery") + f"?{query}")
    assert response.status_code == 400


def test_gallery_counts_each_observation_once_under_overlapping_area_filter(
    client, overlapping_areas_data
):
    d = overlapping_areas_data
    _with_photo(d["obs"])

    data = client.get(
        reverse("api-v2:observations_gallery")
        + f"?areaIds={d['area_1'].pk}&areaIds={d['area_2'].pk}"
    ).json()

    assert data["count"] == 1
    assert len(data["items"]) == 1


def test_gallery_photos_cost_one_query(client, observations_data):
    """As in the list, first photos are fetched for the whole page at once,
    whatever the number of observations - or photos - on it."""
    url = reverse("api-v2:observations_gallery")
    _with_photo(observations_data["obs"])
    with CaptureQueriesContext(connection) as one_with_photos:
        client.get(url)

    _with_photo(observations_data["obs_other_species"])
    for n in range(5):
        _add_image(
            observations_data["obs_other_species"], f"https://example.org/{n}.jpg"
        )
    with CaptureQueriesContext(connection) as both_with_photos:
        client.get(url)

    assert len(both_with_photos.captured_queries) == len(
        one_with_photos.captured_queries
    )
