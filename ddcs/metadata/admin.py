import json

from django import forms
from django.contrib import admin
from django.db.models import QuerySet
from django.http import HttpRequest
from django.utils.html import format_html
from import_export.admin import ExportMixin
from import_export.forms import ExportForm
from import_export.resources import ModelResource

from ddcs.metadata.donations.models import DonationVideoInfos
from ddcs.metadata.media.models import MediaFile, MediaTarget
from ddcs.metadata.models import (
    DataOrigins,
    Keyword,
    ResearchAPIQueryTracker,
    SyncAttempt,
    TikTokHashtag,
    TikTokMusic,
    TikTokUser,
    TikTokVideo,
    TikTokVideoClassification,
)
from ddcs.metadata.research_api.models import (
    APIHashtagInfos,
    APIMusicInfos,
    APIUserInfos,
    APIUserStatistics,
    APIVideoInfos,
    APIVideoStatistics,
)
from ddcs.metadata.scraper.models import (
    ScrapeTarget,
    VideoInfosScraped,
    VideoStatisticsScraped,
)


class TikTokVideoResource(ModelResource):
    """Resource used to enable export through admin."""

    class Meta:
        model = TikTokVideo

    def filter_export(self, queryset: QuerySet, **kwargs) -> QuerySet:
        qs = super().filter_export(queryset, **kwargs)
        export_form = kwargs.get("export_form")
        if not export_form:
            return qs

        data_source = export_form.cleaned_data.get("data_source")
        if data_source:
            qs = qs.filter(added_by=data_source)

        limit = export_form.cleaned_data.get("limit_to_last")
        if limit:
            qs = qs.order_by("-created_at")[:limit]

        return qs


class TikTokVideoExportForm(ExportForm):
    limit_to_last = forms.IntegerField(
        required=False,
        initial=1000,
        min_value=1,
        label="Limit to last N entries (leave blank for all)",
    )
    data_source = forms.ChoiceField(
        required=False,
        choices=[("", "All sources"), *DataOrigins.choices],
        label="Data source",
    )


class ReadOnlyInline(admin.TabularInline):
    extra = 0
    can_delete = False
    show_change_link = True

    def has_add_permission(self, request: HttpRequest, obj=None) -> bool:  # noqa: ANN001
        return False

    def get_readonly_fields(self, request: HttpRequest, obj=None) -> list[str]:  # noqa: ANN001
        return [f.name for f in self.model._meta.fields]  # noqa: SLF001


class APIVideoInfosInline(ReadOnlyInline):
    model = APIVideoInfos
    fields = (
        "created_at",
        "create_time",
        "description",
        "region_code",
        "duration",
        "is_stem_verified",
    )


class APIVideoStatisticsInline(ReadOnlyInline):
    model = APIVideoStatistics
    fields = (
        "created_at",
        "view_count",
        "like_count",
        "comment_count",
        "share_count",
        "favorites_count",
    )


class APIUserInfosInline(ReadOnlyInline):
    model = APIUserInfos
    fields = (
        "created_at",
        "name",
        "display_name",
        "is_verified",
        "is_private",
    )


class APIUserStatisticsInline(ReadOnlyInline):
    model = APIUserStatistics
    fields = (
        "created_at",
        "follower_count",
        "following_count",
        "video_count",
        "likes_count",
    )


class SyncAttemptUserInline(ReadOnlyInline):
    model = SyncAttempt
    fk_name = "user"
    fields = (
        "target_date",
        "attempted_at",
        "status",
        "tracker",
    )


class APIMusicInfosInline(ReadOnlyInline):
    model = APIMusicInfos
    fields = ("created_at", "name")


class APIHashtagInfosInline(ReadOnlyInline):
    model = APIHashtagInfos
    fields = ("created_at", "description")


class VideoInfosScrapedInline(ReadOnlyInline):
    model = VideoInfosScraped
    fields = (
        "created_at",
        "create_time",
        "description",
        "location_created",
        "text_language",
        "duration",
        "is_ad",
        "is_aigc",
        "caption_status",
        "caption_language",
    )


class VideoStatisticsScrapedInline(ReadOnlyInline):
    model = VideoStatisticsScraped


class MediaFileInline(ReadOnlyInline):
    model = MediaFile
    fields = ("role", "index", "path", "size_bytes", "duration", "stored_at")


class DonationVideoInfosInline(ReadOnlyInline):
    model = DonationVideoInfos
    fields = (
        "watched_count",
        "liked_count",
        "bookmarked_count",
        "last_interaction_at",
        "last_interaction_in_window_at",
    )


