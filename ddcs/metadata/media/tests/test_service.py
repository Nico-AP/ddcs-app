from datetime import UTC, datetime

from django.test import TestCase

from ddcs.metadata.donations.models import DonationVideoInfos
from ddcs.metadata.media.models import MediaTarget
from ddcs.metadata.media.service import BASELINE_PRIORITY, enqueue_media_targets
from ddcs.metadata.models import DataOrigins, TikTokVideo
from ddcs.metadata.scraper.models import ScrapeTarget

IN_WINDOW = datetime(2026, 8, 1, tzinfo=UTC)
BEFORE_WINDOW = datetime(2026, 5, 1, tzinfo=UTC)


def _video(id_tiktok: int, **kwargs) -> TikTokVideo:
    kwargs.setdefault("added_by", DataOrigins.DONATION)
    return TikTokVideo.objects.create(id_tiktok=id_tiktok, **kwargs)


def _donated(id_tiktok: int, *, in_window: bool = True, **counts) -> TikTokVideo:
    video = _video(id_tiktok)
    DonationVideoInfos.objects.create(
        video=video,
        last_interaction_at=IN_WINDOW if in_window else BEFORE_WINDOW,
        last_interaction_in_window_at=IN_WINDOW if in_window else None,
        **counts,
    )
    return video


class EnqueueMediaTargetsTests(TestCase):
    def test_window_video_is_ranked_by_its_scrape_target(self):
        video = _donated(1, watched_count=3)
        ScrapeTarget.objects.create(video=video, occurrence_count=7)

        result = enqueue_media_targets([video.pk])

        self.assertEqual(result.created, 1)
        target = MediaTarget.objects.get(video=video)
        self.assertEqual(target.priority, BASELINE_PRIORITY)
        self.assertEqual(target.donor_count, 7)
        self.assertEqual(target.last_interaction_at, IN_WINDOW)
        self.assertTrue(target.from_window)
        self.assertFalse(target.from_datapods)
        self.assertEqual(target.status, MediaTarget.Status.PENDING)

    def test_window_video_without_scrape_target_counts_one_donor(self):
        video = _donated(1, watched_count=4)

        enqueue_media_targets([video.pk])

        self.assertEqual(MediaTarget.objects.get(video=video).donor_count, 1)

    def test_datapods_video_gets_the_same_priority_without_ranking(self):
        video = _video(1, in_datapods=True)

        enqueue_media_targets([video.pk])

        target = MediaTarget.objects.get(video=video)
        self.assertEqual(target.priority, BASELINE_PRIORITY)
        self.assertEqual((target.donor_count, target.last_interaction_at), (0, None))
        self.assertEqual((target.from_window, target.from_datapods), (False, True))

    def test_videos_out_of_scope_are_not_queued(self):
        outside_window = _donated(1, in_window=False, watched_count=5)
        not_donated = _video(2)

        result = enqueue_media_targets([outside_window.pk, not_donated.pk])

        self.assertEqual((result.created, result.out_of_scope), (0, 2))
        self.assertFalse(MediaTarget.objects.exists())

    def test_existing_targets_keep_status_and_ranking(self):
        video = _donated(1, watched_count=3)
        MediaTarget.objects.create(
            video=video, priority=9, donor_count=1, status=MediaTarget.Status.SUCCESS
        )
        TikTokVideo.objects.filter(pk=video.pk).update(in_datapods=True)

        result = enqueue_media_targets([video.pk])

        self.assertEqual((result.created, result.already_queued), (0, 1))
        target = MediaTarget.objects.get(video=video)
        self.assertEqual(
            (target.status, target.priority, target.donor_count),
            (MediaTarget.Status.SUCCESS, 9, 1),
        )
        self.assertTrue(target.from_datapods)

    def test_dry_run_writes_nothing(self):
        video = _donated(1)

        result = enqueue_media_targets([video.pk], dry_run=True)

        self.assertEqual(result.created, 1)
        self.assertFalse(MediaTarget.objects.exists())
