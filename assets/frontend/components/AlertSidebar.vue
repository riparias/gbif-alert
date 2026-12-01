<script setup lang="ts">
import { computed, ref } from "vue";
import { useI18n } from "vue-i18n";
import { useRouter } from "vue-router";
import { useConfirm } from "primevue/useconfirm";
import { useToast } from "primevue/usetoast";
import Button from "primevue/button";
import InputText from "primevue/inputtext";
import Tag from "primevue/tag";
import SpeciesName from "./SpeciesName.vue";
import ObservationStatusToggle from "./ObservationStatusToggle.vue";
import { useAlertMeta } from "../composables/useAlertMeta";
import { useMarkAllAsViewed } from "../composables/useMarkAllAsViewed";
import { useDisplayLabels } from "../composables/useDisplayLabels";
import { pickVernacular } from "../utils/vernacular";
import { useResultsStore } from "../stores/results";
import { useFiltersStore } from "../stores/filters";
import { getCsrf } from "../utils/csrf";
import type { components } from "../types/api";
import { getNavConfig } from "../utils/navConfig";

type AlertOut = components["schemas"]["AlertOut"];

const props = defineProps<{
    alert: AlertOut;
}>();

const emit = defineEmits<{
    (e: "update:alert", alert: AlertOut): void;
}>();

const { t, locale } = useI18n();
const router = useRouter();
const isAuthenticated: boolean = getNavConfig().user.isAuthenticated;
const isSuperuser: boolean = getNavConfig().user.isSuperuser;
const confirm = useConfirm();
const toast = useToast();
const resultsStore = useResultsStore();
const filtersStore = useFiltersStore();
const publishing = ref(false);

const {
    speciesExpanded,
    tooManySpecies,
    visibleSpecies,
    areaDescription,
    SPECIES_COLLAPSE_THRESHOLD,
} = useAlertMeta(() => props.alert);
const { datasetName, basisOfRecordName } = useDisplayLabels();
const { confirmMarkAllAsViewed } = useMarkAllAsViewed();

function confirmDelete() {
    confirm.require({
        message: t("message.alertDeletionConfirmationMessage"),
        header: props.alert.name,
        acceptLabel: t("message.yesImSure"),
        rejectLabel: t("message.cancel"),
        accept: async () => {
            await fetch(`/api/v2/alerts/${props.alert.id}/`, {
                method: "DELETE",
                headers: { "X-CSRFToken": getCsrf() },
            });
            router.push("/my-alerts");
        },
    });
}

async function publishAsTemplate() {
    publishing.value = true;
    try {
        const res = await fetch(`/api/v2/spa/alerts/${props.alert.id}/publish-as-template/`, {
            method: "POST",
            headers: { "X-CSRFToken": getCsrf() },
        });
        toast.add({
            severity: res.status === 201 ? "success" : "error",
            summary:
                res.status === 201
                    ? t("message.templatePublished")
                    : t("message.templatePublishFailed"),
            life: 5000,
        });
    } finally {
        publishing.value = false;
    }
}

// --- GIS feed (a secret per-alert WFS URL, which also serves CSV/GeoJSON) ---

const feedBusy = ref(false);

function feedDownloadUrl(outputFormat: "csv" | "geojson"): string {
    return (
        `${props.alert.feedUrl}?SERVICE=WFS&VERSION=2.0.0&REQUEST=GetFeature` +
        `&TYPENAMES=app:observation&outputFormat=${outputFormat}`
    );
}

// POST turns the feed on, or replaces its URL when it is already on.
async function requestFeed() {
    feedBusy.value = true;
    try {
        const res = await fetch(`/api/v2/alerts/${props.alert.id}/feed/`, {
            method: "POST",
            headers: { "X-CSRFToken": getCsrf() },
        });
        if (res.ok) emit("update:alert", await res.json());
    } finally {
        feedBusy.value = false;
    }
}

function confirmRegenerateFeed() {
    confirm.require({
        message: t("message.feedRegenerateConfirm"),
        header: props.alert.name,
        acceptLabel: t("message.yesImSure"),
        rejectLabel: t("message.cancel"),
        accept: requestFeed,
    });
}

