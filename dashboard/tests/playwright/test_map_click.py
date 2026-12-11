"""A click on an observation on the map opens its details in the drawer.

It used to open a small popup listing species and GBIF ids, which then had to
be clicked again to reach the drawer (issue #429). Now the drawer opens at
once, and when several observations share the location it lists them all.
"""

import datetime

import mapbox_vector_tile
import pytest
from django.contrib.gis.geos import Point
from django.utils import timezone
from playwright.sync_api import Page, Request, Route, expect

from dashboard.models import BasisOfRecord, DataImport, Dataset, Observation, Species

LON, LAT = 5.09513, 50.48941
ZOOM = 15  # Past the zoom (13) where hexagons give way to individual points

# A point LONE_DLON west of the centre sits this many pixels left of it: Web
# Mercator x is linear in longitude, at 156543.03392 / 2**zoom metres a pixel.
LONE_DLON = -0.005
LONE_DX_PX = LONE_DLON * (20037508.34 / 180) / (156543.03392 / 2**ZOOM)

VIEWPORT_WIDTH, VIEWPORT_HEIGHT = 1600, 1000
DRAWER_WIDTH_PX = 720  # min(45rem, 95vw)
SETTLE_MS = 400  # See _click_until_drawer_shows


def _observation(name: str, date: datetime.date, lon: float, gbif_id: int) -> None:
    di = DataImport.objects.first() or DataImport.objects.create(start=timezone.now())
    Observation.objects.create(
        gbif_id=gbif_id,
        occurrence_id=str(gbif_id),
        species=Species.objects.create(name=name, gbif_taxon_key=gbif_id),
        date=date,
        data_import=di,
        initial_data_import=di,
        source_dataset=Dataset.objects.get_or_create(
            name="Test dataset", gbif_dataset_key="test-dataset-key"
        )[0],
        location=Point(lon, LAT, srid=4326),
        basis_of_record=BasisOfRecord.objects.get_or_create(name="HUMAN_OBSERVATION")[
            0
        ],
    )


@pytest.fixture
def map_on_stacked_point(settings, page: Page, live_server):
    """The index page, its map centred at point level on three stacked observations.

    Plus a fourth, alone, a little to the west. Returns the map's box once it
    has been laid out.
    """
    _observation("Species older", datetime.date(2024, 5, 1), LON, 1)
    _observation("Species newest", datetime.date(2025, 6, 1), LON, 2)
    _observation("Species middle", datetime.date(2024, 9, 1), LON, 3)
    _observation("Species alone", datetime.date(2023, 1, 1), LON + LONE_DLON, 4)
    settings.GBIF_ALERT = {
        **settings.GBIF_ALERT,
        "MAIN_MAP_CONFIG": {"initialZoom": ZOOM, "initialLat": LAT, "initialLon": LON},
    }
    page.set_viewport_size({"width": VIEWPORT_WIDTH, "height": VIEWPORT_HEIGHT})
    page.goto(live_server.url + "/")
    # Measured in one page-side call: the map can be remounted while the page
    # settles, and a locator resolved in one round-trip and measured in the
    # next may hit the discarded node (see test_map_height.py).
    box = page.wait_for_function(
        """() => {
        const r = document.querySelector(".base-map-wrapper")?.getBoundingClientRect();
        return r && r.height > 0 ? { x: r.x, y: r.y, width: r.width, height: r.height } : null;
    }"""
    ).json_value()
    return box


def _centre(box: dict) -> tuple[float, float]:
    return box["x"] + box["width"] / 2, box["y"] + box["height"] / 2


def _click_until_drawer_shows(page: Page, x: float, y: float, title: str) -> None:
    """Click the map at (x, y) until the drawer shows `title`.

    The points arrive asynchronously (and the layers load twice as the filters
    settle at boot), so the first click can land before there is anything to
    hit. A missed click at most closes the drawer, which makes retrying safe.

    Once it lands, give the map SETTLE_MS before the next click: OpenLayers
    reads two clicks within 250 ms as a double click and zooms in (even at two
    different spots), and the pan out from under the drawer takes 300 ms.
    """
    heading = page.locator(".p-drawer h2")
    for _ in range(20):
        page.mouse.click(x, y)
        try:
            expect(heading).to_contain_text(title, timeout=1_000)
            break
        except AssertionError:
            pass
    expect(heading).to_contain_text(title)
    page.wait_for_timeout(SETTLE_MS)


@pytest.mark.django_db(transaction=True)
def test_click_on_stacked_point_opens_newest_and_lists_the_others(
    page: Page, map_on_stacked_point
):
    """One click opens the newest observation and lists all three, newest first.

    No popup any more: what, where and when go straight to the drawer, and
    observations hidden under the same dot stay reachable from its list.
    """
    cx, cy = _centre(map_on_stacked_point)
    _click_until_drawer_shows(page, cx, cy, "Species newest")

    drawer = page.locator(".p-drawer")
    rows = drawer.locator(".map-siblings li")
    expect(rows).to_have_count(3)
    expect(rows.nth(0)).to_contain_text("Species newest")
    expect(rows.nth(1)).to_contain_text("Species middle")
    expect(rows.nth(2)).to_contain_text("Species older")
    expect(rows.nth(0).locator("button")).to_have_attribute("aria-current", "true")

    rows.nth(2).locator("button").click()
    expect(drawer.locator("h2")).to_contain_text("Species older")
    expect(rows.nth(2).locator("button")).to_have_attribute("aria-current", "true")
    expect(page.locator(".map-popup")).to_have_count(0)


