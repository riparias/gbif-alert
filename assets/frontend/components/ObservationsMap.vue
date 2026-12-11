<script setup lang="ts">
import { ref, watch, onMounted, onUnmounted, markRaw } from "vue";
import { debounce } from "lodash";
import { useI18n } from "vue-i18n";
import { Collection, Map as OLMap } from "ol";
import ScaleLine from "ol/control/ScaleLine";
import VectorTileLayer from "ol/layer/VectorTile";
import VectorLayer from "ol/layer/Vector";
import LayerGroup from "ol/layer/Group";
import VectorTileSource from "ol/source/VectorTile";
import VectorSource from "ol/source/Vector";
import { MVT, GeoJSON } from "ol/format";
import { Style, Fill, Stroke, Circle as OLCircle, Text } from "ol/style";
import { scaleSequentialLog } from "d3-scale";
import { interpolateReds } from "d3-scale-chromatic";
import { hsl } from "d3-color";
import Slider from "primevue/slider";
import { encodeIdList } from "../utils/idLists";
import { useFiltersStore } from "../stores/filters";
import { useResultsStore } from "../stores/results";
import BaseMap from "./BaseMap.vue";
import type { Coordinate } from "ol/coordinate";
import { DETAILS_DRAWER_WIDTH, type MapObservation } from "./mapObservation";
import { useBreakpoint } from "../composables/useBreakpoint";
import { getNavConfig } from "../utils/navConfig";
import { useFillToViewportBottom } from "../composables/useFillToViewportBottom";

const { t } = useI18n();
// The observations under a click on the points layer, newest first. Empty
// when the click hit nothing.
const emit = defineEmits<{ select: [observations: MapObservation[]] }>();
// The observation open in the details drawer, highlighted on the map.
const props = defineProps<{ selectedStableId: string | null }>();
const { isMobile } = useBreakpoint();
const store = useFiltersStore();
const resultsStore = useResultsStore();

// --- Map config injected by Django (via nav_config_json template tag) ---

const mapCfg = getNavConfig().map;

// --- Controls ---

const opacity = ref<number>(0.8);

// --- DOM / component refs ---

const baseMapRef = ref<InstanceType<typeof BaseMap> | null>(null);

// Fill the page down to just above the footer rather than sitting at a fixed
// 480px, which left ~490px of dead space below the map on a tall screen. Never
// shorter than the old fixed height, so short viewports are unaffected.
// OpenLayers observes its own target and calls updateSize(), so nothing else
// has to react to the change.
const MIN_MAP_HEIGHT_PX = 480;
const mapHeight = useFillToViewportBottom(
    () => baseMapRef.value?.$el as HTMLElement | undefined,
    MIN_MAP_HEIGHT_PX,
);

// --- OL objects (kept outside Vue reactivity) ---

let olMap: OLMap | null = null;
let aggregatedLayer: VectorTileLayer | null = null;
let simpleLayer: VectorTileLayer | null = null;
const areasCollection = markRaw(new Collection<VectorLayer<any>>());

// --- Hex color scale state ---

const hexMin = ref<number>(1);
const hexMax = ref<number>(1);

// Same ramp as makeAggregatedStyleFn(): the log scale maps hexMin..hexMax
// linearly onto 0..1 of the interpolator, so this gradient matches it exactly.
const LEGEND_GRADIENT = `linear-gradient(to right, ${[0, 0.25, 0.5, 0.75, 1]
    .map((t) => interpolateReds(t))
    .join(", ")})`;

// Current view zoom, to hide the hexagon legend once points take over
const zoom = ref<number>(mapCfg.initialPosition.initialZoom);

// Zoom level at which layers switch from aggregated hexagons to individual points
const LAYER_SWITCH_ZOOM = 13;

// --- Helpers ---