function confirmDisableFeed() {
    confirm.require({
        message: t("message.feedDisableConfirm"),
        header: props.alert.name,
        acceptLabel: t("message.yesImSure"),
        rejectLabel: t("message.cancel"),
        accept: async () => {
            feedBusy.value = true;
            try {
                const res = await fetch(`/api/v2/alerts/${props.alert.id}/feed/`, {
                    method: "DELETE",
                    headers: { "X-CSRFToken": getCsrf() },
                });
                if (res.ok) emit("update:alert", { ...props.alert, feedUrl: null });
            } finally {
                feedBusy.value = false;
            }
        },
    });
}

async function copyFeedUrl() {
    await navigator.clipboard?.writeText(props.alert.feedUrl ?? "").catch(() => {});
    toast.add({ severity: "success", summary: t("message.apiTokenCopied"), life: 2000 });
}

const formattedCount = computed(() =>
    resultsStore.loading && resultsStore.observationCount === 0
        ? "--"
        : resultsStore.observationCount.toLocaleString(),
);

const formattedSpeciesCount = computed(() =>
    resultsStore.loading && resultsStore.speciesCount === 0
        ? "--"
        : resultsStore.speciesCount.toLocaleString(),
);

const formattedDatasetsCount = computed(() =>
    resultsStore.loading && resultsStore.datasetsCount === 0
        ? "--"
        : resultsStore.datasetsCount.toLocaleString(),
);

function showSpeciesTab() {
    resultsStore.activeResultsTab = "species";
}

function showDatasetsTab() {
    resultsStore.activeResultsTab = "datasets";
}
</script>

