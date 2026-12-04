from datetime import UTC, datetime
from io import StringIO

from django.core.management import CommandError, call_command
from django.test import TestCase

from ddcs.metadata.donations.models import DonationVideoInfos
from ddcs.metadata.models import DataOrigins, TikTokVideo
from ddcs.metadata.research_api.models import APIVideoInfos
from ddcs.metadata.scraper.models import ScrapeTarget, VideoInfosScraped

Status = ScrapeTarget.Status
OUTSIDE = datetime(2026, 10, 5, 10, tzinfo=UTC)


def _video(id_tiktok: int, added_by: str = DataOrigins.DONATION) -> TikTokVideo:
    return TikTokVideo.objects.create(id_tiktok=id_tiktok, added_by=added_by)


def _targets() -> dict[int, tuple[str, int, datetime | None]]:
    return {
        id_tiktok: (status, count, last)
        for id_tiktok, status, count, last in ScrapeTarget.objects.values_list(
            "video__id_tiktok", "status", "occurrence_count", "last_watched_at"
        )
    }


class EnqueueAllVideosTests(TestCase):
    def setUp(self):
        # Donated, interaction only outside the watch window: never queued.
        DonationVideoInfos.objects.create(
            video=_video(1),
            watched_count=3,
            liked_count=5,
            bookmarked_count=1,
            last_interaction_at=OUTSIDE,
        )
        # Only the Research API delivered it.
        APIVideoInfos.objects.create(video=_video(2, DataOrigins.RESEARCH_API))
        # Done already.
        ScrapeTarget.objects.create(
            video=_video(3), status=Status.SUCCESS, attempts=1, occurrence_count=7
        )
        ScrapeTarget.objects.create(
            video=_video(4), status=Status.UNAVAILABLE, attempts=3, unavailable_checks=3
        )
        # Skipped earlier for having Research API infos.
        ScrapeTarget.objects.create(
            video=_video(5), status=Status.COVERED_BY_API, occurrence_count=2
        )
        # Scraped, but without a target (e.g. stored before targets existed).
        VideoInfosScraped.objects.create(video=_video(6))

    def _run(self, *args: str) -> str:
        out = StringIO()
        call_command("enqueue_all_videos", *args, stdout=out)
        return out.getvalue()

    def test_queues_every_video_without_target_or_scraped_infos(self):
        out = self._run("--chunk-size", "2")

        self.assertEqual(
            _targets(),
            {
                # Ranked from its donation infos: highest per-kind count.
                1: (Status.PENDING, 5, OUTSIDE),
                2: (Status.PENDING, 0, None),
                3: (Status.SUCCESS, 7, None),
                4: (Status.UNAVAILABLE, 0, None),
                5: (Status.PENDING, 2, None),
            },
        )
        self.assertIn("Videos read: 6", out)
        self.assertIn("Already queued: 3", out)
        self.assertIn("Already scraped, without a target: 1", out)
        self.assertIn("Targets created: 2", out)
        self.assertIn("ranked from donation infos: 1", out)
        self.assertIn("without rank (queued last): 1", out)
        self.assertIn("Requeued, were covered_by_api: 1", out)

    def test_rerun_changes_nothing(self):
        self._run()
        before = _targets()

        out = self._run()

        self.assertEqual(_targets(), before)
        self.assertIn("Targets created: 0", out)
        self.assertIn("Requeued, were covered_by_api: 0", out)

    def test_dry_run_writes_nothing(self):
        before = _targets()

        out = self._run("--dry-run")

        self.assertEqual(_targets(), before)
        self.assertIn("Targets to create: 2", out)
        self.assertIn("To requeue, were covered_by_api: 1", out)
        self.assertIn("Dry run: nothing written.", out)

    def test_chunk_size_must_be_positive(self):
        with self.assertRaises(CommandError):
            self._run("--chunk-size", "0")
