"""Queue the videos whose media files should be stored.

Semantics
---------
* In scope are videos watched, liked or bookmarked by a donor within the
  study window, and videos listed in Datapods. Every such video without a
  media target gets one.
* All targets start with the same priority; within it the queue is ordered
  by donor count and last interaction within the window (see
  ``ddcs.metadata.media.service.enqueue_media_targets``). Videos only in
  Datapods have neither and come after the window's videos.
* The ranking comes from the donation infos and scrape targets, which
  donations update one at a time and can miss or double-count. Run
  ``record_donated_videos`` first, which recounts all stored donations.
* Existing targets keep their status and ranking. Running the command again
  (after ``record_donated_videos``) queues videos that came in since, e.g.
  from late donations or imports; the ranking of existing targets is not
  updated.
* The videos are read in chunks of primary keys, each written on its own.
  An interrupted run is simply started again. Workers may keep running
  meanwhile.
* ``--reset-too-long`` first puts every ``too_long`` target back to
  ``pending``, for when ``MEDIA_MAX_DURATION_SECONDS`` was raised or
  removed. Targets still above the cap become ``too_long`` again when they
  come up in the queue.
* ``--dry-run`` counts what would be queued; nothing is written.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.core.management.base import BaseCommand, CommandError

from ddcs.metadata.media.models import MediaTarget
from ddcs.metadata.media.service import enqueue_media_targets, requeue_too_long_targets
from ddcs.metadata.models import TikTokVideo

if TYPE_CHECKING:
    from django.core.management import CommandParser

# Progress is printed after this many chunks.
_PROGRESS_EVERY = 100


class Command(BaseCommand):
    help = (
        "Queue every video from the study window or Datapods that has no media "
        "target yet. Use --dry-run to only count."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "--chunk-size",
            type=int,
            default=5000,
            help="Videos read and written at a time (default: 5000).",
        )
        parser.add_argument(
            "--reset-too-long",
            action="store_true",
            help="Put targets marked too long back in the queue first.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Only count what would be queued; nothing is written.",
        )

    def handle(
        self,
        *args,
        chunk_size: int,
        reset_too_long: bool,
        dry_run: bool,
        **options,
    ) -> None:
        if chunk_size < 1:
            msg = "--chunk-size must be at least 1."
            raise CommandError(msg)

        if reset_too_long:
            self._reset_too_long(dry_run=dry_run)

        videos = created = already_queued = out_of_scope = 0
        last_pk = 0
        chunks = 0
        while True:
            # Keyset pagination: every chunk is a short index range scan.
            pks = list(
                TikTokVideo.objects.filter(pk__gt=last_pk)
                .order_by("pk")
                .values_list("pk", flat=True)[:chunk_size]
            )
            if not pks:
                break
            last_pk = pks[-1]
            result = enqueue_media_targets(pks, dry_run=dry_run)
            videos += len(pks)
            created += result.created
            already_queued += result.already_queued
            out_of_scope += result.out_of_scope
            chunks += 1
            if chunks % _PROGRESS_EVERY == 0:
                self.stdout.write(f"  {videos} videos read, {created} to queue ...")

        created_label = "Targets to create" if dry_run else "Targets created"
        self.stdout.write(
            f"Videos read: {videos}\n"
            f"Out of scope: {out_of_scope}\n"
            f"Already queued: {already_queued}\n"
            f"{created_label}: {created}"
        )
        if dry_run:
            self.stdout.write("Dry run: nothing written.")
            return
        self.stdout.write(self.style.SUCCESS("Done."))

    def _reset_too_long(self, *, dry_run: bool) -> None:
        if dry_run:
            count = MediaTarget.objects.filter(
                status=MediaTarget.Status.TOO_LONG
            ).count()
            self.stdout.write(f"Too long, to put back in the queue: {count}")
            return
        self.stdout.write(
            f"Too long, put back in the queue: {requeue_too_long_targets()}"
        )
