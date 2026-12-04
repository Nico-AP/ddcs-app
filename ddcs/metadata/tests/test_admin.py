from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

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