// Build filter query string in the bracket format expected by the legacy internal-api endpoints:
// ?speciesIds[]=... (instead of the new API v2 format ?speciesIds=...). Ids use
// the same compact encoding as the v2 params (see utils/idLists) - it matters
// most here, since the layers refetch on every pan and zoom.
function buildLegacyParams(): string {
    const p = new URLSearchParams();
    const idLists: Record<string, number[]> = {
        "speciesIds[]": store.speciesIds,
        "datasetsIds[]": store.datasetIds,
        "areaIds[]": store.areaIds,
        "basisOfRecordIds[]": store.basisOfRecordIds,
        "initialDataImportIds[]": store.initialDataImportIds,
    };
    for (const [name, ids] of Object.entries(idLists)) {
        const encoded = encodeIdList(ids);
        if (encoded) p.set(name, encoded);
    }
    if (store.startDate) p.set("startDate", store.startDate);
    if (store.endDate) p.set("endDate", store.endDate);
    if (store.status) p.set("status", store.status);
    p.set("verifiedFilter", store.verifiedFilter);
    p.set("areaFilterMode", store.areaFilterMode);
    if (store.approachingDistanceKm !== null)
        p.set("approachingDistanceKm", String(store.approachingDistanceKm));
    return p.toString();
}

function legibleTextColor(fillColor: string): string {
    return hsl(fillColor).l > 0.5 ? "#000" : "#fff";
}

// Returns a style function that uses the current hexMin/hexMax to compute fill colors.
// Must be called fresh each time hexMin or hexMax changes.
function makeAggregatedStyleFn() {
    const scale = scaleSequentialLog(interpolateReds).domain([
        Math.max(hexMin.value, 1),
        Math.max(hexMax.value, 1),
    ]);
    return function (feature: any): Style {
        const count = feature.getProperties()["count"] as number;
        const fillColor = scale(count);
        return new Style({
            stroke: new Stroke({ color: "grey", width: 1 }),
            fill: new Fill({ color: fillColor }),
            text: new Text({
                text: count.toString(),
                fill: new Fill({ color: legibleTextColor(fillColor) }),
            }),
        });
    };
}

function createAggregatedLayer(): VectorTileLayer {
    const qs = buildLegacyParams();
    return new VectorTileLayer({
        source: new VectorTileSource({
            format: new MVT(),
            url: mapCfg.tileServerAggregatedUrlTemplate + (qs ? `?${qs}` : ""),
        }),
        style: makeAggregatedStyleFn(),
        opacity: opacity.value,
        maxZoom: LAYER_SWITCH_ZOOM,
    });
}

const POINT_STYLE = new Style({
    image: new OLCircle({ radius: 7, fill: new Fill({ color: "red" }) }),
});
// Bigger, with a white ring and a dark edge so it reads on any base layer, and
// drawn above the other points (several can share the location).
const SELECTED_POINT_STYLE = new Style({
    image: new OLCircle({
        radius: 11,
        fill: new Fill({ color: "red" }),
        stroke: new Stroke({ color: "#fff", width: 3 }),
    }),
    zIndex: 1,
});
const SELECTED_POINT_EDGE_STYLE = new Style({
    image: new OLCircle({ radius: 13, stroke: new Stroke({ color: "#1e293b", width: 1.5 }) }),
    zIndex: 1,
});

function createSimpleLayer(): VectorTileLayer {
    const qs = buildLegacyParams();
    return new VectorTileLayer({
        source: new VectorTileSource({
            // The observation's stable_id becomes the feature id (and leaves
            // the properties). Hit detection deduplicates on it, so a click
            // lists an observation once even when the map holds two copies of
            // it (e.g. from two loaded copies of a tile).
            format: new MVT({ idProperty: "stable_id" }),
            url: mapCfg.tileServerUrlTemplate + (qs ? `?${qs}` : ""),
        }),
        style: (feature) =>
            feature.getId() === props.selectedStableId
                ? [SELECTED_POINT_STYLE, SELECTED_POINT_EDGE_STYLE]
                : POINT_STYLE,
        opacity: opacity.value,
        minZoom: LAYER_SWITCH_ZOOM,
    });
}

async function loadHexMinMax(): Promise<void> {
    const p = new URLSearchParams(buildLegacyParams());
    p.set("zoom", String(mapCfg.zoomLevelMinMaxQuery));
    try {
        const resp = await fetch(`${mapCfg.minMaxOccPerHexagonUrl}?${p}`);
        if (resp.ok) {
            const data = await resp.json();
            hexMin.value = data.min ?? 1;
            hexMax.value = data.max ?? 1;
        }
    } catch {
        // Non-fatal: keep current scale values
    }
}