<template>
    <div class="sidebar-panel">
        <!-- Alert name as heading -->
        <div class="sidebar-name">{{ alert.name }}</div>

        <!-- SPECIES section -->
        <div class="sidebar-section">
            <div class="sidebar-section-heading">
                <i class="pi pi-search" />{{ t("message.filterSectionWhat") }}
            </div>
            <ul class="species-list">
                <li v-for="sp in visibleSpecies" :key="sp.scientificName">
                    <SpeciesName
                        :scientific-name="sp.scientificName"
                        :vernacular-name="pickVernacular(sp, locale)"
                    />
                </li>
            </ul>
            <button
                v-if="tooManySpecies"
                class="expand-toggle"
                @click="speciesExpanded = !speciesExpanded"
            >
                <i :class="speciesExpanded ? 'pi pi-chevron-up' : 'pi pi-chevron-down'" />
                {{
                    speciesExpanded
                        ? t("message.showLess")
                        : `${alert.speciesDetails.length - SPECIES_COLLAPSE_THRESHOLD} ${t("message.more")}...`
                }}
            </button>
        </div>

        <!-- WHERE section -->
        <div class="sidebar-section">
            <div class="sidebar-section-heading">
                <i class="pi pi-map-marker" />{{ t("message.filterSectionWhere") }}
            </div>
            <div class="meta-row">
                <i class="pi pi-map-marker meta-icon" />
                <span :class="{ muted: !areaDescription }">
                    {{ areaDescription || t("message.everywhere") }}
                </span>
            </div>
        </div>

        <!-- DATASETS section (hidden when no datasets configured) -->
        <div v-if="alert.datasetIds.length > 0" class="sidebar-section">
            <div class="sidebar-section-heading">
                <i class="pi pi-database" />{{ t("message.dataset") }}
            </div>
            <div class="chips">
                <Tag
                    v-for="id in alert.datasetIds"
                    :key="id"
                    :value="datasetName(id)"
                    severity="secondary"
                    class="dataset-chip"
                />
            </div>
        </div>

        <!-- BASIS OF RECORD section (hidden when all) -->
        <div v-if="alert.basisOfRecordIds.length > 0" class="sidebar-section">
            <div class="sidebar-section-heading">
                <i class="pi pi-tag" />{{ t("message.basisOfRecord") }}
            </div>
            <div class="meta-row">
                <i class="pi pi-tag meta-icon" />
                <span>{{ alert.basisOfRecordIds.map(basisOfRecordName).join(", ") }}</span>
            </div>
        </div>

        <!-- STATUS section -->
        <div class="sidebar-section">
            <div class="sidebar-section-heading">
                <i class="pi pi-check-circle" />{{ t("message.filterSectionStatus") }}
            </div>
            <div v-if="alert.verifiedFilter !== 'all'" class="meta-row">
                <i class="pi pi-check-circle meta-icon" />
                <span>{{
                    alert.verifiedFilter === "verified"
                        ? t("message.verifiedOnly")
                        : t("message.unverifiedOnly")
                }}</span>
            </div>
            <div v-if="isAuthenticated" class="filter-group">
                <label>{{ t("message.observationStatus") }}</label>
                <ObservationStatusToggle />
                <Button
                    v-if="alert.notViewedCount > 0 && filtersStore.status !== 'viewed'"
                    :label="t('message.markAllAsViewed')"
                    icon="pi pi-check"
                    size="small"
                    outlined
                    class="mark-all-btn"
                    @click="confirmMarkAllAsViewed"
                />
            </div>
        </div>

        <!-- Stat block -->
        <div class="stat-block">
            <div class="stat-main">
                <span class="stat-count">{{ formattedCount }}</span>
                <span class="stat-label">{{ t("message.statObservationsLabel") }}</span>
            </div>
            <div class="stat-cards">
                <button type="button" class="stat-card stat-card-action" @click="showSpeciesTab">
                    <span class="stat-card-value"
                        ><i class="pi pi-list stat-card-icon" />{{ formattedSpeciesCount }}</span
                    >
                    <span class="stat-card-label">{{ t("message.statSpeciesLabel") }}</span>
                </button>
                <button type="button" class="stat-card stat-card-action" @click="showDatasetsTab">
                    <span class="stat-card-value"
                        ><i class="pi pi-database stat-card-icon" />{{
                            formattedDatasetsCount
                        }}</span
                    >
                    <span class="stat-card-label">{{ t("message.statDatasetsLabel") }}</span>
                </button>
            </div>
        </div>

        <!-- GIS / download section -->
        <div v-if="isAuthenticated" class="sidebar-section feed-section">
            <div class="sidebar-section-heading">
                <i class="pi pi-download" />{{ t("message.feedSectionTitle") }}
            </div>
            <p class="feed-text">{{ t("message.feedIntro") }}</p>
            <Button
                v-if="!alert.feedUrl"
                :label="t('message.feedEnable')"
                icon="pi pi-link"
                size="small"
                outlined
                class="action-btn"
                :loading="feedBusy"
                @click="requestFeed"
            />
            <template v-else>
                <div class="filter-group">
                    <label for="alert-feed-url">{{ t("message.feedUrlLabel") }}</label>
                    <div class="feed-url-row">
                        <InputText
                            id="alert-feed-url"
                            :model-value="alert.feedUrl"
                            readonly
                            size="small"
                            class="feed-url-input"
                            @focus="($event.target as HTMLInputElement).select()"
                        />
                        <Button
                            icon="pi pi-copy"
                            size="small"
                            severity="secondary"
                            :aria-label="t('message.copy')"
                            @click="copyFeedUrl"
                        />
                    </div>
                </div>
                <div class="feed-downloads">
                    <a :href="feedDownloadUrl('csv')" download
                        ><i class="pi pi-file" /> {{ t("message.feedDownloadCsv") }}</a
                    >
                    <a :href="feedDownloadUrl('geojson')" download
                        ><i class="pi pi-map" /> {{ t("message.feedDownloadGeoJson") }}</a
                    >
                </div>
                <p class="feed-text muted">{{ t("message.feedPrivacyNote") }}</p>
                <div class="feed-buttons">
                    <Button
                        :label="t('message.feedRegenerate')"
                        icon="pi pi-refresh"
                        size="small"
                        outlined
                        :disabled="feedBusy"
                        @click="confirmRegenerateFeed"
                    />
                    <Button
                        :label="t('message.feedDisable')"
                        icon="pi pi-times"
                        size="small"
                        severity="danger"
                        outlined
                        :disabled="feedBusy"
                        @click="confirmDisableFeed"
                    />
                </div>
            </template>
        </div>

        <!-- Edit / Delete buttons -->
        <div v-if="isAuthenticated" class="sidebar-actions">
            <Button
                :label="t('message.editThisAlert')"
                icon="pi pi-pencil"
                size="small"
                severity="secondary"
                class="action-btn"
                @click="router.push(`/edit-alert/${alert.id}`)"
            />
            <Button
                :label="t('message.deleteThisAlert')"
                icon="pi pi-trash"
                size="small"
                severity="danger"
                outlined
                class="action-btn"
                @click="confirmDelete"
            />
            <Button
                v-if="isSuperuser"
                :label="t('message.publishAsTemplate')"
                icon="pi pi-megaphone"
                size="small"
                severity="help"
                outlined
                class="action-btn"
                :loading="publishing"
                @click="publishAsTemplate"
            />
        </div>
    </div>
