from datetime import UTC, date, datetime, timedelta
from itertools import product
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection
from django.db.models import Count, Q
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from ddcs.metadata.dashboard.metrics import (
    SNAPSHOT_MAX_AGE,
    get_classification_coverage,
    get_dashboard_snapshot,
    get_media_queue,
    get_monitored_keyword_count,
    get_monitored_user_count,
    get_priority_counts,
    get_scraper_queue,
    get_suspicious_sync_days,
    get_sync_coverage,
    get_sync_video_counts,
    get_video_counts_by_origin,
    refresh_dashboard_snapshot,
)
from ddcs.metadata.dashboard.plots import get_priority_counts_plot
from ddcs.metadata.donations.models import DonationVideoInfos
from ddcs.metadata.media.models import MediaFile, MediaTarget
from ddcs.metadata.models import (
    DataOrigins,
    Keyword,
    ResearchAPIQueryTracker,
    SyncAttempt,
    TikTokUser,
    TikTokVideo,
    TikTokVideoClassification,
)
from ddcs.metadata.priority import (
    HAS_API_INFOS,
    HAS_SCRAPED_INFOS,
    annotate_priority,
)
from ddcs.metadata.research_api.models import APIVideoInfos
from ddcs.metadata.scraper.models import ScrapeTarget, VideoInfosScraped
from ddcs.metadata.scraper.service import (
    get_cooldown,
    record_last_run,
    register_abort,
)
from ddcs.metadata.tasks import (
    _DASHBOARD_REFRESH_PENDING_KEY,
    refresh_metadata_dashboard,
    request_dashboard_refresh,
)

_REQUEST_REFRESH = "ddcs.metadata.dashboard.views.request_dashboard_refresh"


class MetadataDashboardAccessTests(TestCase):
    def setUp(self):
        self.url = reverse("metadata:dashboard")
        cache.clear()
        self.addCleanup(cache.clear)
        refresh_dashboard_snapshot()

    @override_settings(DEBUG=False)
    def test_anonymous_gets_404(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 404)

    @override_settings(DEBUG=False)
    def test_non_superuser_gets_404(self):
        user = get_user_model().objects.create_user(username="regular", password="x")
        self.client.force_login(user)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 404)

    @override_settings(DEBUG=False)
    def test_superuser_gets_200(self):
        user = get_user_model().objects.create_superuser(
            username="admin", password="x", email="admin@example.com"
        )
        self.client.force_login(user)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertIn("origin_counts", response.context)
        self.assertIn("keyword_coverage_plot", response.context)
        self.assertIn("user_coverage_plot", response.context)
        self.assertIn("classification_coverage_plot", response.context)


class GetVideoCountsByOriginTests(TestCase):
    def test_splits_by_api_info_presence(self):
        v1 = TikTokVideo.objects.create(id_tiktok=1, added_by=DataOrigins.RESEARCH_API)
        TikTokVideo.objects.create(id_tiktok=2, added_by=DataOrigins.RESEARCH_API)
        TikTokVideo.objects.create(id_tiktok=3, added_by=DataOrigins.DONATION)
        APIVideoInfos.objects.create(video=v1)

        counts = {row["added_by"]: row for row in get_video_counts_by_origin()}

        self.assertEqual(counts[DataOrigins.RESEARCH_API]["total"], 2)
        self.assertEqual(counts[DataOrigins.RESEARCH_API]["with_api_info"], 1)
        self.assertEqual(counts[DataOrigins.RESEARCH_API]["without_api_info"], 1)
        self.assertEqual(counts[DataOrigins.DONATION]["total"], 1)
        self.assertEqual(counts[DataOrigins.DONATION]["with_api_info"], 0)

    def test_does_not_double_count_videos_with_multiple_api_info_rows(self):
        video = TikTokVideo.objects.create(
            id_tiktok=1, added_by=DataOrigins.RESEARCH_API
        )
        APIVideoInfos.objects.create(video=video)
        APIVideoInfos.objects.create(video=video)

        counts = {row["added_by"]: row for row in get_video_counts_by_origin()}

        self.assertEqual(counts[DataOrigins.RESEARCH_API]["total"], 1)
        self.assertEqual(counts[DataOrigins.RESEARCH_API]["with_api_info"], 1)