@admin.register(TikTokVideo)
class TikTokVideoAdmin(ExportMixin, admin.ModelAdmin):
    list_display = (
        "id_tiktok",
        "user",
        "inferred_create_time",
        "added_by",
        "in_datapods",
        "manual_priority",
        "created_at",
    )
    list_filter = ("added_by", "in_datapods", "manual_priority")
    search_fields = ("id_tiktok", "user__name")
    autocomplete_fields = ("user", "music", "hashtags")
    readonly_fields = ("created_at", "updated_at", "inferred_create_time")
    inlines = (
        APIVideoInfosInline,
        APIVideoStatisticsInline,
        VideoInfosScrapedInline,
        VideoStatisticsScrapedInline,
        MediaFileInline,
        DonationVideoInfosInline,
    )
    resource_classes = [TikTokVideoResource]
    export_form_class = TikTokVideoExportForm


@admin.register(TikTokUser)
class TikTokUserAdmin(admin.ModelAdmin):
    list_display = (
        "name",
        "id_tiktok",
        "monitor_api",
        "monitoring_priority_api",
        "added_by",
    )
    list_filter = ("added_by", "monitor_api")
    search_fields = ("name", "id_tiktok")
    readonly_fields = ("created_at", "updated_at")
    inlines = (APIUserInfosInline, APIUserStatisticsInline, SyncAttemptUserInline)


@admin.register(TikTokMusic)
class TikTokMusicAdmin(admin.ModelAdmin):
    list_display = ("id_tiktok", "added_by", "created_at")
    list_filter = ("added_by",)
    search_fields = ("id_tiktok",)
    readonly_fields = ("created_at", "updated_at")
    inlines = (APIMusicInfosInline,)


class SyncAttemptHashtagInline(ReadOnlyInline):
    model = SyncAttempt
    fk_name = "hashtag"
    fields = (
        "target_date",
        "attempted_at",
        "status",
        "tracker",
    )


@admin.register(TikTokHashtag)
class TikTokHashtagAdmin(admin.ModelAdmin):
    list_display = (
        "name",
        "id_tiktok",
        "created_at",
        "monitor_api",
        "monitoring_priority_api",
        "added_by",
    )
    list_filter = ("added_by", "monitor_api")
    search_fields = ("name", "id_tiktok")
    readonly_fields = ("created_at", "updated_at")
    inlines = (APIHashtagInfosInline, SyncAttemptHashtagInline)


@admin.register(Keyword)
class KeywordAdmin(admin.ModelAdmin):
    list_display = (
        "name",
        "created_at",
        "updated_at",
        "monitor_api",
        "monitoring_priority_api",
    )
    search_fields = ("name",)
    readonly_fields = ("created_at", "updated_at")


class TrackerOriginFilter(admin.SimpleListFilter):
    """Whether the tracker's run came from a scheduled daily task or the backfill."""

    title = "origin"
    parameter_name = "origin"

    def lookups(self, request: HttpRequest, model_admin) -> list[tuple[str, str]]:  # noqa: ANN001
        return [("daily", "Daily"), ("backfill", "Backfill")]

    def queryset(self, request: HttpRequest, queryset: QuerySet) -> QuerySet:
        value = self.value()
        if value in {"daily", "backfill"}:
            return queryset.filter(query_parameters__origin=value)
        return queryset


@admin.register(ResearchAPIQueryTracker)
class ResearchAPIQueryTrackerAdmin(admin.ModelAdmin):
    list_display = (
        "start_time",
        "end_time",
        "query_function",
        "origin",
        "query_parameters",
        "query_result",
        "query_status",
        "credential_switches",
    )
    list_filter = ("query_function", "query_status", TrackerOriginFilter)

    @admin.display(description="Origin")
    def origin(self, obj: ResearchAPIQueryTracker) -> str:
        return (obj.query_parameters or {}).get("origin", "—")

    @admin.display(description="Cred. switches")
    def credential_switches(self, obj: ResearchAPIQueryTracker) -> int | str:
        return (obj.query_result or {}).get("credential_switches", "—")

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False

    def has_delete_permission(self, request: HttpRequest, obj=None) -> bool:  # noqa: ANN001
        return False

    def get_readonly_fields(self, request: HttpRequest, obj=None) -> bool:  # noqa: ANN001
        return [field.name for field in self.model._meta.fields]  # noqa: SLF001


class SyncAttemptKindFilter(admin.SimpleListFilter):
    """Which of the two possible targets (user vs keyword) the attempt is for."""

    title = "target kind"
    parameter_name = "kind"

    def lookups(self, request: HttpRequest, model_admin) -> list[tuple[str, str]]:  # noqa: ANN001
        return [("user", "User"), ("keyword", "Keyword")]

    def queryset(self, request: HttpRequest, queryset: QuerySet) -> QuerySet:
        if self.value() == "user":
            return queryset.filter(user__isnull=False)
        if self.value() == "keyword":
            return queryset.filter(hashtag__isnull=False)
        return queryset