</template>

<style src="../styles/sidebar.css"></style>

<style scoped>
.sidebar-name {
    font-size: 0.95rem;
    font-weight: 700;
    color: #f1f5f9; /* slate-100 */
    line-height: 1.3;
    padding-bottom: 0.25rem;
    border-bottom: 1px solid #334155; /* slate-700 */
}

.stat-card-action {
    font: inherit;
    color: inherit;
    text-align: left;
    cursor: pointer;
}

.species-list {
    list-style: none;
    margin: 0;
    padding: 0;
    display: flex;
    flex-direction: column;
    gap: 0.2rem;
}

/*
 * SpeciesName renders inside a child component, so its inner <em> is not
 * reachable via plain scoped selectors - use :deep() to colour the text and
 * the dotted underline against the dark sidebar background.
 */
.species-list :deep(.species-name) {
    font-size: 0.82rem;
    color: #cbd5e1; /* slate-300 */
    text-decoration-color: #94a3b8; /* slate-400 */
}

.species-list :deep(.species-name em) {
    font-style: italic;
}

.expand-toggle {
    all: unset;
    cursor: pointer;
    font-size: 0.78rem;
    color: var(--p-primary-color);
    display: inline-flex;
    align-items: center;
    gap: 0.25rem;
}

.expand-toggle:hover {
    text-decoration: underline;
}

.meta-row {
    display: flex;
    align-items: flex-start;
    gap: 0.5rem;
    font-size: 0.82rem;
    color: #cbd5e1; /* slate-300 */
}

.meta-icon {
    flex-shrink: 0;
    color: #94a3b8; /* slate-400 */
    margin-top: 0.15rem;
    font-size: 0.78rem;
}

.muted {
    color: #94a3b8; /* slate-400 */
}

.chips {
    display: flex;
    flex-wrap: wrap;
    gap: 0.35rem;
}

.dataset-chip {
    font-size: 0.72rem;
}

.sidebar-actions {
    display: flex;
    flex-direction: column;
    gap: 0.5rem;
    padding-top: 0.5rem;
}

.action-btn {
    width: 100%;
    justify-content: center;
}

.feed-text {
    margin: 0;
    font-size: 0.78rem;
    line-height: 1.4;
    color: #cbd5e1; /* slate-300 */
}

.feed-url-row {
    display: flex;
    gap: 0.35rem;
}

.feed-url-input {
    flex: 1;
    min-width: 0;
    font-size: 0.75rem;
}

.feed-downloads {
    display: flex;
    flex-wrap: wrap;
    gap: 0.75rem;
    font-size: 0.8rem;
}

.feed-downloads a {
    color: var(--p-primary-color);
    text-decoration: none;
}

.feed-downloads a:hover {
    text-decoration: underline;
}

.feed-buttons {
    display: flex;
    gap: 0.5rem;
}

.feed-buttons > * {
    flex: 1;
}

.mark-all-btn {
    margin-top: 0.5rem;
    width: 100%;
    justify-content: center;
}
</style>