class GetPriorityCountsTests(TestCase):
    """Priorities: 4 donated (or Datapods) + Research API, 3 donated in the
    window (or Datapods) without it, 2 Research API only, 1 the rest."""

    _IN_WINDOW = datetime(2026, 8, 5, 10, tzinfo=UTC)
    _OUTSIDE = datetime(2026, 10, 5, 10, tzinfo=UTC)

    def setUp(self):
        self._next_id = 0

    def _video(
        self,
        donated: str = "",
        metadata: str = "",
        *,
        classified: bool = False,
        in_datapods: bool = False,
        manual_priority: int | None = None,
    ) -> TikTokVideo:
        """``donated``: "", "outside" or "window"; ``metadata``: any of the
        letters a(pi) and s(craped)."""
        self._next_id += 1
        video = TikTokVideo.objects.create(
            id_tiktok=self._next_id,
            in_datapods=in_datapods,
            manual_priority=manual_priority,
        )
        if donated:
            DonationVideoInfos.objects.create(
                video=video,
                last_interaction_at=self._OUTSIDE,
                last_interaction_in_window_at=(
                    self._IN_WINDOW if donated == "window" else None
                ),
            )
        if "a" in metadata:
            APIVideoInfos.objects.create(video=video)
        if "s" in metadata:
            VideoInfosScraped.objects.create(video=video)
        if classified:
            TikTokVideoClassification.objects.create(video=video)
        return video

    def _every_combination(self) -> None:
        for manual_priority, in_datapods, donated, metadata, classified in product(
            (None, 1, 4, 5, 6),
            (False, True),
            ("", "outside", "window"),
            ("", "a", "s", "as"),
            (False, True),
        ):
            self._video(
                donated,
                metadata,
                classified=classified,
                in_datapods=in_datapods,
                manual_priority=manual_priority,
            )

    @staticmethod
    def _by_priority() -> dict[int, dict]:
        """The counts summed per priority (priority 3 has two rows)."""
        counts: dict[int, dict] = {}
        for row in get_priority_counts():
            summed = counts.setdefault(row["priority"], {})
            for key, value in row.items():
                if key not in ("priority", "label"):
                    summed[key] = summed.get(key, 0) + value
        return counts

    @staticmethod
    def _by_label() -> dict[str, dict]:
        return {row["label"]: row for row in get_priority_counts()}

    def test_empty_database_lists_every_priority_with_zero(self):
        counts = get_priority_counts()

        self.assertEqual([row["priority"] for row in counts], [4, 3, 3, 2, 1])
        self.assertEqual({row["total"] for row in counts}, {0})

    def test_states_per_priority(self):
        # Priority 4: donated (in the window or not), Research API infos.
        self._video("window", "a", classified=True)
        self._video("outside", "a", classified=True)
        self._video("outside", "as")
        # Priority 3: donated in the window, no Research API infos.
        self._video("window", "s", classified=True)
        self._video("window", "s")
        self._video("window", "s")
        self._video("window")
        # Datapods videos rank like donated in the window: 4 and 3.
        self._video("", "a", in_datapods=True)
        self._video("outside", "s", in_datapods=True)
        # Priority 2: Research API infos, not donated.
        self._video("", "a")
        # Priority 1: the rest, e.g. donated outside the window.
        self._video("outside", "s", classified=True)
        self._video("outside")
        self._video()
        self._video()

        counts = self._by_priority()

        def states(priority: int) -> tuple[int, int, int, int]:
            row = counts[priority]
            return (
                row["total"],
                row["classified"],
                row["metadata_only"],
                row["waiting"],
            )

        self.assertEqual(states(4), (4, 2, 2, 0))
        self.assertEqual(states(3), (5, 1, 3, 1))
        self.assertEqual(states(2), (1, 0, 1, 0))
        self.assertEqual(states(1), (4, 1, 0, 3))

    def test_datapods_videos_have_a_priority_3_row_of_their_own(self):
        # Donated in the window: the donated row.
        self._video("window", "s", classified=True)
        # Datapods, whatever the donations say: the Datapods row.
        self._video(in_datapods=True)
        self._video("outside", "s", in_datapods=True)
        self._video("window", in_datapods=True)
        # With Research API infos: priority 4, not split.
        self._video("", "a", in_datapods=True)

        rows = self._by_label()

        self.assertEqual(
            [(row["priority"], row["label"]) for row in get_priority_counts()],
            [
                (4, "Donated or Datapods, and Research API"),
                (3, "Donated in study period"),
                (3, "Datapod in period"),
                (2, "Research API only"),
                (1, "Everything else"),
            ],
        )
        donated, datapods = rows["Donated in study period"], rows["Datapod in period"]
        self.assertEqual((donated["total"], donated["classified"]), (1, 1))
        self.assertEqual(
            (datapods["total"], datapods["metadata_only"], datapods["waiting"]),
            (3, 1, 2),
        )
        self.assertEqual(rows["Donated or Datapods, and Research API"]["total"], 1)

    def test_manual_priorities_come_first_one_row_each(self):
        self._video("window", "a", classified=True, manual_priority=5)
        self._video("", "s", manual_priority=5)
        self._video(manual_priority=5)
        self._video("", "a", in_datapods=True, manual_priority=7)
        self._video("window", "a")

        counts = get_priority_counts()

        self.assertEqual(
            [(row["priority"], row["label"]) for row in counts[:3]],
            [
                (7, "Manual"),
                (5, "Manual"),
                (4, "Donated or Datapods, and Research API"),
            ],
        )
        manual_5 = counts[1]
        self.assertEqual(
            (
                manual_5["total"],
                manual_5["classified"],
                manual_5["metadata_only"],
                manual_5["waiting"],
            ),
            (3, 1, 1, 1),
        )
        self.assertEqual(counts[0]["total"], 1)
        # The manual videos are in none of the derived rows.
        self.assertEqual(counts[2]["total"], 1)
        self.assertEqual(sum(row["total"] for row in counts[3:]), 0)

    def test_manual_row_sits_by_its_priority_ahead_of_the_derived_ones(self):
        # Would be priority 4; pinned to 1 and 4 by hand.
        self._video("window", "a", manual_priority=1)
        self._video("window", "a", manual_priority=4)

        counts = get_priority_counts()

        self.assertEqual(
            [(row["priority"], row["label"]) for row in counts],
            [
                (4, "Manual"),
                (4, "Donated or Datapods, and Research API"),
                (3, "Donated in study period"),
                (3, "Datapod in period"),
                (2, "Research API only"),
                (1, "Manual"),
                (1, "Everything else"),
            ],
        )
        self.assertEqual(counts[0]["total"], 1)
        self.assertEqual(counts[1]["total"], 0)
        self.assertEqual(counts[5]["total"], 1)

    def test_agrees_with_the_priorities_of_the_api(self):
        self._every_combination()

        counts = self._by_priority()

        videos = annotate_priority(TikTokVideo.objects.all())
        expected_totals = dict(
            videos.values_list("priority").annotate(n=Count("pk")).order_by()
        )
        self.assertEqual(
            {priority: row["total"] for priority, row in counts.items()},
            expected_totals,
        )
        # "Has metadata" as the API's has_metadata filter defines it.
        with_metadata = videos.filter(Q(HAS_API_INFOS) | Q(HAS_SCRAPED_INFOS))
        expected_with_metadata = dict(
            with_metadata.values_list("priority").annotate(n=Count("pk")).order_by()
        )
        self.assertEqual(
            {
                priority: row["classified"] + row["metadata_only"]
                for priority, row in counts.items()
            },
            expected_with_metadata,
        )

    def test_states_add_up_to_the_total(self):
        self._every_combination()

        for row in get_priority_counts():
            with self.subTest(priority=row["priority"]):
                self.assertEqual(
                    row["classified"]
                    + row["metadata_only"]
                    + row["waiting"]
                    + row["classified_without_metadata"],
                    row["total"],
                )
        self.assertEqual(
            sum(row["total"] for row in get_priority_counts()),
            TikTokVideo.objects.count(),
        )

    def test_classification_without_metadata_is_kept_apart(self):
        self._video("window", classified=True)
        self._video(classified=True)
        self._video("", "a", classified=True)

        counts = self._by_priority()

        self.assertEqual(counts[3]["classified_without_metadata"], 1)
        self.assertEqual(counts[3]["classified"], 0)
        self.assertEqual(counts[3]["waiting"], 0)
        self.assertEqual(counts[1]["classified_without_metadata"], 1)
        self.assertEqual(counts[2]["classified_without_metadata"], 0)

    def test_video_with_several_infos_rows_is_counted_once(self):
        video = self._video("window", "s", classified=True)
        VideoInfosScraped.objects.create(video=video)
        other = self._video("", "a")
        APIVideoInfos.objects.create(video=other)

        counts = self._by_priority()

        self.assertEqual(counts[3]["total"], 1)
        self.assertEqual(counts[3]["classified"], 1)
        self.assertEqual(counts[2]["total"], 1)

    def test_number_of_queries_does_not_depend_on_the_data(self):
        with CaptureQueriesContext(connection) as empty:
            get_priority_counts()
        self._every_combination()

        with CaptureQueriesContext(connection) as filled:
            get_priority_counts()

        self.assertEqual(len(filled), len(empty))
        self.assertEqual(len(filled), 8)

    def test_scrape_queue_and_api_infos_per_priority(self):
        # Priority 4: one scraped, one never queued.
        ScrapeTarget.objects.create(
            video=self._video("window", "as"), status=ScrapeTarget.Status.SUCCESS
        )
        self._video("outside", "a")
        # Priority 3: one of each status.
        for status in (
            ScrapeTarget.Status.SUCCESS,
            ScrapeTarget.Status.UNAVAILABLE,
            ScrapeTarget.Status.FAILED,
            ScrapeTarget.Status.PENDING,
            ScrapeTarget.Status.COVERED_BY_API,
        ):
            ScrapeTarget.objects.create(video=self._video("window"), status=status)
        self._video("window")
        # Priority 2: pending.
        ScrapeTarget.objects.create(video=self._video("", "a"))
        # Manual priority 5: one with, one without Research API infos.
        ScrapeTarget.objects.create(
            video=self._video("", "a", manual_priority=5),
            status=ScrapeTarget.Status.UNAVAILABLE,
        )
        self._video("window", manual_priority=5)

        counts = self._by_priority()

        def queue(priority: int) -> tuple[int, ...]:
            row = counts[priority]
            return (
                row["total"],
                row["scrape_success"],
                row["scrape_unavailable"],
                row["scrape_failed"],
                row["scrape_pending"],
                row["not_queued"],
                row["with_api_infos"],
            )

        self.assertEqual(queue(5), (2, 0, 1, 0, 0, 1, 1))
        self.assertEqual(queue(4), (2, 1, 0, 0, 0, 1, 2))
        # ``covered_by_api`` counts as not queued.
        self.assertEqual(queue(3), (6, 1, 1, 1, 1, 2, 0))
        self.assertEqual(queue(2), (1, 0, 0, 0, 1, 0, 1))
        self.assertEqual(queue(1), (0, 0, 0, 0, 0, 0, 0))


