// An observation as the map's points layer knows it: straight from the vector
// tile, enough to label it in a list without another request.
export interface MapObservation {
    stableId: string;
    date: string; // YYYY-MM-DD
    scientificName: string;
    vernacularName: string;
}

// Width of the observation details drawer on desktop, as min(maxRem, maxVw).
// The drawer is styled from it, and the map uses it to keep a clicked point
// out from under the drawer.
export const DETAILS_DRAWER_WIDTH = { maxRem: 45, maxVw: 95 };