// Outline of a selected area. Two stacked strokes: a white casing under a solid
// blue line, so the boundary stays readable over anything below it - dark aerial
// tiles, the red hexagon ramp, or a cluster of red points. No fill, so it never
// hides the observations it contains.
const AREA_OUTLINE_STYLE = [
    new Style({ stroke: new Stroke({ color: "rgba(255, 255, 255, 0.9)", width: 6 }) }),
    new Style({ stroke: new Stroke({ color: "#0b6efd", width: 3 }) }),
];

async function refreshAreaOverlays(areaIds: number[]): Promise<void> {
    areasCollection.clear();
    for (const id of areaIds) {
        try {
            const resp = await fetch(`/api/v2/areas/${id}/geojson/`);
            if (!resp.ok) continue;
            const geojson = await resp.json();
            const source = new VectorSource({
                features: new GeoJSON().readFeatures(geojson, {
                    dataProjection: "EPSG:4326",
                    featureProjection: "EPSG:3857",
                }),
            });
            areasCollection.push(new VectorLayer({ source, style: AREA_OUTLINE_STYLE }));
        } catch {
            // Skip areas that fail to load (network error, deleted area, ...)
        }
    }
}

function replaceDataLayers(): void {
    if (!olMap) return;
    if (aggregatedLayer) olMap.removeLayer(aggregatedLayer);
    if (simpleLayer) olMap.removeLayer(simpleLayer);
    void loadHexMinMax();
    aggregatedLayer = markRaw(createAggregatedLayer());
    simpleLayer = markRaw(createSimpleLayer());
    olMap.addLayer(aggregatedLayer);
    olMap.addLayer(simpleLayer);
}

const debouncedRefresh = debounce(() => {
    replaceDataLayers();
    void refreshAreaOverlays(store.areaIds);
}, 300);

// The details drawer covers the right of the window (it is not modal here, so
// the map stays clickable). Pan so a clicked point that would end up under it
// lands in the middle of the part of the map left visible instead.
function keepClearOfDrawer(coordinate: Coordinate): void {
    if (!olMap || isMobile.value) return; // Full-width drawer: nothing stays visible
    const view = olMap.getView();
    const rem = parseFloat(getComputedStyle(document.documentElement).fontSize);
    const drawerWidth = Math.min(
        DETAILS_DRAWER_WIDTH.maxRem * rem,
        (DETAILS_DRAWER_WIDTH.maxVw / 100) * window.innerWidth,
    );
    const mapRect = olMap.getTargetElement().getBoundingClientRect();
    const visibleWidth = Math.min(mapRect.right, window.innerWidth - drawerWidth) - mapRect.left;
    const MARGIN_PX = 40;
    const pixelX = olMap.getPixelFromCoordinate(coordinate)[0];
    if (pixelX < visibleWidth - MARGIN_PX || visibleWidth < 2 * MARGIN_PX) return;

    const [centerX, centerY] = view.getCenter()!;
    view.animate({
        center: [centerX + (pixelX - visibleWidth / 2) * view.getResolution()!, centerY],
        duration: 300,
    });
}

// --- Watchers ---

// Restyle the points when another observation opens (or the drawer closes).
watch(
    () => props.selectedStableId,
    () => simpleLayer?.changed(),
);

// Refresh color scale when min/max arrives after an async load
watch([hexMin, hexMax], () => {
    aggregatedLayer?.setStyle(makeAggregatedStyleFn());
});

// Propagate opacity changes to both data layers
watch(opacity, (val) => {
    aggregatedLayer?.setOpacity(val);
    simpleLayer?.setOpacity(val);
});

// Replace data layers (and area overlays) when any filter changes
watch(store, debouncedRefresh, { deep: true });

// Same when an observation's seen/unseen status changes elsewhere (drawer
// close, etc.) - the map's tile-server output depends on the user's status
// filter, so a status change can affect what hexagons/points show up.
watch(() => resultsStore.statusEpoch, debouncedRefresh);

// --- Lifecycle ---

