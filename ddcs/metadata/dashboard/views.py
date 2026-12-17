from datetime import date
from typing import Any

from django.conf import settings
from django.http import Http404, HttpRequest, HttpResponseRedirect
from django.views.generic import TemplateView

from ddcs.metadata.dashboard.metrics import (
    default_date_range,
    fill_classification_coverage,
    get_dashboard_snapshot,
    get_media_queue,
    get_monitored_keyword_count,
    get_monitored_user_count,
    get_scraper_queue,
    get_suspicious_sync_days,
    get_sync_coverage,
    get_sync_video_counts,
    is_snapshot_stale,
)
from ddcs.metadata.dashboard.plots import (
    get_classification_coverage_plot,
    get_origin_counts_plot,
    get_priority_counts_plot,
    get_sync_coverage_plot,
)
from ddcs.metadata.scraper.service import clear_cooldown
from ddcs.metadata.scraper.tasks import scrape_pending_videos
from ddcs.metadata.tasks import (
    is_dashboard_refresh_pending,
    request_dashboard_refresh,
)

RESUME_SCRAPER_ACTION = "resume_scraper"


class DebugOrSuperuserMixin:
    """Restrict a view to superusers, or to anyone when DEBUG=True.

    Copied from ``ddcs.reports.views.DebugOrSuperuserMixin`` — small enough
    that a cross-app import isn't worth it for one mixin.
    """

    def dispatch(self, request: HttpRequest, *args, **kwargs):  # noqa: ANN201
        if not settings.DEBUG and not (
            request.user.is_authenticated and request.user.is_superuser
        ):
            raise Http404
        return super().dispatch(request, *args, **kwargs)


class MetadataDashboardView(DebugOrSuperuserMixin, TemplateView):
    template_name = "metadata/dashboard.html"

    def _date_range(self) -> tuple[date, date]:
        default_start, default_end = default_date_range()
        start_param = self.request.GET.get("start")
        end_param = self.request.GET.get("end")
        try:
            start = date.fromisoformat(start_param) if start_param else default_start
        except ValueError:
            start = default_start
        try:
            end = date.fromisoformat(end_param) if end_param else default_end
        except ValueError:
            end = default_end
        if start > end:
            start, end = end, start
        return start, end

    def post(self, request: HttpRequest, *args, **kwargs) -> HttpResponseRedirect:
        """Handle the page's buttons, then return to the same date range.

        "Resume scraping now" ends the scraper's cool-down and queues a
        run; anything else is "Refresh now", which queues a recompute of
        the snapshot.
        """
        if request.POST.get("action") == RESUME_SCRAPER_ACTION:
            clear_cooldown()
            if settings.TIKTOK_SCRAPER_ENABLED:
                scrape_pending_videos.delay()
        else:
            request_dashboard_refresh()
        return HttpResponseRedirect(request.get_full_path())

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:  # noqa: ANN401
        context = super().get_context_data(**kwargs)
        start, end = self._date_range()
        context["start"] = start
        context["end"] = end

        # The video-level aggregates are far too slow to compute in a
        # request; they come from a snapshot a Celery task computes. Nothing
        # refreshes it on a schedule: a visit queues a refresh when there is
        # none or it is too old, and shows the old one meanwhile.
        snapshot = get_dashboard_snapshot()
        if is_snapshot_stale(snapshot):
            request_dashboard_refresh()
            # With CELERY_TASK_ALWAYS_EAGER (local dev) the task has already
            # run inline, so the new snapshot is there now.
            snapshot = get_dashboard_snapshot()
        context["snapshot_computed_at"] = snapshot and snapshot["computed_at"]
        context["snapshot_refreshing"] = is_dashboard_refresh_pending()

        origin_counts = snapshot["origin_counts"] if snapshot else []
        context["origin_counts"] = origin_counts
        context["origin_counts_plot"] = get_origin_counts_plot(origin_counts)

        # A snapshot cached before this card existed has no such key.
        priority_counts = snapshot.get("priority_counts", []) if snapshot else []
        context["priority_counts"] = priority_counts
        context["priority_counts_plot"] = get_priority_counts_plot(priority_counts)
        context["has_classified_without_metadata"] = any(
            row["classified_without_metadata"] for row in priority_counts
        )

        monitored_keywords = get_monitored_keyword_count()
        monitored_users = get_monitored_user_count()
        context["monitored_keywords"] = monitored_keywords
        context["monitored_users"] = monitored_users

        for target_field, monitored_count in (
            ("keyword", monitored_keywords),
            ("user", monitored_users),
        ):
            coverage = get_sync_coverage(target_field, start, end)
            video_counts = get_sync_video_counts(target_field, start, end)
            context[f"{target_field}_coverage_plot"] = get_sync_coverage_plot(
                coverage, video_counts, monitored_count=monitored_count
            )
            context[f"{target_field}_suspicious_days"] = get_suspicious_sync_days(
                coverage, video_counts
            )

        classification_coverage = (
            fill_classification_coverage(snapshot["classification_by_date"], start, end)
            if snapshot
            else []
        )
        context["classification_coverage_plot"] = get_classification_coverage_plot(
            classification_coverage
        )

        context["scraper_enabled"] = settings.TIKTOK_SCRAPER_ENABLED
        context["resume_scraper_action"] = RESUME_SCRAPER_ACTION
        context["scraper_queue"] = get_scraper_queue()
        context["media_queue"] = get_media_queue()
        context["media_max_duration"] = settings.MEDIA_MAX_DURATION_SECONDS

        return context