class PriorityCountsPlotTests(TestCase):
    _ROW = {
        "priority": 3,
        "label": "Donated in study period",
        "total": 6,
        "classified": 1,
        "metadata_only": 2,
        "waiting": 3,
        "classified_without_metadata": 0,
        "with_api_infos": 0,
        "scrape_success": 2,
        "scrape_unavailable": 1,
        "scrape_failed": 0,
        "scrape_pending": 1,
        "not_queued": 2,
    }

    def test_no_data(self):
        self.assertEqual(get_priority_counts_plot([]), {"html": None})

    def test_draws_scrape_queue_stack_and_api_infos_bar(self):
        html = get_priority_counts_plot([self._ROW])["html"]

        for name in (
            "Scraped",
            "Unavailable",
            "Failed",
            "Pending",
            "Not queued",
            "With Research API infos",
        ):
            self.assertIn(f'"name":"{name}"', html)
        self.assertIn('"offsetgroup":"scraping"', html)
        self.assertIn('"offsetgroup":"api"', html)
        self.assertIn('"height":960', html)

    def test_snapshot_without_scrape_counts_draws_zeros(self):
        old_row = {
            key: value
            for key, value in self._ROW.items()
            if not key.startswith("scrape_")
            and key not in ("not_queued", "with_api_infos")
        }

        self.assertIsNotNone(get_priority_counts_plot([old_row])["html"])


