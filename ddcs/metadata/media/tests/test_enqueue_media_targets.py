from io import StringIO

from django.core.management import CommandError, call_command
from django.test import TestCase

from ddcs.metadata.media.models import MediaTarget
from ddcs.metadata.models import DataOrigins, TikTokVideo


class EnqueueMediaTargetsCommandTests(TestCase):
    def setUp(self):
        for id_tiktok in (1, 2, 3):
            TikTokVideo.objects.create(
                id_tiktok=id_tiktok,
                added_by=DataOrigins.DATAPODS,
                in_datapods=id_tiktok != 3,
            )

    def _run(self, *args: str) -> str:
        out = StringIO()
        call_command("enqueue_media_targets", *args, stdout=out)
        return out.getvalue()

    def test_queues_videos_in_scope_across_chunks(self):
        output = self._run("--chunk-size", "1")

        self.assertEqual(
            set(MediaTarget.objects.values_list("video__id_tiktok", flat=True)), {1, 2}
        )
        self.assertIn("Targets created: 2", output)
        self.assertIn("Out of scope: 1", output)

    def test_repeated_run_creates_nothing(self):
        self._run()

        output = self._run()

        self.assertIn("Targets created: 0", output)
        self.assertIn("Already queued: 2", output)

    def test_dry_run_writes_nothing(self):
        output = self._run("--dry-run")

        self.assertIn("Targets to create: 2", output)
        self.assertFalse(MediaTarget.objects.exists())

    def test_chunk_size_must_be_positive(self):
        with self.assertRaises(CommandError):
            self._run("--chunk-size", "0")

    def test_reset_too_long_puts_targets_back_in_the_queue(self):
        self._run()
        MediaTarget.objects.update(status=MediaTarget.Status.TOO_LONG)

        output = self._run("--reset-too-long")

        self.assertIn("Too long, put back in the queue: 2", output)
        self.assertFalse(
            MediaTarget.objects.exclude(status=MediaTarget.Status.PENDING).exists()
        )

    def test_reset_too_long_in_a_dry_run_only_counts(self):
        self._run()
        MediaTarget.objects.update(status=MediaTarget.Status.TOO_LONG)

        output = self._run("--reset-too-long", "--dry-run")

        self.assertIn("Too long, to put back in the queue: 2", output)
        self.assertEqual(
            MediaTarget.objects.filter(status=MediaTarget.Status.TOO_LONG).count(), 2
        )