class SyncAttemptSuccessFilter(admin.SimpleListFilter):
    """One-click filter for success vs any failure — the common diagnostic axis."""

    title = "outcome"
    parameter_name = "outcome"

    def lookups(self, request: HttpRequest, model_admin) -> list[tuple[str, str]]:  # noqa: ANN001
        return [("success", "Success"), ("failure", "Any failure")]

    def queryset(self, request: HttpRequest, queryset: QuerySet) -> QuerySet:
        if self.value() == "success":
            return queryset.filter(status=SyncAttempt.Status.SUCCESS)
        if self.value() == "failure":
            return queryset.exclude(status=SyncAttempt.Status.SUCCESS)
        return queryset


@admin.register(SyncAttempt)
class SyncAttemptAdmin(admin.ModelAdmin):
    list_display = (
        "target_date",
        "attempted_at",
        "target",
        "status",
        "error_type",
        "tracker",
    )
    list_filter = (
        SyncAttemptSuccessFilter,
        "status",
        SyncAttemptKindFilter,
    )
    date_hierarchy = "target_date"
    search_fields = ("user__name", "hashtag__name")
    ordering = ("-attempted_at",)
    list_select_related = ("user", "hashtag", "tracker")

    @admin.display(description="Target", ordering="user__name")
    def target(self, obj: SyncAttempt) -> str:
        return str(obj.user or obj.hashtag)

    @admin.display(description="Error type")
    def error_type(self, obj: SyncAttempt) -> str:
        if not obj.error_details:
            return ""
        return obj.error_details.get("type", "")

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False

    def has_delete_permission(self, request: HttpRequest, obj=None) -> bool:  # noqa: ANN001
        return False

    def get_readonly_fields(self, request: HttpRequest, obj=None) -> list[str]:  # noqa: ANN001
        return [field.name for field in self.model._meta.fields]  # noqa: SLF001


@admin.register(TikTokVideoClassification)
class TikTokVideoClassificationAdmin(admin.ModelAdmin):
    list_display = (
        "video",
        "created_at",
        "is_political",
        "classification_ts",
    )
    list_filter = ("is_political",)

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False

    def get_readonly_fields(self, request: HttpRequest, obj=None) -> list[str]:  # noqa: ANN001
        return [field.name for field in self.model._meta.fields]  # noqa: SLF001


@admin.register(ScrapeTarget)
class ScrapeTargetAdmin(admin.ModelAdmin):
    """Read-only view of the scraping queue.

    Targets are created and updated by ``ddcs.metadata.scraper.service``.
    """

    list_display = (
        "video",
        "status",
        "occurrence_count",
        "last_watched_at",
        "attempts",
        "unavailable_checks",
        "last_attempted_at",
        "last_error_type",
        "tiktok_status_code",
        "claimed_by",
        "claimed_by_label",
        "claimed_until",
    )

    # The table is large: everything below must stay index-backed.
    list_filter = ("status",)
    search_fields = ("video__id_tiktok__exact",)
    list_select_related = ("video", "claimed_by")
    ordering = ("-pk",)
    sortable_by = ()
    show_full_result_count = False

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False

    def has_change_permission(self, request: HttpRequest, obj=None) -> bool:  # noqa: ANN001
        return False


@admin.register(MediaTarget)
class MediaTargetAdmin(admin.ModelAdmin):
    """Read-only view of the media queue.

    Targets are created by the ``enqueue_media_targets`` command and updated
    by ``ddcs.metadata.media.service``.
    """

    list_display = (
        "video",
        "status",
        "priority",
        "donor_count",
        "last_interaction_at",
        "from_window",
        "from_datapods",
        "page_attempts",
        "download_attempts",
        "compress_attempts",
        "unavailable_checks",
        "last_attempted_at",
        "last_error_stage",
        "last_error_type",
        "tiktok_status_code",
        "claimed_by",
        "claimed_by_label",
        "claimed_until",
    )

    # The table is large: everything below must stay index-backed.
    list_filter = ("status",)
    search_fields = ("video__id_tiktok__exact",)
    search_help_text = "Full TikTok video ID (exact match)."
    list_select_related = ("video", "claimed_by")
    ordering = ("-pk",)
    sortable_by = ()
    show_full_result_count = False

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False

    def has_change_permission(self, request: HttpRequest, obj=None) -> bool:  # noqa: ANN001
        return False


