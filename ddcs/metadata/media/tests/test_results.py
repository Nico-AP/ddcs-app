from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.authtoken.models import Token
from rest_framework.test import APITestCase

from ddcs.metadata.media.models import MediaFile, MediaTarget
from ddcs.metadata.models import DataOrigins, TikTokVideo
from ddcs.metadata.scraper.models import (
    ScrapeTarget,
    VideoInfosScraped,
    VideoStatisticsScraped,
)
from ddcs.metadata.scraper.service import ScraperService
from ddcs.metadata.scraper.tests.test_service import _PAYLOAD, _VTT

Status = MediaTarget.Status
CaptionStatus = VideoInfosScraped.CaptionStatus

ID = int(_PAYLOAD["id"])
VIDEO_PATH = f"videos/430/{ID}_360p_1fps.mp4"
SLIDESHOW_DIR = f"slideshows/430/{ID}/"
SHA = "a" * 64


def _video_media(**file_overrides) -> dict:
    file = {
        "path": VIDEO_PATH,
        "role": "video",
        "size_bytes": 1000,
        "sha256": SHA,
        "width": 360,
        "height": 640,
        "fps": 1.0,
        "duration": 19.0,
        "audio_mode": "copied",
        "audio_codec": "aac",
        **file_overrides,
    }
    return {
        "kind": "video",
        "files": [file],
        "source": {"variant": "play", "codec": "h264", "size_bytes": 5000},
        "encoder": {"ffmpeg_version": "7.1", "settings_id": "360p-1fps-crf28-v1"},
    }


def _slideshow_file(name: str, role: str = "image") -> dict:
    return {
        "path": f"{SLIDESHOW_DIR}{ID}_{name}",
        "role": role,
        "size_bytes": 100,
        "sha256": SHA,
    }


