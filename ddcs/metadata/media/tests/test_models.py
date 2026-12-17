from django.db import IntegrityError, transaction
from django.test import TestCase
from django.utils import timezone

from ddcs.metadata.media.models import MediaFile
from ddcs.metadata.models import DataOrigins, TikTokVideo

Role = MediaFile.Role


def _file(video: TikTokVideo, role: str, index: int, **kwargs) -> MediaFile:
    kwargs.setdefault("path", f"files/{video.id_tiktok}_{role}_{index}")
    return MediaFile.objects.create(
        video=video,
        role=role,
        index=index,
        size_bytes=1,
        sha256="0" * 64,
        stored_at=timezone.now(),
        **kwargs,
    )


class MediaFileTests(TestCase):
    def setUp(self):
        self.video = TikTokVideo.objects.create(
            id_tiktok=1, added_by=DataOrigins.DONATION
        )

    def test_slideshow_images_and_audio_can_be_stored(self):
        _file(self.video, Role.IMAGE, 1)
        _file(self.video, Role.IMAGE, 2)
        _file(self.video, Role.AUDIO, 0)

        self.assertEqual(self.video.media_files.count(), 3)

    def test_images_are_numbered_from_one(self):
        with self.assertRaises(IntegrityError):
            _file(self.video, Role.IMAGE, 0)

    def test_videos_and_audio_have_no_image_number(self):
        for role in (Role.VIDEO, Role.AUDIO):
            with (
                self.subTest(role=role),
                transaction.atomic(),
                self.assertRaises(IntegrityError),
            ):
                _file(self.video, role, 1)

    def test_a_video_has_one_file_per_role_and_number(self):
        _file(self.video, Role.IMAGE, 1)

        with self.assertRaises(IntegrityError):
            _file(self.video, Role.IMAGE, 1, path="files/other")