class GetSyncCoverageTests(TestCase):
    def test_fills_missing_days_with_zero_and_counts_distinct_items(self):
        keyword = Keyword.objects.create(name="test", added_by=DataOrigins.IMPORT)
        today = timezone.localdate()
        SyncAttempt.objects.create(
            keyword=keyword, target_date=today, status=SyncAttempt.Status.SUCCESS
        )
        SyncAttempt.objects.create(
            keyword=keyword, target_date=today, status=SyncAttempt.Status.RATE_LIMITED
        )

        coverage = get_sync_coverage("keyword", today - timedelta(days=1), today)

        by_date = {day["date"]: day for day in coverage}
        self.assertEqual(by_date[today]["attempted"], 1)
        self.assertEqual(by_date[today]["succeeded"], 1)
        self.assertEqual(by_date[today - timedelta(days=1)]["attempted"], 0)
        self.assertEqual(by_date[today - timedelta(days=1)]["succeeded"], 0)

    def test_monitored_counts_only_include_active_flag(self):
        Keyword.objects.create(name="on", added_by=DataOrigins.IMPORT, monitor_api=True)
        Keyword.objects.create(
            name="off", added_by=DataOrigins.IMPORT, monitor_api=False
        )
        TikTokUser.objects.create(
            name="on-user", added_by=DataOrigins.IMPORT, monitor_api=True
        )

        self.assertEqual(get_monitored_keyword_count(), 1)
        self.assertEqual(get_monitored_user_count(), 1)


def _tracker(
    target_date: date,
    videos: int | None,
    *,
    task_name: str = "daily_sync_keywords",
    pages: int = 1,
) -> ResearchAPIQueryTracker:
    """A finished sync run for ``target_date``; ``videos=None`` = no result."""
    return ResearchAPIQueryTracker.objects.create(
        start_time=timezone.now(),
        query_function=task_name,
        query_parameters={"target_date": target_date.isoformat()},
        query_result=(
            None
            if videos is None
            else {"videos_retrieved": videos, "pages_retrieved": pages}
        ),
    )


class GetSyncVideoCountsTests(TestCase):
    def setUp(self):
        self.end = timezone.localdate() - timedelta(days=4)
        self.start = self.end - timedelta(days=2)

    def _by_date(self, target_field: str = "keyword") -> dict:
        counts = get_sync_video_counts(target_field, self.start, self.end)
        return {day["date"]: day for day in counts}

    def test_sums_runs_for_the_same_target_date(self):
        _tracker(self.end, 10, pages=2)
        _tracker(self.end, 5, pages=1)

        day = self._by_date()[self.end]

        self.assertEqual(day["videos"], 15)
        self.assertEqual(day["pages"], 3)

    def test_distinguishes_no_result_from_zero_videos(self):
        _tracker(self.end, 0)
        # A run that never reported a result (still running, or reaped).
        _tracker(self.end - timedelta(days=1), None)

        by_date = self._by_date()

        self.assertEqual(by_date[self.end]["videos"], 0)
        self.assertIsNone(by_date[self.end - timedelta(days=1)]["videos"])
        self.assertIsNone(by_date[self.start]["videos"])

    def test_only_counts_runs_of_the_requested_target(self):
        _tracker(self.end, 7, task_name="daily_sync_users")

        self.assertIsNone(self._by_date("keyword")[self.end]["videos"])
        self.assertEqual(self._by_date("user")[self.end]["videos"], 7)

    def test_ignores_target_dates_outside_the_range(self):
        _tracker(self.end + timedelta(days=1), 3)

        self.assertEqual(
            [day["videos"] for day in self._by_date().values()], [None, None, None]
        )

    def test_runs_a_single_query(self):
        _tracker(self.end, 1)
        _tracker(self.start, 2)

        with self.assertNumQueries(1):
            get_sync_video_counts("keyword", self.start, self.end)