@override_settings(MEDIA_UNAVAILABLE_MAX_CHECKS=3, MEDIA_MAX_DOWNLOAD_ATTEMPTS=3)
class MediaResultsViewTests(APITestCase):
    def setUp(self):
        self.url = reverse("metadata:mediatarget-results")
        self.worker = self._make_user("worker")
        self.client.credentials(
            HTTP_AUTHORIZATION=f"Token {self.worker.auth_token.key}"
        )
        self.video = TikTokVideo.objects.create(
            id_tiktok=ID, added_by=DataOrigins.DONATION
        )
        self.target = MediaTarget.objects.create(
            video=self.video,
            priority=5,
            claimed_by=self.worker,
            claimed_by_label="vm-1",
            claimed_until=timezone.now() + timedelta(minutes=30),
        )

    def _make_user(self, username: str):
        user = get_user_model().objects.create_user(username=username, password="x")
        user.user_permissions.add(Permission.objects.get(codename="sync_media_targets"))
        Token.objects.create(user=user)
        return user

    def _submit(self, scraper_id: str = "vm-1", **result) -> dict:
        result.setdefault("id_tiktok", ID)
        response = self.client.post(
            self.url, {"scraper_id": scraper_id, "results": [result]}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return response.data["results"][0]

    def _success(self, **overrides) -> dict:
        return self._submit(
            **{
                "outcome": "success",
                "data": _PAYLOAD,
                "media": _video_media(),
                **overrides,
            }
        )

    def test_video_success_stores_page_data_and_file(self):
        entry = self._success()

        self.assertEqual(entry["status"], "stored")
        self.target.refresh_from_db()
        self.assertEqual(self.target.status, Status.SUCCESS)
        self.assertIsNone(self.target.claimed_until)
        self.assertEqual(VideoInfosScraped.objects.filter(video=self.video).count(), 1)
        self.assertEqual(
            VideoStatisticsScraped.objects.filter(video=self.video).count(), 1
        )
        file = MediaFile.objects.get(video=self.video)
        self.assertEqual(
            (file.role, file.index, file.path, file.sha256),
            (MediaFile.Role.VIDEO, 0, VIDEO_PATH, SHA),
        )
        self.assertEqual(
            (file.source_variant, file.settings_id), ("play", "360p-1fps-crf28-v1")
        )
        self.assertEqual(file.stored_by_label, "vm-1")

    def test_slideshow_success_stores_images_and_audio(self):
        media = {
            "kind": "slideshow",
            "files": [
                _slideshow_file("01.jpg"),
                _slideshow_file("02.jpg"),
                _slideshow_file("audio.mp3", role="audio"),
            ],
        }

        entry = self._success(media=media)

        self.assertEqual(entry["status"], "stored")
        self.assertEqual(
            set(MediaFile.objects.values_list("role", "index")),
            {("image", 1), ("image", 2), ("audio", 0)},
        )

    def test_files_elsewhere_than_handed_out_are_rejected(self):
        cases = {
            "wrong video path": _video_media(path="videos/000/other.mp4"),
            "slideshow file outside its folder": {
                "kind": "slideshow",
                "files": [
                    {**_slideshow_file("01.jpg"), "path": f"elsewhere/{ID}_01.jpg"}
                ],
            },
            "image numbers with a gap": {
                "kind": "slideshow",
                "files": [_slideshow_file("01.jpg"), _slideshow_file("03.jpg")],
            },
            "audio without images": {
                "kind": "slideshow",
                "files": [_slideshow_file("audio.mp3", role="audio")],
            },
            "audio marked as image": {
                "kind": "slideshow",
                "files": [_slideshow_file("01.jpg"), _slideshow_file("audio.mp3")],
            },
            "video without encoder": {**_video_media(), "encoder": None},
        }
        for case, media in cases.items():
            with self.subTest(case=case):
                reported = {
                    key: value for key, value in media.items() if value is not None
                }

                entry = self._success(media=reported)

                self.assertEqual(entry["status"], "invalid")
                self.target.refresh_from_db()
                self.assertEqual(self.target.status, Status.PENDING)
                self.assertFalse(MediaFile.objects.exists())

    def test_data_of_another_video_is_rejected(self):
        entry = self._success(data={**_PAYLOAD, "id": "1"})

        self.assertEqual(entry["status"], "invalid")
        self.assertFalse(VideoInfosScraped.objects.exists())

    def test_only_the_account_and_name_that_claimed_may_report(self):
        other_name = self._success(scraper_id="vm-2")
        self.client.credentials(
            HTTP_AUTHORIZATION=f"Token {self._make_user('other').auth_token.key}"
        )
        other_account = self._success()

        self.assertEqual(
            (other_name["status"], other_account["status"]),
            ("not_claimed", "not_claimed"),
        )
        self.assertFalse(MediaFile.objects.exists())

    def test_failure_counts_only_for_its_stage(self):
        entry = self._submit(
            outcome="failed",
            error_stage="compress",
            error_type="FFmpegError",
            error_msg="x",
        )

        self.assertEqual(entry["status"], "recorded")
        self.target.refresh_from_db()
        self.assertEqual(self.target.status, Status.FAILED)
        self.assertEqual(
            (
                self.target.page_attempts,
                self.target.download_attempts,
                self.target.compress_attempts,
            ),
            (0, 0, 1),
        )
        self.assertEqual(
            (self.target.last_error_stage, self.target.last_error_type),
            ("compress", "FFmpegError"),
        )
        self.assertIsNone(self.target.claimed_until)

    def test_failure_at_the_stage_limit_gives_the_target_up(self):
        self.target.download_attempts = 2
        self.target.save()

        self._submit(outcome="failed", error_stage="download")

        self.target.refresh_from_db()
        self.assertEqual(self.target.status, Status.GAVE_UP)
        self.assertEqual(self.target.download_attempts, 3)

    def test_failure_needs_a_stage(self):
        entry = self._submit(outcome="failed")

        self.assertEqual(entry["status"], "invalid")

    def test_unavailable_counts_a_check(self):
        self._submit(outcome="unavailable", tiktok_status_code=10204)

        self.target.refresh_from_db()
        self.assertEqual(self.target.status, Status.UNAVAILABLE)
        self.assertEqual(
            (self.target.unavailable_checks, self.target.tiktok_status_code), (1, 10204)
        )

    def test_too_long_is_recorded(self):
        self._submit(outcome="too_long")

        self.target.refresh_from_db()
        self.assertEqual(self.target.status, Status.TOO_LONG)

    def test_too_long_with_data_stores_the_page_as_a_new_scrape(self):
        entry = self._submit(outcome="too_long", data=_PAYLOAD)

        self.assertEqual(entry["status"], "stored")
        self.target.refresh_from_db()
        self.assertEqual(self.target.status, Status.TOO_LONG)
        self.assertEqual(
            VideoStatisticsScraped.objects.filter(video=self.video).count(), 1
        )
        self.assertFalse(MediaFile.objects.exists())

    def test_too_long_with_data_of_another_video_is_rejected(self):
        entry = self._submit(outcome="too_long", data={**_PAYLOAD, "id": "1"})

        self.assertEqual(entry["status"], "invalid")
        self.target.refresh_from_db()
        self.assertEqual(self.target.status, Status.PENDING)

    def test_too_long_is_recorded_even_if_the_page_cannot_be_stored(self):
        with patch.object(ScraperService, "store_video", side_effect=ValueError("odd")):
            entry = self._submit(outcome="too_long", data=_PAYLOAD)

        self.assertEqual(entry["status"], "recorded")
        self.target.refresh_from_db()
        self.assertEqual(self.target.status, Status.TOO_LONG)

    def test_released_target_returns_to_the_queue_without_an_attempt(self):
        entry = self._submit(outcome="released")

        self.assertEqual(entry["status"], "released")
        self.target.refresh_from_db()
        self.assertEqual(self.target.status, Status.PENDING)
        self.assertIsNone(self.target.claimed_until)
        self.assertIsNone(self.target.last_attempted_at)

    def test_finished_target_takes_no_further_results(self):
        self._success()

        entry = self._submit(outcome="failed", error_stage="page")

        self.assertEqual(entry["status"], "already_done")

    def test_pending_metadata_target_counts_as_scraped(self):
        scrape_target = ScrapeTarget.objects.create(video=self.video)

        self._success()

        scrape_target.refresh_from_db()
        self.assertEqual(scrape_target.status, ScrapeTarget.Status.SUCCESS)

    def test_metadata_target_leased_by_a_scraper_is_left_alone(self):
        scrape_target = ScrapeTarget.objects.create(
            video=self.video, claimed_until=timezone.now() + timedelta(minutes=30)
        )

        self._success()

        scrape_target.refresh_from_db()
        self.assertEqual(scrape_target.status, ScrapeTarget.Status.PENDING)

    def test_fetched_caption_is_stored(self):
        self._success(caption={"status": "fetched", "vtt": _VTT, "language": "deu-DE"})

        infos = VideoInfosScraped.objects.get()
        self.assertEqual(infos.caption_status, CaptionStatus.FETCHED)
        self.assertEqual(infos.voice_to_text, "Hallo zusammen")
        self.assertIsNotNone(infos.caption_fetched_at)

    def _infos(self, caption_status: str = CaptionStatus.NOT_REQUESTED, **kwargs):
        return VideoInfosScraped.objects.create(
            video=self.video, caption_status=caption_status, **kwargs
        )

    def test_known_video_gets_only_a_new_statistics_row(self):
        infos = self._infos(description="as first scraped")
        VideoStatisticsScraped.objects.create(video=self.video, view_count=1)

        entry = self._success()

        self.assertEqual(entry["status"], "stored")
        self.assertEqual(list(VideoInfosScraped.objects.all()), [infos])
        self.assertEqual(
            VideoStatisticsScraped.objects.filter(video=self.video).count(), 2
        )
        self.video.refresh_from_db()
        self.assertIsNotNone(self.video.scraped_at)

    def test_fetched_caption_fills_the_newest_infos_of_a_known_video(self):
        infos = self._infos(CaptionStatus.FAILED)

        self._success(caption={"status": "fetched", "vtt": _VTT, "language": "deu-DE"})

        infos.refresh_from_db()
        self.assertEqual(VideoInfosScraped.objects.count(), 1)
        self.assertEqual(infos.caption_status, CaptionStatus.FETCHED)
        self.assertEqual(infos.voice_to_text, "Hallo zusammen")
        self.assertIsNotNone(infos.caption_fetched_at)

    def test_settled_caption_of_a_known_video_is_not_overwritten(self):
        infos = self._infos(CaptionStatus.FETCHED, caption_vtt=_VTT)

        self._success(caption={"status": "none_available"})

        infos.refresh_from_db()
        self.assertEqual(
            (infos.caption_status, infos.caption_vtt), (CaptionStatus.FETCHED, _VTT)
        )

    def test_data_that_cannot_be_stored_fails_the_page_stage(self):
        with patch.object(ScraperService, "store_video", side_effect=ValueError("odd")):
            entry = self._success()

        self.assertEqual(entry["status"], "invalid")
        self.target.refresh_from_db()
        self.assertEqual(
            (self.target.status, self.target.page_attempts), (Status.FAILED, 1)
        )
        self.assertFalse(MediaFile.objects.exists())