@admin.register(MediaFile)
class MediaFileAdmin(admin.ModelAdmin):
    """Read-only view of the files stored on ddcs-store.

    Rows are written by ``ddcs.metadata.media.service`` when a worker reports
    a stored video or slideshow. They cannot be deleted here: the file on
    ddcs-store would stay, with nothing pointing to it.
    """

    list_display = (
        "path",
        "role",
        "index",
        "size_bytes",
        "duration",
        "audio_mode",
        "settings_id",
        "stored_by_label",
        "stored_at",
    )
    list_filter = ("role",)
    search_fields = ("video__id_tiktok__exact",)
    search_help_text = "Full TikTok video ID (exact match)."
    ordering = ("-pk",)
    sortable_by = ()
    show_full_result_count = False

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False

    def has_change_permission(self, request: HttpRequest, obj=None) -> bool:  # noqa: ANN001
        return False

    def has_delete_permission(self, request: HttpRequest, obj=None) -> bool:  # noqa: ANN001
        return False


@admin.register(VideoInfosScraped)
class VideoInfosScrapedAdmin(admin.ModelAdmin):
    """Read-only view of what the scraper stored for a video.

    Rows are created by ``ddcs.metadata.scraper.service``.
    """

    list_display = (
        "video",
        "created_at",
        "create_time",
        "location_created",
        "text_language",
        "duration",
        "is_ad",
        "is_aigc",
        "caption_status",
        "caption_language",
    )
    list_filter = ("caption_status", "is_ad", "is_aigc", "private_item")
    search_fields = ("video__id_tiktok",)
    list_select_related = ("video",)
    ordering = ("-pk",)
    fieldsets = (
        (None, {"fields": ("video", "created_at", "updated_at")}),
        (
            "Video",
            {
                "fields": (
                    "description",
                    "create_time",
                    "duration",
                    "location_created",
                    "text_language",
                    "category_type",
                    "video_mention_list",
                    "effect_list",
                    "height",
                    "width",
                )
            },
        ),
        (
            "Flags",
            {
                "fields": (
                    "original_item",
                    "official_item",
                    "private_item",
                    "is_ad",
                    "is_aigc",
                    "aigc_description",
                    "diversification_labels",
                    "diversification_id",
                )
            },
        ),
        (
            "Caption",
            {
                "fields": (
                    "caption_status",
                    "caption_language",
                    "caption_is_auto_generated",
                    "voice_to_text",
                    "caption_vtt",
                )
            },
        ),
        ("Raw scrape result", {"fields": ("raw_pretty",)}),
    )
    readonly_fields = ("raw_pretty",)

    @admin.display(description="Raw")
    def raw_pretty(self, obj: VideoInfosScraped) -> str:
        if obj.raw is None:
            return "—"
        return format_html(
            "<pre>{}</pre>", json.dumps(obj.raw, indent=2, ensure_ascii=False)
        )

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False

    def has_change_permission(self, request: HttpRequest, obj=None) -> bool:  # noqa: ANN001
        return False


class InteractionInWindowFilter(admin.SimpleListFilter):
    """Whether a donor watched, liked or bookmarked the video in the study period."""

    title = "interaction in study period"
    parameter_name = "in_window"

    def lookups(self, request: HttpRequest, model_admin) -> list[tuple[str, str]]:  # noqa: ANN001
        return [("yes", "Yes"), ("no", "No")]

    def queryset(self, request: HttpRequest, queryset: QuerySet) -> QuerySet:
        if self.value() == "yes":
            return queryset.filter(last_interaction_in_window_at__isnull=False)
        if self.value() == "no":
            return queryset.filter(last_interaction_in_window_at__isnull=True)
        return queryset


@admin.register(DonationVideoInfos)
class DonationVideoInfosAdmin(admin.ModelAdmin):
    """Read-only view of what the donations tell about a video.

    Rows are written by ``ddcs.metadata.donations.service``. They cannot be
    deleted here either: that would lower the video's priority without the
    change being reported (see ``purge_unbacked_donation_infos``).

    The table has a row per donated video, i.e. millions: the list is
    ordered by primary key, and the search is an exact match on the TikTok
    ID, so that neither sorts nor scans the whole table.
    """

    list_display = (
        "video",
        "watched_count",
        "liked_count",
        "bookmarked_count",
        "last_interaction_at",
        "last_interaction_in_window_at",
        "updated_at",
    )
    list_filter = (InteractionInWindowFilter,)
    search_fields = ("video__id_tiktok__exact",)
    search_help_text = "Full TikTok video ID (exact match)."
    list_select_related = ("video",)
    ordering = ("-pk",)
    show_full_result_count = False

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False

    def has_change_permission(self, request: HttpRequest, obj=None) -> bool:  # noqa: ANN001
        return False

    def has_delete_permission(self, request: HttpRequest, obj=None) -> bool:  # noqa: ANN001
        return False
