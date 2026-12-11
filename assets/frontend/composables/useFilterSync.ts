import { onUnmounted, watch } from "vue";
import { useRoute, useRouter, type LocationQuery } from "vue-router";
import { debounce } from "lodash";
import { encodeIdList, decodeIdList } from "../utils/idLists";
import { useFiltersStore } from "../stores/filters";
import { getNavConfig } from "../utils/navConfig";

// Written to the URL when the visitor removes an area filter that was
// pre-selected by the instance (Area.is_default_home_filter). Without it,
// "no areaIds in the URL" would mean "the default", and clearing the filter
// could not survive a reload or be shared as a link. Mirrors the ?status=all
// opt-out used for authenticated users below.
const AREA_IDS_NONE = "none";

// Order-insensitive comparison: URL param order is not meaningful.
function sameIds(a: number[], b: number[]): boolean {
    if (a.length !== b.length) return false;
    const sortedB = [...b].sort();
    return [...a].sort().every((v, i) => v === sortedB[i]);
}

// --- Query parsing helpers ---

// Accepts both the compact spelling we now write (?speciesIds=1-350,402) and
// the one-param-per-id spelling of older bookmarks. Unparseable values (such
// as the AREA_IDS_NONE sentinel) drop out, as they did before.
function getIntArray(query: LocationQuery, key: string): number[] {
    const val = query[key];
    if (!val) return [];
    const arr = Array.isArray(val) ? val : [val];
    return arr.flatMap((v) => (typeof v === "string" ? decodeIdList(v) : []));
}

function getString(query: LocationQuery, key: string): string | null {
    const val = query[key];
    return typeof val === "string" ? val : null;
}

function getFloat(query: LocationQuery, key: string): number | null {
    const val = query[key];
    if (typeof val !== "string") return null;
    const n = parseFloat(val);
    return isNaN(n) ? null : n;
}

// --- Query building ---

type QueryRecord = Record<string, string | string[]>;

function buildQuery(
    store: ReturnType<typeof useFiltersStore>,
    isAuthenticated: boolean,
    defaultAreaIds: number[],
): QueryRecord {
    const q: QueryRecord = {};
    // Ids are written compactly (see utils/idLists): reloading the page sends
    // this query string to the server too, so a large selection would
    // otherwise overflow its request-line limit here as well.
    if (store.speciesIds.length) q.speciesIds = encodeIdList(store.speciesIds);
    if (store.datasetIds.length) q.datasetIds = encodeIdList(store.datasetIds);
    if (store.basisOfRecordIds.length) q.basisOfRecordIds = encodeIdList(store.basisOfRecordIds);
    // The instance default is the implicit value, so it stays out of the URL;
    // an empty selection has to be spelled out when a default exists.
    if (!sameIds(store.areaIds, defaultAreaIds)) {
        q.areaIds = store.areaIds.length ? encodeIdList(store.areaIds) : AREA_IDS_NONE;
    }
    if (store.initialDataImportIds.length)
        q.initialDataImportIds = encodeIdList(store.initialDataImportIds);
    if (store.startDate) q.startDate = store.startDate;
    if (store.endDate) q.endDate = store.endDate;
    if (isAuthenticated) {
        // For auth users "notViewed" is the default - omit it for a clean URL.
        // null means "all" - write explicitly so the user can bookmark/share it.
        if (store.status === null) q.status = "all";
        else if (store.status === "viewed") q.status = "viewed";
    } else {
        // For anonymous users null (all) is the default - omit it.
        // Explicit "viewed" or "notViewed" choices are written to the URL.
        if (store.status === "viewed") q.status = "viewed";
        else if (store.status === "notViewed") q.status = "notViewed";
    }
    if (store.verifiedFilter !== "all") q.verifiedFilter = store.verifiedFilter;
    if (store.areaFilterMode !== "inside") q.areaFilterMode = store.areaFilterMode;
    if (store.approachingDistanceKm !== null)
        q.approachingDistanceKm = String(store.approachingDistanceKm);
    return q;
}

