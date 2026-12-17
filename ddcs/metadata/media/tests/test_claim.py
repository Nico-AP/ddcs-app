from datetime import UTC, datetime, timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from ddcs.metadata.media.models import MediaTarget
from ddcs.metadata.media.service import claim_media_targets, requeue_too_long_targets
from ddcs.metadata.models import DataOrigins, TikTokVideo
from ddcs.metadata.research_api.models import APIVideoInfos
from ddcs.metadata.scraper.models import VideoInfosScraped

Status = MediaTarget.Status
EARLY = datetime(2026, 7, 10, tzinfo=UTC)
LATE = datetime(2026, 9, 10, tzinfo=UTC)


def _target(id_tiktok: int, **kwargs) -> MediaTarget:
    video = TikTokVideo.objects.create(
        id_tiktok=id_tiktok, added_by=DataOrigins.DONATION
    )
    kwargs.setdefault("priority", 5)
    return MediaTarget.objects.create(video=video, **kwargs)


def _claimed_ids(targets: list[MediaTarget]) -> list[int]:
    return [target.video.id_tiktok for target in targets]


@override_settings(
    MEDIA_LEASE_MINUTES=60,
    MEDIA_MAX_DURATION_SECONDS=None,
    MEDIA_MAX_PAGE_ATTEMPTS=3,
    MEDIA_MAX_DOWNLOAD_ATTEMPTS=3,
    MEDIA_MAX_COMPRESS_ATTEMPTS=2,
    MEDIA_RETRY_AFTER_HOURS=6,
    MEDIA_UNAVAILABLE_MAX_CHECKS=3,
)
class ClaimMediaTargetsTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="worker", password="x"
        )

    def _claim(self, limit: int = 10) -> list[MediaTarget]:
        targets, _ = claim_media_targets(self.user, limit, label="vm-1")
        return targets

    def test_queue_order_is_priority_then_donors_then_recency(self):
        _target(1, donor_count=0)
        _target(2, donor_count=3, last_interaction_at=EARLY)
        _target(3, donor_count=3, last_interaction_at=LATE)
        _target(4, donor_count=9, last_interaction_at=EARLY)
        _target(5, priority=8, donor_count=1, last_interaction_at=EARLY)

        self.assertEqual(_claimed_ids(self._claim()), [5, 4, 3, 2, 1])

    def test_claimed_targets_are_leased_to_the_worker(self):
        _target(1, donor_count=1, last_interaction_at=EARLY)

        targets, claimed_until = claim_media_targets(self.user, 10, label="vm-1")

        target = MediaTarget.objects.get()
        self.assertEqual(
            (target.claimed_by, target.claimed_by_label), (self.user, "vm-1")
        )
        self.assertEqual(target.claimed_until, claimed_until)
        self.assertAlmostEqual(
            claimed_until,
            timezone.now() + timedelta(minutes=60),
            delta=timedelta(seconds=5),
        )
        self.assertEqual(targets[0].claimed_until, claimed_until)

    def test_targets_under_a_running_lease_are_passed_over(self):
        _target(1, claimed_until=timezone.now() + timedelta(minutes=5))
        _target(2, claimed_until=timezone.now() - timedelta(minutes=5))

        self.assertEqual(_claimed_ids(self._claim()), [2])

    def test_limit_is_respected(self):
        for id_tiktok in range(1, 6):
            _target(id_tiktok)

        self.assertEqual(len(self._claim(limit=2)), 2)

    def test_failed_targets_are_retried_after_the_waiting_time(self):
        long_ago = timezone.now() - timedelta(hours=7)
        _target(1, status=Status.FAILED, last_attempted_at=timezone.now())
        _target(2, status=Status.FAILED, last_attempted_at=long_ago, page_attempts=1)

        self.assertEqual(_claimed_ids(self._claim()), [2])

    def test_failed_targets_stay_failed_once_a_stage_reached_its_limit(self):
        long_ago = timezone.now() - timedelta(hours=7)
        _target(1, status=Status.FAILED, last_attempted_at=long_ago, page_attempts=3)
        _target(
            2, status=Status.FAILED, last_attempted_at=long_ago, compress_attempts=2
        )
        _target(
            3, status=Status.FAILED, last_attempted_at=long_ago, download_attempts=2
        )

        self.assertEqual(_claimed_ids(self._claim()), [3])

    def test_unavailable_targets_are_checked_again_once_nothing_else_is_due(self):
        _target(1, status=Status.UNAVAILABLE, unavailable_checks=2)
        _target(2, status=Status.UNAVAILABLE, unavailable_checks=1)
        _target(3, status=Status.UNAVAILABLE, unavailable_checks=3)
        _target(4, donor_count=0)

        self.assertEqual(_claimed_ids(self._claim()), [4, 2, 1])

    def test_finished_targets_are_not_claimed(self):
        _target(1, status=Status.SUCCESS)
        _target(2, status=Status.TOO_LONG)

        self.assertEqual(self._claim(), [])

    @override_settings(MEDIA_MAX_DURATION_SECONDS=600)
    def test_videos_known_to_be_too_long_are_marked_and_not_handed_out(self):
        scraped = _target(1, donor_count=3)
        VideoInfosScraped.objects.create(video=scraped.video, duration=900)
        from_api = _target(2, donor_count=2)
        APIVideoInfos.objects.create(video=from_api.video, duration=601)
        short = _target(3, donor_count=1)
        VideoInfosScraped.objects.create(video=short.video, duration=60)
        _target(4, donor_count=0)

        claimed = self._claim(limit=2)

        self.assertEqual(_claimed_ids(claimed), [3, 4])
        self.assertEqual(
            set(
                MediaTarget.objects.filter(status=Status.TOO_LONG).values_list(
                    "pk", flat=True
                )
            ),
            {scraped.pk, from_api.pk},
        )

    def test_without_a_length_cap_durations_are_not_checked(self):
        target = _target(1)
        VideoInfosScraped.objects.create(video=target.video, duration=10_000)

        self.assertEqual(_claimed_ids(self._claim()), [1])


class RequeueTooLongTargetsTests(TestCase):
    def test_too_long_targets_go_back_to_pending(self):
        _target(1, status=Status.TOO_LONG)
        _target(2, status=Status.SUCCESS)

        self.assertEqual(requeue_too_long_targets(), 1)

        self.assertEqual(
            dict(MediaTarget.objects.values_list("video__id_tiktok", "status")),
            {1: Status.PENDING, 2: Status.SUCCESS},
        )
