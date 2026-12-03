from io import BytesIO

from django import forms
from django.conf import settings
from django.contrib.admin import RelatedOnlyFieldListFilter
from django.contrib.auth.admin import UserAdmin as DjangoUserAdmin
from django.contrib.gis import admin
from django.urls import reverse
from django.utils.html import format_html
from import_export import resources  # type: ignore
from import_export.admin import ImportExportModelAdmin  # type: ignore
from modeltranslation.admin import TranslationAdmin  # type: ignore
from PIL import Image, ImageOps

from .models import (
    Species,
    Observation,
    DataImport,
    User,
    Dataset,
    BasisOfRecord,
    ObservationComment,
    Area,
    Alert,
    AlertTemplate,
    ApiToken,
    ObservationUnseen,
    MapBaseLayer,
    SentNotification,
    SiteIcon,
)

admin.site.site_header = f'{settings.GBIF_ALERT["SITE_NAME"]} administration'
# Adds the "Management commands" link (views/admin_commands.py). Set here, not by
# overriding admin/index.html: django.contrib.admin precedes dashboard in
# INSTALLED_APPS, so its own index template would win.
admin.site.index_template = "dashboard/admin_index.html"


@admin.register(User)
class GbifAlertUserAdmin(DjangoUserAdmin):
    fieldsets = DjangoUserAdmin.fieldsets + (  # type: ignore
        (
            "Custom fields",
            {
                "fields": ("last_visit_news_page", "language"),
            },
        ),
    )


class ObservationCommentCommentInline(admin.TabularInline):
    model = ObservationComment


class ObservationUnseenInline(admin.TabularInline):
    model = ObservationUnseen
    readonly_fields = ["user"]

    # Make that inline read-only
    def has_change_permission(self, request, obj=None):
        return False

    def has_add_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Observation)
class ObservationAdmin(admin.GISModelAdmin):
    list_display = ("stable_id", "date", "species", "source_dataset")
    list_filter = ["data_import", "species"]
    search_fields = ["stable_id"]
    inlines = [ObservationCommentCommentInline, ObservationUnseenInline]


class SpeciesResource(resources.ModelResource):
    class Meta:
        model = Species
        # Species.clean() requires at least one taxon key (legacy GBIF or COL).
        # That rule is only enforced when full_clean() actually runs - the admin
        # ModelForm calls it via _post_clean, and the v2 API calls it directly,
        # but django-import-export's own default (clean_model_instances=False)
        # skips it. Without this, a bulk CSV/XLSX import through the admin can
        # create a Species with no taxon key at all, which then blocks the next
        # import_observations run.
        clean_model_instances = True


@admin.register(Species)
class SpeciesAdmin(ImportExportModelAdmin, TranslationAdmin):  # type: ignore[misc]  # import-export mixin MRO vs ModelAdmin
    resource_class = SpeciesResource
    list_display = (
        "image_thumb",
        "name",
        "vernacular_name",
        "gbif_taxon_key",
        "gbif_col_taxon_key",
        "tag_list",
    )
    search_fields = ["name", "vernacular_name", "gbif_taxon_key", "gbif_col_taxon_key"]
    readonly_fields = ("image_preview", "image_source_type")
    fieldsets = (
        (
            None,
            {
                "fields": (
                    "name",
                    "vernacular_name",
                    "gbif_taxon_key",
                    "gbif_col_taxon_key",
                    "tags",
                )
            },
        ),
        (
            "Image",
            {
                "fields": (
                    "image_url",
                    "image_source_url",
                    "image_attribution",
                    "image_license",
                    "image_source_type",
                    "image_preview",
                )
            },
        ),
    )

    def tag_list(self, obj):
        return ", ".join(o.name for o in obj.tags.all())

    def image_thumb(self, obj):
        """Small lazy-loaded thumbnail for the changelist.

        loading="lazy" means only rows scrolled into view fetch their image, so
        a paginated list of species stays light in the browser (the Django
        response itself only emits img tags - it never fetches the images).
        """
        if obj.image_url:
            # Fixed box + object-fit:cover gives a uniform column regardless of
            # each source image's aspect ratio.
            return format_html(
                '<img src="{}" loading="lazy" '
                'style="width:48px;height:48px;object-fit:cover;border-radius:3px" />',
                obj.image_url,
            )
        return "-"

    image_thumb.short_description = "Image"  # type: ignore[attr-defined]

    def image_preview(self, obj):
        """Return an HTML img tag for the species image URL, or '-' if unset."""
        if obj.image_url:
            return format_html(
                '<img src="{}" style="max-height:80px" />', obj.image_url
            )
        return "-"

    image_preview.short_description = "Preview"  # type: ignore[attr-defined]

    def save_model(self, request, obj, form, change):
        # A hand-edited image URL becomes "manual" so the auto-populate command
        # never overwrites it; clearing the URL resets provenance.
        if "image_url" in form.changed_data:
            obj.image_source_type = (
                Species.ImageSourceType.MANUAL if obj.image_url else ""
            )
        super().save_model(request, obj, form, change)


@admin.register(DataImport)
class DataImportAdmin(admin.ModelAdmin):
    list_display = ("pk", "start", "imported_observations_counter")


@admin.register(Dataset)
class DatasetAdmin(admin.ModelAdmin):
    pass


@admin.register(BasisOfRecord)
class BasisOfRecordAdmin(admin.ModelAdmin):
    pass