@pytest.mark.django_db(transaction=True)
def test_clicked_point_pans_clear_of_the_drawer_and_map_stays_clickable(
    page: Page, map_on_stacked_point
):
    """The clicked point moves out from under the drawer; other points stay clickable.

    The drawer covers the right of the window, where the map centre usually is:
    without the pan, the point just opened would be hidden behind its own
    details. And the drawer is not modal, so the next point is one click away
    rather than close-then-click. Each of those clicks must reliably land on
    its point: with PrimeVue's click-outside close on, the drawer sometimes
    closed instead.
    """
    box = map_on_stacked_point
    cx, cy = _centre(box)
    drawer_left = VIEWPORT_WIDTH - DRAWER_WIDTH_PX
    assert cx > drawer_left, "setup: the stacked point must start under the drawer"

    _click_until_drawer_shows(page, cx, cy, "Species newest")

    # Panned to the middle of what the drawer leaves visible of the map.
    stacked_x = box["x"] + (min(box["x"] + box["width"], drawer_left) - box["x"]) / 2
    lone_x = stacked_x + LONE_DX_PX
    drawer = page.locator(".p-drawer")
    _click_until_drawer_shows(page, lone_x, cy, "Species alone")
    expect(drawer.locator(".map-siblings")).to_have_count(0)

    _click_until_drawer_shows(page, stacked_x, cy, "Species newest")
    expect(drawer.locator(".map-siblings li")).to_have_count(3)

    # An empty spot closes the drawer, as the popup used to close.
    page.mouse.click(box["x"] + 40, box["y"] + box["height"] - 60)
    expect(drawer).to_have_count(0)


def _serve_every_feature_twice(route: Route) -> None:
    """Pass a point tile through with each of its features repeated.

    PostGIS writes no feature ids, but the decoder reports them as 0: drop
    them, or the re-encoded tile would give every feature the same id.
    """
    response = route.fetch()
    layers = mapbox_vector_tile.decode(response.body())
    for layer in layers.values():
        for feature in layer["features"]:
            feature.pop("id", None)
        layer["features"] = layer["features"] * 2
    route.fulfill(
        response=response,
        body=mapbox_vector_tile.encode(
            [{"name": name, **layer} for name, layer in layers.items()]
        ),
    )


@pytest.mark.django_db(transaction=True)
def test_an_observation_found_twice_by_the_map_is_listed_once(
    page: Page, map_on_stacked_point
):
    """Two copies of one observation under the click make a single row.

    Reported while trying the branch: after some zooming and filtering, the
    list showed every observation at the location twice. The map had two
    features for each, and nothing tied them together. The features now carry
    the observation's stable_id as their id, which OpenLayers' hit detection
    deduplicates on. Doubling every feature of the tile stands in for whatever
    produced the second copy.
    """
    page.route("**/tiles/observations/*/*/*.mvt*", _serve_every_feature_twice)
    page.reload()
    cx, cy = _centre(map_on_stacked_point)
    _click_until_drawer_shows(page, cx, cy, "Species newest")

    rows = page.locator(".p-drawer .map-siblings li")
    expect(rows).to_have_count(3)


def _is_reload(url: str) -> bool:
    """Whether a request reloads results rather than one observation's details."""
    return (
        "/api/v2/observations/?" in url
        or "/api/v2/observations/histogram/" in url
        or "/api/v2/spa/user-status/" in url
        or ".mvt" in url
    )


@pytest.mark.django_db(transaction=True)
def test_browsing_observations_on_the_map_does_not_reload_the_results(
    page: Page, map_on_stacked_point
):
    """Opening, switching and closing observations fetches only their details.

    Reported on the devel instance: clicking from point to point as an
    anonymous visitor ended on "The results could not be loaded." Each open
    changed ?obs=, which the filter sync took for a filter change and answered
    by reloading the list, the histogram and the map tiles; each close then
    reloaded them again for a seen/unseen status anonymous visitors do not
    have. That burned through the 60 requests a minute an anonymous visitor
    gets, and the 429 replaced the results with the error.
    """
    box = map_on_stacked_point
    cx, cy = _centre(box)
    _click_until_drawer_shows(page, cx, cy, "Species newest")
    # Let the boot-time loads (and the pan's tile requests) finish first.
    page.wait_for_load_state("networkidle")

    requests: list[Request] = []

    def record(request: Request) -> None:
        requests.append(request)

    page.on("request", record)

    drawer = page.locator(".p-drawer")
    drawer.locator(".map-siblings li").nth(1).locator("button").click()
    expect(drawer.locator("h2")).to_contain_text("Species middle")
    page.wait_for_timeout(SETTLE_MS)
    page.mouse.click(box["x"] + 40, box["y"] + box["height"] - 60)
    expect(drawer).to_have_count(0)
    page.wait_for_load_state("networkidle")

    assert [r.url for r in requests if _is_reload(r.url)] == []
