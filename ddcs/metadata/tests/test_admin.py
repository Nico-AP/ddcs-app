from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from ddcs.metadata.donations.models import DonationVideoInfos
from ddcs.metadata.media.models import MediaFile, MediaTarget
from ddcs.metadata.models import DataOrigins, TikTokVideo
from ddcs.metadata.scraper.models import ScrapeTarget


class ScrapeTargetAdminTests(TestCase):
    """The queue is large: the changelist must not scan the whole table."""

    @classmethod
    def setUpTestData(cls):
        cls.admin = get_user_model().objects.create_superuser(
            username="admin", email="admin@example.com", password="x"
        )
        for id_tiktok in (111, 1112, 2111):
            video = TikTokVideo.objects.create(
                id_tiktok=id_tiktok, added_by=DataOrigins.DONATION
            )
            ScrapeTarget.objects.create(video=video, last_error_type="SomeError")

    def setUp(self):
        self.client.force_login(self.admin)
        self.url = reverse("admin:ddcs_metadata_scraper_scrapetarget_changelist")

    def _get(self, params: dict | None = None) -> tuple:
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get(self.url, params or {})
        sqls = [q["sql"] for q in ctx.captured_queries if "scrapetarget" in q["sql"]]
        return response, sqls

    def test_changelist_runs_no_distinct_and_one_count(self):
        response, sqls = self._get({"status__exact": "pending"})

        self.assertEqual(response.status_code, 200)
        self.assertFalse([s for s in sqls if "DISTINCT" in s.upper()])
        self.assertEqual(len([s for s in sqls if "COUNT(" in s.upper()]), 1)

    def test_search_matches_id_exactly(self):
        response, sqls = self._get({"q": "111"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [t.video.id_tiktok for t in response.context["cl"].result_list], [111]
        )
        self.assertFalse([s for s in sqls if " LIKE " in s.upper()])

    def test_search_with_non_numeric_term_does_not_fail(self):
        response, _ = self._get({"q": "abc"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(response.context["cl"].result_list), [])


class MediaAdminTests(TestCase):
    """The media tables are large: their changelists must not scan them."""

    @classmethod
    def setUpTestData(cls):
        cls.admin = get_user_model().objects.create_superuser(
            username="admin", email="admin@example.com", password="x"
        )
        for id_tiktok in (111, 1112):
            video = TikTokVideo.objects.create(
                id_tiktok=id_tiktok, added_by=DataOrigins.DONATION
            )
            MediaTarget.objects.create(video=video, priority=5)
            cls.file = MediaFile.objects.create(
                video=video,
                role=MediaFile.Role.VIDEO,
                path=f"videos/{id_tiktok}.mp4",
                size_bytes=1,
                sha256="a" * 64,
                stored_at=timezone.now(),
            )

    def setUp(self):
        self.client.force_login(self.admin)

    def _get(self, model: str, params: dict) -> tuple:
        url = reverse(f"admin:ddcs_metadata_media_{model}_changelist")
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get(url, params)
        sqls = [q["sql"] for q in ctx.captured_queries if model in q["sql"]]
        return response, sqls

    def test_changelists_search_ids_exactly_without_scans(self):
        for model, params in (
            ("mediatarget", {"q": "111", "status__exact": "pending"}),
            ("mediafile", {"q": "111", "role__exact": "video"}),
        ):
            with self.subTest(model=model):
                response, sqls = self._get(model, params)

                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    [row.video.id_tiktok for row in response.context["cl"].result_list],
                    [111],
                )
                self.assertFalse([s for s in sqls if " LIKE " in s.upper()])
                self.assertFalse([s for s in sqls if "DISTINCT" in s.upper()])
                self.assertEqual(len([s for s in sqls if "COUNT(" in s.upper()]), 1)

    def test_stored_files_cannot_be_deleted(self):
        url = reverse("admin:ddcs_metadata_media_mediafile_delete", args=[self.file.pk])

        response = self.client.post(url, {"post": "yes"})

        self.assertEqual(response.status_code, 403)
        self.assertTrue(MediaFile.objects.filter(pk=self.file.pk).exists())


class DonationVideoInfosAdminTests(TestCase):
    """The table has a row per donated video: the search must use the index."""

    @classmethod
    def setUpTestData(cls):
        cls.admin = get_user_model().objects.create_superuser(
            username="admin", email="admin@example.com", password="x"
        )
        for id_tiktok in (111, 1112):
            video = TikTokVideo.objects.create(
                id_tiktok=id_tiktok, added_by=DataOrigins.DONATION
            )
            DonationVideoInfos.objects.create(video=video)

    def setUp(self):
        self.client.force_login(self.admin)
        self.url = reverse(
            "admin:ddcs_metadata_donations_donationvideoinfos_changelist"
        )

    def _get(self, query: str) -> tuple:
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get(self.url, {"q": query})
        sqls = [
            q["sql"] for q in ctx.captured_queries if "donationvideoinfos" in q["sql"]
        ]
        return response, sqls

    def test_search_matches_id_exactly(self):
        response, sqls = self._get("111")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [row.video.id_tiktok for row in response.context["cl"].result_list], [111]
        )
        self.assertFalse([s for s in sqls if " LIKE " in s.upper()])

    def test_search_with_non_numeric_term_does_not_fail(self):
        response, _ = self._get("abc")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(response.context["cl"].result_list), [])