onMounted(() => {
    olMap = baseMapRef.value!.getOlMap()!;
    olMap.addControl(new ScaleLine());
    olMap.getView().on("change:resolution", () => {
        zoom.value = olMap!.getView().getZoom() ?? 0;
    });

    // Area outlines sit above everything else: the data layers carry no zIndex
    // (so 0), which keeps the boundary readable over hexagons and points alike.
    // The group is added once; refreshAreaOverlays() swaps its contents.
    olMap.addLayer(
        new LayerGroup({
            layers: areasCollection as unknown as Collection<any>,
            zIndex: 1000,
        }),
    );

    replaceDataLayers();
    void refreshAreaOverlays(store.areaIds);

    olMap.on("click", (evt) => {
        // Below the switch zoom the click lands on a hexagon, not on observations.
        if ((olMap!.getView().getZoom() ?? 0) < LAYER_SWITCH_ZOOM) return;

        // Restricted to the points layer: area outlines are features too.
        const features = olMap!.getFeaturesAtPixel(evt.pixel, {
            layerFilter: (layer) => layer === simpleLayer,
        });
        const observations = features.map((f) => {
            const props = f.getProperties();
            return {
                stableId: f.getId() as string,
                date: props["date"] as string,
                scientificName: props["scientific_name"] as string,
                vernacularName: (props["vernacular_name"] as string) || "",
            };
        });
        // YYYY-MM-DD sorts as a string.
        observations.sort((a, b) => b.date.localeCompare(a.date));
        emit("select", observations);
        if (observations.length > 0) keepClearOfDrawer(evt.coordinate);
    });
});

onUnmounted(() => {
    debouncedRefresh.cancel();
    // BaseMap handles olMap.setTarget(undefined) in its own onUnmounted
});
</script>

<template>
    <BaseMap
        ref="baseMapRef"
        :height="mapHeight"
        :initial-lon="mapCfg.initialPosition.initialLon"
        :initial-lat="mapCfg.initialPosition.initialLat"
        :initial-zoom="mapCfg.initialPosition.initialZoom"
    >
        <!-- Opacity slider added to the floating controls panel -->
        <template #extra-controls>
            <div class="opacity-row">
                <span class="opacity-label">{{ t("message.dataLayerOpacity") }}</span>
                <Slider v-model="opacity" :min="0" :max="1" :step="0.1" class="opacity-slider" />
            </div>
        </template>

        <div v-if="zoom < LAYER_SWITCH_ZOOM" class="hex-legend">
            <div class="hex-legend-title">{{ t("message.observationsPerHexagon") }}</div>
            <div class="hex-legend-ramp" :style="{ background: LEGEND_GRADIENT }" />
            <div class="hex-legend-labels">
                <span>{{ hexMin }}</span>
                <span>{{ hexMax }}</span>
            </div>
        </div>
    </BaseMap>
</template>

<style scoped>
/* Opacity control injected into the BaseMap floating controls panel via slot */
.opacity-row {
    display: flex;
    align-items: center;
    gap: 0.5rem;
}

.opacity-label {
    font-size: 0.78rem;
    white-space: nowrap;
    color: var(--p-text-color);
    flex-shrink: 0;
}

.opacity-slider {
    width: 80px;
}

/* Bottom-left, stacked above OL's ScaleLine. Same theme tokens as BaseMap's
   floating controls so it stays legible in dark mode. */
.hex-legend {
    position: absolute;
    left: 0.5rem;
    bottom: 2.5rem;
    z-index: 100;
    background: color-mix(in srgb, var(--p-content-background, #fff) 92%, transparent);
    border: 1px solid var(--p-content-border-color, #cbd5e1);
    border-radius: 6px;
    padding: 0.35rem 0.55rem;
    box-shadow: 0 1px 5px rgba(0, 0, 0, 0.22);
    color: var(--p-text-color);
    font-size: 0.72rem;
    white-space: nowrap;
    min-width: 150px;
}

.hex-legend-ramp {
    height: 10px;
    margin: 0.25rem 0 0.1rem;
    border: 1px solid grey;
}

.hex-legend-labels {
    display: flex;
    justify-content: space-between;
}
</style>