// Compares a LocationQuery (from vue-router) with a plain query record.
// Arrays are order-insensitive since URL param order is not meaningful.
function queriesEqual(a: LocationQuery, b: QueryRecord): boolean {
    const aKeys = Object.keys(a).sort();
    const bKeys = Object.keys(b).sort();
    if (aKeys.join(",") !== bKeys.join(",")) return false;
    for (const k of aKeys) {
        const av = (Array.isArray(a[k]) ? a[k] : [a[k]]) as (string | null)[];
        const bv = (Array.isArray(b[k]) ? b[k] : [b[k]]) as string[];
        if ([...av].sort().join(",") !== [...bv].sort().join(",")) return false;
    }
    return true;
}

// --- Composable ---

export function useFilterSync(isAuthenticated: boolean = true): void {
    const route = useRoute();
    const router = useRouter();
    const store = useFiltersStore();
    const defaultAreaIds = getNavConfig().defaultAreaIds ?? [];

    // URL -> store: runs immediately on mount so the store is populated from the
    // URL before onMounted() fires (which triggers the first data load).
    // The watch source ignores ?obs= (the drawer's param): reassigning the store
    // on every drawer open would reload the list, histogram and map layers each
    // time, which is enough to hit the anonymous API rate limit while browsing
    // observations on the map.
    watch(
        () => {
            const { obs: _obs, ...filters } = route.query;
            return JSON.stringify(filters);
        },
        () => {
            const query = route.query;
            const status = getString(query, "status");
            const verified = getString(query, "verifiedFilter");
            const areaMode = getString(query, "areaFilterMode");

            store.speciesIds = getIntArray(query, "speciesIds");
            store.datasetIds = getIntArray(query, "datasetIds");
            store.basisOfRecordIds = getIntArray(query, "basisOfRecordIds");
            // Absent means "use the instance default"; present (including the
            // AREA_IDS_NONE sentinel, which parses to an empty list) is taken
            // literally as the visitor's own choice.
            store.areaIds =
                query.areaIds === undefined ? [...defaultAreaIds] : getIntArray(query, "areaIds");
            store.initialDataImportIds = getIntArray(query, "initialDataImportIds");
            store.startDate = getString(query, "startDate");
            store.endDate = getString(query, "endDate");
            // Auth users: "notViewed" is the default (no param); "all" in the URL means null.
            // Anonymous users: null (all) is the default (no param); "notViewed" must be explicit.
            if (isAuthenticated) {
                store.status =
                    status === "viewed" ? "viewed" : status === "all" ? null : "notViewed";
            } else {
                store.status =
                    status === "viewed" ? "viewed" : status === "notViewed" ? "notViewed" : null;
            }
            store.verifiedFilter =
                verified === "verified" || verified === "unverified" ? verified : "all";
            store.areaFilterMode =
                areaMode === "approaching" || areaMode === "both" ? areaMode : "inside";
            store.approachingDistanceKm = getFloat(query, "approachingDistanceKm");
        },
        { immediate: true },
    );

    // Store -> URL: debounced to avoid a router.replace on every keystroke.
    // Defaults (verifiedFilter=all, areaFilterMode=inside, empty arrays, null values)
    // are omitted so clean state produces a clean URL (?).
    // queriesEqual check prevents an infinite URL->store->URL cycle: when the URL
    // watch above updates the store with new array references but identical values,
    // the store watch fires but buildQuery() produces the same URL, so we skip
    // router.replace() and the cycle stops.
    const syncToUrl = debounce(() => {
        const q = buildQuery(store, isAuthenticated, defaultAreaIds);
        // NOTE: The ?obs= param is managed by ObservationsView's drawer, not by the filter
        // store. We carry it through verbatim so that changing a filter does not
        // close an open drawer. It is intentionally excluded from buildQuery() to
        // keep the filter/drawer concerns separate.
        const obsParam = route.query.obs;
        if (typeof obsParam === "string") q.obs = obsParam;
        if (!queriesEqual(route.query, q)) {
            router.replace({ query: q });
        }
    }, 300);

    watch(store, syncToUrl, { deep: true });

    // Drop a pending sync when the page this composable belongs to goes away.
    // Without this, a replace scheduled just before navigating fires ~300ms
    // later from a dead component. Because it carries a query but no path,
    // vue-router resolves it against whatever route is current when it fires -
    // so if the user clicks another link inside that window, the replace lands
    // on the route being left and supersedes the in-flight push: the click is
    // silently swallowed and they stay put with the filter query appended.
    onUnmounted(() => syncToUrl.cancel());
}