class GetSuspiciousSyncDaysTests(TestCase):
    def test_lists_only_days_with_successes_and_zero_videos_newest_first(self):
        d1, d2, d3, d4 = (date(2026, 9, n) for n in (1, 2, 3, 4))
        coverage = [
            {"date": d1, "attempted": 5, "succeeded": 5},
            {"date": d2, "attempted": 5, "succeeded": 5},  # videos came back
            {"date": d3, "attempted": 5, "succeeded": 0},  # nothing succeeded
            {"date": d4, "attempted": 5, "succeeded": 4},
        ]
        video_counts = [
            {"date": d1, "videos": 0, "pages": 1},
            {"date": d2, "videos": 12, "pages": 1},
            {"date": d3, "videos": 0, "pages": 0},
            {"date": d4, "videos": 0, "pages": 2},
        ]

        self.assertEqual(
            get_suspicious_sync_days(coverage, video_counts),
            [
                {"date": d4, "succeeded": 4, "pages": 2},
                {"date": d1, "succeeded": 5, "pages": 1},
            ],
        )

    def test_skips_days_without_a_reported_result(self):
        day = date(2026, 9, 1)

        self.assertEqual(
            get_suspicious_sync_days(
                [{"date": day, "attempted": 5, "succeeded": 5}],
                [{"date": day, "videos": None, "pages": None}],
            ),
            [],
        )


class MetadataDashboardSyncVideoCountsViewTests(TestCase):
    def setUp(self):
        self.url = reverse("metadata:dashboard")
        self.client.force_login(
            get_user_model().objects.create_superuser(
                username="admin", password="x", email="admin@example.com"
            )
        )
        cache.clear()
        self.addCleanup(cache.clear)
        refresh_dashboard_snapshot()

    def test_flags_day_with_successful_sync_but_no_videos(self):
        keyword = Keyword.objects.create(name="test", added_by=DataOrigins.IMPORT)
        day = timezone.localdate() - timedelta(days=4)
        SyncAttempt.objects.create(
            keyword=keyword, target_date=day, status=SyncAttempt.Status.SUCCESS
        )
        _tracker(day, 0)

        response = self.client.get(self.url)

        self.assertEqual(
            response.context["keyword_suspicious_days"],
            [{"date": day, "succeeded": 1, "pages": 1}],
        )
        self.assertEqual(response.context["user_suspicious_days"], [])
        self.assertContains(response, "Synced successfully, but no videos returned")

    def test_query_count_does_not_grow_with_the_number_of_runs(self):
        day = timezone.localdate() - timedelta(days=4)
        _tracker(day, 1)
        with CaptureQueriesContext(connection) as baseline:
            self.client.get(self.url)

        for offset in range(10):
            _tracker(day - timedelta(days=offset), offset)
            _tracker(day - timedelta(days=offset), 3, task_name="daily_sync_users")

        with self.assertNumQueries(len(baseline.captured_queries)):
            self.client.get(self.url)


def _aware(day: date) -> datetime:
    return timezone.make_aware(datetime.combine(day, datetime.min.time()))


class GetClassificationCoverageTests(TestCase):
    def test_counts_classified_against_total_with_api_info(self):
        today = timezone.localdate()
        v1 = TikTokVideo.objects.create(id_tiktok=1, added_by=DataOrigins.RESEARCH_API)
        v2 = TikTokVideo.objects.create(id_tiktok=2, added_by=DataOrigins.RESEARCH_API)
        APIVideoInfos.objects.create(video=v1, create_time=_aware(today))
        APIVideoInfos.objects.create(video=v2, create_time=_aware(today))
        TikTokVideoClassification.objects.create(video=v1)

        coverage = get_classification_coverage(today, today)

        self.assertEqual(coverage[0]["total"], 2)
        self.assertEqual(coverage[0]["classified"], 1)

    def test_counts_video_with_multiple_snapshots_on_a_day_once(self):
        today = timezone.localdate()
        video = TikTokVideo.objects.create(
            id_tiktok=1, added_by=DataOrigins.RESEARCH_API
        )
        APIVideoInfos.objects.create(video=video, create_time=_aware(today))
        APIVideoInfos.objects.create(
            video=video, create_time=_aware(today) + timedelta(hours=1)
        )
        TikTokVideoClassification.objects.create(video=video)

        coverage = get_classification_coverage(today, today)

        self.assertEqual(coverage[0]["total"], 1)
        self.assertEqual(coverage[0]["classified"], 1)

    def test_excludes_videos_published_outside_the_range(self):
        today = timezone.localdate()
        yesterday = today - timedelta(days=1)
        video = TikTokVideo.objects.create(
            id_tiktok=1, added_by=DataOrigins.RESEARCH_API
        )
        APIVideoInfos.objects.create(video=video, create_time=_aware(today))

        coverage = get_classification_coverage(yesterday, yesterday)

        self.assertEqual(coverage[0]["total"], 0)

    def test_ignores_snapshots_without_publish_date(self):
        today = timezone.localdate()
        video = TikTokVideo.objects.create(
            id_tiktok=1, added_by=DataOrigins.RESEARCH_API
        )
        APIVideoInfos.objects.create(video=video, create_time=None)

        coverage = get_classification_coverage(today, today)

        self.assertEqual(coverage[0]["total"], 0)

    def test_includes_last_moment_of_end_date_and_excludes_next_midnight(self):
        today = timezone.localdate()
        v1 = TikTokVideo.objects.create(id_tiktok=1, added_by=DataOrigins.RESEARCH_API)
        v2 = TikTokVideo.objects.create(id_tiktok=2, added_by=DataOrigins.RESEARCH_API)
        APIVideoInfos.objects.create(
            video=v1,
            create_time=_aware(today + timedelta(days=1)) - timedelta(seconds=1),
        )
        APIVideoInfos.objects.create(
            video=v2, create_time=_aware(today + timedelta(days=1))
        )

        coverage = get_classification_coverage(today, today)

        self.assertEqual(coverage[0]["total"], 1)


class DashboardSnapshotTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    def test_snapshot_is_none_until_refreshed(self):
        self.assertIsNone(get_dashboard_snapshot())

    def test_refresh_caches_origin_counts_and_whole_history(self):
        today = timezone.localdate()
        long_ago = today - timedelta(days=400)
        v1 = TikTokVideo.objects.create(id_tiktok=1, added_by=DataOrigins.RESEARCH_API)
        v2 = TikTokVideo.objects.create(id_tiktok=2, added_by=DataOrigins.RESEARCH_API)
        APIVideoInfos.objects.create(video=v1, create_time=_aware(today))
        APIVideoInfos.objects.create(video=v2, create_time=_aware(long_ago))
        TikTokVideoClassification.objects.create(video=v2)

        refresh_dashboard_snapshot()
        snapshot = get_dashboard_snapshot()

        self.assertEqual(snapshot["origin_counts"][0]["with_api_info"], 2)
        self.assertEqual(
            {row["priority"]: row["total"] for row in snapshot["priority_counts"]},
            {4: 0, 3: 0, 2: 2, 1: 0},
        )
        self.assertEqual(
            snapshot["classification_by_date"],
            {
                today.isoformat(): {"total": 1, "classified": 0},
                long_ago.isoformat(): {"total": 1, "classified": 1},
            },
        )

    @override_settings(
        METADATA_DASHBOARD_STATEMENT_TIMEOUT_MS=1500,
        METADATA_DASHBOARD_WORK_MEM="32MB",
    )
    def test_refresh_runs_in_a_transaction_with_its_own_limits(self):
        in_transaction = []

        def record(value: int | str) -> None:
            in_transaction.append(connection.in_atomic_block)

        metrics = "ddcs.metadata.dashboard.metrics"
        with (
            patch(f"{metrics}.set_local_statement_timeout", side_effect=record) as t,
            patch(f"{metrics}.set_local_work_mem", side_effect=record) as w,
        ):
            refresh_dashboard_snapshot()

        t.assert_called_once_with(1500)
        w.assert_called_once_with("32MB")
        self.assertEqual(in_transaction, [True, True])

    def test_task_refreshes_snapshot_and_clears_pending_flag(self):
        cache.set(_DASHBOARD_REFRESH_PENDING_KEY, True)

        refresh_metadata_dashboard()

        self.assertIsNotNone(get_dashboard_snapshot())
        self.assertIsNone(cache.get(_DASHBOARD_REFRESH_PENDING_KEY))

    def test_request_refresh_queues_only_once_while_pending(self):
        with patch("ddcs.metadata.tasks.refresh_metadata_dashboard.delay") as delay:
            self.assertTrue(request_dashboard_refresh())
            self.assertFalse(request_dashboard_refresh())

        delay.assert_called_once_with()


class MetadataDashboardSnapshotViewTests(TestCase):
    def setUp(self):
        self.url = reverse("metadata:dashboard")
        self.client.force_login(
            get_user_model().objects.create_superuser(
                username="admin", password="x", email="admin@example.com"
            )
        )
        cache.clear()
        self.addCleanup(cache.clear)

    def test_cache_miss_queues_refresh_and_still_renders(self):
        with (
            patch(_REQUEST_REFRESH) as request_refresh,
            patch(
                "ddcs.metadata.dashboard.metrics.get_video_counts_by_origin"
            ) as compute,
        ):
            response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        request_refresh.assert_called_once_with()
        compute.assert_not_called()
        self.assertIsNone(response.context["snapshot_computed_at"])
        self.assertEqual(response.context["origin_counts"], [])
        self.assertContains(response, "being computed")

    def test_cache_hit_serves_snapshot_without_queueing(self):
        video = TikTokVideo.objects.create(
            id_tiktok=1, added_by=DataOrigins.RESEARCH_API
        )
        APIVideoInfos.objects.create(
            video=video, create_time=_aware(timezone.localdate())
        )
        snapshot = refresh_dashboard_snapshot()
        # Added after the snapshot: must not show up until the next refresh.
        TikTokVideo.objects.create(id_tiktok=2, added_by=DataOrigins.RESEARCH_API)

        with patch(_REQUEST_REFRESH) as request_refresh:
            response = self.client.get(self.url)

        request_refresh.assert_not_called()
        self.assertEqual(
            response.context["snapshot_computed_at"], snapshot["computed_at"]
        )
        self.assertEqual(response.context["origin_counts"][0]["total"], 1)
        self.assertIsNotNone(response.context["classification_coverage_plot"]["html"])
        self.assertIsNotNone(response.context["priority_counts_plot"]["html"])
        self.assertContains(response, "Videos by priority")
        self.assertContains(response, "2: Research API only")
        self.assertNotContains(response, "Classification without metadata")

    def _age_snapshot(self, age: timedelta) -> dict:
        snapshot = refresh_dashboard_snapshot()
        snapshot["computed_at"] -= age
        cache.set("metadata:dashboard:snapshot", snapshot)
        return snapshot

    def test_snapshot_within_max_age_is_served_without_queueing(self):
        self._age_snapshot(SNAPSHOT_MAX_AGE - timedelta(minutes=1))

        with patch(_REQUEST_REFRESH) as request_refresh:
            response = self.client.get(self.url)

        request_refresh.assert_not_called()
        self.assertContains(response, "more than 6 hours later")

    def test_old_snapshot_queues_refresh_and_is_shown_meanwhile(self):
        snapshot = self._age_snapshot(SNAPSHOT_MAX_AGE + timedelta(minutes=1))

        with patch(_REQUEST_REFRESH) as request_refresh:
            response = self.client.get(self.url)

        request_refresh.assert_called_once_with()
        self.assertEqual(
            response.context["snapshot_computed_at"], snapshot["computed_at"]
        )

    def test_page_says_when_a_refresh_is_running_and_disables_the_button(self):
        refresh_dashboard_snapshot()
        cache.set(_DASHBOARD_REFRESH_PENDING_KEY, True)

        response = self.client.get(self.url)

        self.assertTrue(response.context["snapshot_refreshing"])
        self.assertContains(response, "Being recomputed")
        self.assertContains(response, "disabled>Refresh now</button>")

    def test_snapshot_from_before_the_priority_card_still_renders(self):
        snapshot = refresh_dashboard_snapshot()
        del snapshot["priority_counts"]
        cache.set("metadata:dashboard:snapshot", snapshot)

        with patch(_REQUEST_REFRESH):
            response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["priority_counts"], [])
        self.assertContains(response, "It appears with the next recompute.")

    def test_classification_without_metadata_gets_its_own_column(self):
        video = TikTokVideo.objects.create(id_tiktok=1)
        TikTokVideoClassification.objects.create(video=video)
        refresh_dashboard_snapshot()

        with patch(_REQUEST_REFRESH):
            response = self.client.get(self.url)

        self.assertContains(response, "Classification without metadata")

    def test_post_queues_refresh_and_redirects_to_same_range(self):
        url = f"{self.url}?start=2026-08-01&end=2026-08-31"

        with patch(_REQUEST_REFRESH) as request_refresh:
            response = self.client.post(url)

        request_refresh.assert_called_once_with()
        self.assertRedirects(response, url, fetch_redirect_response=False)


class GetScraperQueueTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    def test_empty_queue_lists_every_status_with_zero(self):
        queue = get_scraper_queue()

        self.assertEqual(queue["total"], 0)
        self.assertIsNone(queue["last_success_at"])
        self.assertIsNone(queue["last_run"])
        self.assertEqual(
            [row["status"] for row in queue["by_status"]], ScrapeTarget.Status.values
        )
        self.assertEqual({row["count"] for row in queue["by_status"]}, {0})

    def test_last_run_is_reported_and_rendered(self):
        record_last_run(
            {
                "scraped": 40,
                "unavailable": 3,
                "failed": 2,
                "blocked": 1,
                "captions_fetched": 25,
                "captions_failed": 4,
                "aborted": False,
                "seconds": 61.5,
                "videos_per_minute": 44.9,
            }
        )

        self.assertEqual(get_scraper_queue()["last_run"]["videos_per_minute"], 44.9)

        user = get_user_model().objects.create_superuser(
            username="admin", password="x", email="admin@example.com"
        )
        self.client.force_login(user)
        with patch(_REQUEST_REFRESH):
            response = self.client.get(reverse("metadata:dashboard"))

        self.assertContains(response, "44.9 videos/min")
        self.assertContains(response, "captions failed 4")
        self.assertNotContains(response, "aborted:")
        self.assertNotContains(response, "Scraping is paused")
        self.assertNotContains(response, "Resume scraping now")

    def test_counts_targets_per_status_and_reports_last_success(self):
        scraped_at = timezone.now()
        for id_tiktok, status, attempted_at in (
            (1, ScrapeTarget.Status.PENDING, None),
            (2, ScrapeTarget.Status.PENDING, None),
            (3, ScrapeTarget.Status.SUCCESS, scraped_at),
            (4, ScrapeTarget.Status.FAILED, scraped_at + timedelta(hours=1)),
        ):
            video = TikTokVideo.objects.create(
                id_tiktok=id_tiktok, added_by=DataOrigins.DONATION
            )
            ScrapeTarget.objects.create(
                video=video,
                status=status,
                last_attempted_at=attempted_at,
            )

        queue = get_scraper_queue()

        counts = {row["status"]: row["count"] for row in queue["by_status"]}
        self.assertEqual(queue["total"], 4)
        self.assertEqual(counts["pending"], 2)
        self.assertEqual(counts["success"], 1)
        self.assertEqual(counts["failed"], 1)
        self.assertEqual(counts["unavailable"], 0)
        self.assertEqual(queue["last_success_at"], scraped_at)


_SCRAPE_DELAY = "ddcs.metadata.dashboard.views.scrape_pending_videos.delay"


