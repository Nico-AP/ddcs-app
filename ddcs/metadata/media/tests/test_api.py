from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import override_settings
from django.urls import reverse
from rest_framework import status
from rest_framework.authtoken.models import Token
from rest_framework.test import APITestCase

from ddcs.metadata.media.models import MediaTarget
from ddcs.metadata.models import DataOrigins, TikTokVideo
from ddcs.metadata.scraper.models import VideoInfosScraped

CaptionStatus = VideoInfosScraped.CaptionStatus


def _target(id_tiktok: int, **kwargs) -> MediaTarget:
    video = TikTokVideo.objects.create(
        id_tiktok=id_tiktok, added_by=DataOrigins.DONATION
    )
    kwargs.setdefault("priority", 5)
    return MediaTarget.objects.create(video=video, **kwargs)


@override_settings(MEDIA_MAX_DURATION_SECONDS=None)
class MediaTargetClaimViewTests(APITestCase):
    def setUp(self):
        self.url = reverse("metadata:mediatarget-claim")
        self.worker = self._make_user("worker", permitted=True)
        self._authenticate(self.worker)

    def _make_user(self, username: str, *, permitted: bool):
        user = get_user_model().objects.create_user(username=username, password="x")
        if permitted:
            user.user_permissions.add(
                Permission.objects.get(codename="sync_media_targets")
            )
        Token.objects.create(user=user)
        return user

    def _authenticate(self, user) -> None:
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {user.auth_token.key}")

    def test_anonymous_requests_are_rejected(self):
        self.client.credentials()

        response = self.client.post(self.url, {"scraper_id": "vm-1"}, format="json")

        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_accounts_without_the_permission_are_rejected(self):
        self._authenticate(self._make_user("metadata_scraper", permitted=False))

        response = self.client.post(self.url, {"scraper_id": "vm-1"}, format="json")

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_claim_returns_paths_caption_need_and_lease(self):
        target = _target(7470493179767344430)

        response = self.client.post(
            self.url, {"limit": 5, "scraper_id": "vm-1"}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.data["results"],
            [
                {
                    "id_tiktok": 7470493179767344430,
                    "need_caption": True,
                    "max_duration": None,
                    "paths": {
                        "video": "videos/430/7470493179767344430_360p_1fps.mp4",
                        "slideshow_dir": "slideshows/430/7470493179767344430/",
                    },
                }
            ],
        )
        target.refresh_from_db()
        self.assertEqual(
            (target.claimed_by, target.claimed_by_label), (self.worker, "vm-1")
        )
        self.assertIsNotNone(response.data["lease_expires_at"])

    @override_settings(MEDIA_MAX_DURATION_SECONDS=600)
    def test_claim_passes_on_the_length_cap(self):
        _target(1)

        response = self.client.post(self.url, {"scraper_id": "vm-1"}, format="json")

        self.assertEqual(response.data["results"][0]["max_duration"], 600)

    def test_shard_folder_has_three_digits(self):
        _target(7)

        response = self.client.post(self.url, {"scraper_id": "vm-1"}, format="json")

        self.assertEqual(
            response.data["results"][0]["paths"]["video"], "videos/007/7_360p_1fps.mp4"
        )

    def test_empty_queue_returns_no_results(self):
        response = self.client.post(self.url, {"scraper_id": "vm-1"}, format="json")

        self.assertEqual(response.data["results"], [])

    def test_limit_outside_the_allowed_range_is_rejected(self):
        for limit in (0, 101):
            with self.subTest(limit=limit):
                response = self.client.post(
                    self.url, {"limit": limit, "scraper_id": "vm-1"}, format="json"
                )

                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_worker_name_is_required(self):
        for data in ({}, {"scraper_id": ""}):
            with self.subTest(data=data):
                response = self.client.post(self.url, data, format="json")

                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