@admin.register(Area)
class AreaAdmin(admin.GISModelAdmin):
    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related("tags")

    def tag_list(self, obj):
        return ", ".join(o.name for o in obj.tags.all())

    list_display = ("name", "owner", "is_default_home_filter", "tag_list")
    list_filter = ("is_default_home_filter",)


# Beware: the following action is mostly for debugging purposes and will send an email if the usual criteria are not
# met, for example:
# - no unseen observations for the alert
# - the alert is configured for no email notifications
# - a notification e-mail has already been sent recently
@admin.action(description="Send e-mail notifications now for selected alerts")  # type: ignore
def send_alert_notification_email(_modeladmin, _request, queryset):
    for alert in queryset:
        alert.send_notification_email()


@admin.register(Alert)
class AlertAdmin(admin.ModelAdmin):
    list_display = (
        "user",
        "name",
        "species_list",
        "datasets_list",
        "basis_of_record_list",
        "areas_list",
        "email_notifications_frequency",
    )
    list_select_related = ("user",)
    list_filter = ["user", "email_notifications_frequency"]
    # Not in list_display: the count is a full spatial query per alert (up to
    # seconds each), which made the list time out in production.
    readonly_fields = ("unseen_observations_count",)

    actions = [send_alert_notification_email]


@admin.register(SentNotification)
class SentNotificationAdmin(admin.ModelAdmin):
    """The log of sent notification emails, for reporting: append-only."""

    list_display = ("sent_at", "user", "alert", "observations_count")
    list_select_related = ("user", "alert")
    list_filter = [("user", RelatedOnlyFieldListFilter)]
    date_hierarchy = "sent_at"

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(AlertTemplate)
class AlertTemplateAdmin(TranslationAdmin):
    list_display = (
        "name",
        "species_summary",
        "areas_summary",
        "created_by",
        "created_at",
        "display_order",
    )
    list_filter = ["created_by"]
    filter_horizontal = ("species", "datasets", "basis_of_record_filters", "areas")
    readonly_fields = ("created_at", "updated_at")

    @admin.display(description="species")
    def species_summary(self, obj):
        return ", ".join(obj.species.order_by("name").values_list("name", flat=True))

    @admin.display(description="areas")
    def areas_summary(self, obj):
        return ", ".join(obj.areas.order_by("name").values_list("name", flat=True))


@admin.register(ObservationComment)
class ObservationCommentAdmin(admin.ModelAdmin):
    list_display = ("author", "observation")
    list_filter = ["author"]
    raw_id_fields = ("observation",)


@admin.register(ApiToken)
class ApiTokenAdmin(admin.ModelAdmin):
    """Read-only view of personal access tokens, with revocation (delete).

    Tokens cannot be created or edited here: the raw value is only shown once at
    creation through the API/SPA, so an admin-created token would be unusable.
    Deleting a token revokes it.
    """

    list_display = ("name", "user", "prefix", "created_at", "last_used_at")
    list_filter = ("created_at", "last_used_at")
    search_fields = ("name", "prefix", "user__username", "user__email")
    readonly_fields = (
        "user",
        "name",
        "prefix",
        "token_hash",
        "created_at",
        "last_used_at",
    )
    ordering = ("-created_at",)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    # Deletion stays enabled: that is how a token is revoked.


@admin.register(MapBaseLayer)
class MapBaseLayerAdmin(admin.ModelAdmin):
    list_display = ("name", "layer_type", "is_enabled", "display_order")
    list_editable = ("is_enabled", "display_order")
    list_display_links = ("name",)


class SiteIconForm(forms.ModelForm):
    upload = forms.ImageField(
        label="New icon",
        help_text=(
            "PNG, JPEG, ICO or WebP, not SVG. A square image works best: any "
            "other shape gets transparent margins. Visitors can keep seeing the "
            "previous icon for a day or more, as browsers hold on to icons."
        ),
    )

    class Meta:
        model = SiteIcon
        fields = ()

    def clean_upload(self) -> bytes:
        """Re-encode the upload as a square PNG of at most 512x512 pixels.

        Only these bytes are stored, so the site never serves an uploaded file
        as it is.
        """
        image = Image.open(self.cleaned_data["upload"])
        # forms.ImageField does not decode the pixels, and a few KB of PNG can
        # declare a size that takes gigabytes of memory once decoded.
        if max(image.size) > 4096:
            raise forms.ValidationError(
                "This image is too large: use at most 4096 pixels on a side."
            )

        try:
            rgba = image.convert("RGBA")
        except OSError as e:
            # A truncated JPEG gets past forms.ImageField and only fails here.
            raise forms.ValidationError("This image is damaged.") from e

        side = min(max(rgba.size), 512)
        output = BytesIO()
        ImageOps.pad(rgba, (side, side), color=(0, 0, 0, 0)).save(output, "PNG")
        return output.getvalue()

    def save(self, commit=True):
        self.instance.png = self.cleaned_data["upload"]
        return super().save(commit)


@admin.register(SiteIcon)
class SiteIconAdmin(admin.ModelAdmin):
    form = SiteIconForm
    fields = ("upload", "preview")
    readonly_fields = ("preview",)

    def has_add_permission(self, request):
        # The icon view reads a single row: a second one would never be shown.
        return super().has_add_permission(request) and not SiteIcon.objects.exists()

    # Deletion stays enabled: that is how an instance goes back to the default.

    @admin.display(description="Current icon")
    def preview(self, obj):
        if obj.pk is None:
            return "-"
        # The query string gets past the browser's copy of the cached icon URL.
        return format_html(
            '<img src="{}?v={}" alt="Current icon" height="64">',
            reverse("site-icon"),
            obj.updated_at.timestamp(),
        )