class ScraperCooldownDashboardTests(TestCase):
    def setUp(self):
        self.url = reverse("metadata:dashboard")
        cache.clear()
        self.addCleanup(cache.clear)
        self.client.force_login(
            get_user_model().objects.create_superuser(
                username="admin", password="x", email="admin@example.com"
            )
        )
        refresh_patcher = patch(_REQUEST_REFRESH)
        self.request_refresh = refresh_patcher.start()
        self.addCleanup(refresh_patcher.stop)

    def test_queue_reports_active_cooldown_only(self):
        self.assertIsNone(get_scraper_queue()["cooldown"])

        until = register_abort()
        register_abort()

        cooldown = get_scraper_queue()["cooldown"]
        self.assertEqual(cooldown["consecutive_aborts"], 2)
        self.assertGreater(cooldown["until"], until)

        expired = timezone.now() + timedelta(hours=3)
        with patch("ddcs.metadata.scraper.service.timezone.now", return_value=expired):
            self.assertIsNone(get_scraper_queue()["cooldown"])

    @override_settings(TIKTOK_SCRAPER_ENABLED=True)
    def test_paused_notice_shows_how_to_resume(self):
        register_abort()

        response = self.client.get(self.url)

        self.assertContains(response, "Scraping is paused until")
        self.assertContains(response, "after 1 aborted run in a row")
        self.assertContains(response, "Resume scraping now")
        self.assertContains(response, 'name="action" value="resume_scraper"')
        self.assertContains(response, "clear_cooldown()")
        self.assertContains(response, "scrape_pending_videos.delay()")

    @override_settings(TIKTOK_SCRAPER_ENABLED=False)
    def test_no_resume_button_while_the_scraper_is_disabled(self):
        register_abort()

        response = self.client.get(self.url)

        self.assertContains(response, "Scraping is paused until")
        self.assertNotContains(response, "Resume scraping now")
        self.assertContains(response, "clear_cooldown()")

    def test_last_run_shows_why_it_was_aborted(self):
        stats = {
            "scraped": 0,
            "unavailable": 0,
            "failed": 0,
            "blocked": 0,
            "captions_fetched": 0,
            "captions_failed": 0,
            "aborted": True,
            "seconds": 6.0,
            "videos_per_minute": 50.0,
        }
        for reason, text in (
            ("blocked", "TikTok refused several requests in a row"),
            ("consecutive_failures", "several videos in a row returned no usable data"),
        ):
            with self.subTest(reason=reason):
                record_last_run({**stats, "abort_reason": reason})
                self.assertContains(self.client.get(self.url), text)

    @override_settings(TIKTOK_SCRAPER_ENABLED=True)
    def test_resume_clears_cooldown_queues_a_run_and_redirects(self):
        register_abort()
        url = f"{self.url}?start=2026-08-01&end=2026-08-31"

        with patch(_SCRAPE_DELAY) as delay:
            response = self.client.post(url, {"action": "resume_scraper"})

        self.assertRedirects(response, url, fetch_redirect_response=False)
        self.assertIsNone(get_cooldown())
        delay.assert_called_once_with()
        self.request_refresh.assert_not_called()

    @override_settings(TIKTOK_SCRAPER_ENABLED=False)
    def test_resume_queues_no_run_while_the_scraper_is_disabled(self):
        register_abort()

        with patch(_SCRAPE_DELAY) as delay:
            self.client.post(self.url, {"action": "resume_scraper"})

        self.assertIsNone(get_cooldown())
        delay.assert_not_called()

    @override_settings(TIKTOK_SCRAPER_ENABLED=True)
    def test_refresh_button_still_refreshes_and_leaves_the_scraper_alone(self):
        register_abort()

        with patch(_SCRAPE_DELAY) as delay:
            self.client.post(self.url)

        self.request_refresh.assert_called_once_with()
        delay.assert_not_called()
        self.assertIsNotNone(get_cooldown())


class GetMediaQueueTests(TestCase):
    def _target(self, id_tiktok: int, status: str, **fields) -> MediaTarget:
        video = TikTokVideo.objects.create(
            id_tiktok=id_tiktok, added_by=DataOrigins.DONATION
        )
        return MediaTarget.objects.create(
            video=video, priority=5, status=status, **fields
        )

    def test_counts_targets_per_status_leases_and_stored_files(self):
        stored_at = timezone.now()
        self._target(1, MediaTarget.Status.PENDING)
        self._target(
            2,
            MediaTarget.Status.PENDING,
            claimed_until=stored_at + timedelta(minutes=30),
        )
        done = self._target(3, MediaTarget.Status.SUCCESS, last_attempted_at=stored_at)
        for index, size in ((1, 1000), (2, 2000)):
            MediaFile.objects.create(
                video=done.video,
                role=MediaFile.Role.IMAGE,
                index=index,
                path=f"slideshows/003/3/3_{index:02d}.jpg",
                size_bytes=size,
                sha256="a" * 64,
                stored_at=stored_at,
            )

        queue = get_media_queue()

        self.assertEqual(queue["total"], 3)
        self.assertEqual(
            {row["status"]: row["count"] for row in queue["by_status"]},
            dict.fromkeys(MediaTarget.Status.values, 0)
            | {MediaTarget.Status.PENDING: 2, MediaTarget.Status.SUCCESS: 1},
        )
        self.assertEqual(queue["leased"], 1)
        self.assertEqual(queue["last_success_at"], stored_at)
        self.assertEqual((queue["stored_files"], queue["stored_bytes"]), (2, 3000))

    def test_empty_queue_is_rendered(self):
        self.assertEqual(get_media_queue()["stored_bytes"], 0)

        user = get_user_model().objects.create_superuser(
            username="admin", password="x", email="admin@example.com"
        )
        self.client.force_login(user)
        with patch(_REQUEST_REFRESH):
            response = self.client.get(reverse("metadata:dashboard"))

        self.assertEqual(response.context["media_queue"]["total"], 0)
