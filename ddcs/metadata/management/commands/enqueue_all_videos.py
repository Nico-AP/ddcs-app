"""Queue every video in the database that has not been queued for scraping.

Meant to widen the scrape queue at once to all videos: donated videos
without an interaction in the watch window, and videos that only have
Research API infos. New donations queue their videos themselves (see
``ddcs.metadata.donations.service.queue_entries``).

Semantics
---------
* Every ``TikTokVideo`` without a scrape target and without scraped infos
  gets a target. Existing targets keep their status and ranking, so nothing
  that was scraped, or given up on, is queued again.
* Donated videos are ranked from their ``DonationVideoInfos``: most recent
  interaction at any time, and the highest per-kind donor count. Videos
  without donation infos get no rank and come last in the queue.
* Targets marked ``covered_by_api`` (skipped earlier because the Research
  API had the video) become ``pending`` again.
* The videos are read in chunks of primary keys, each written on its own.
  The command can be repeated: a second run changes nothing, so an
  interrupted one is simply started again. The scraper may keep running
  meanwhile.
* ``--dry-run`` counts what would be queued; nothing is written.

See docs/8_scraper.md.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.core.management.base import BaseCommand, CommandError

from ddcs.metadata.models import TikTokVideo
from ddcs.metadata.scraper.service import queue_unqueued_videos, requeue_covered_by_api

if TYPE_CHECKING:
    from django.core.management import CommandParser

# Progress is printed after this many chunks.
_PROGRESS_EVERY = 100


class Command(BaseCommand):
    help = (
        "Queue every video that has no scrape target and no scraped infos, "
        "and put targets skipped for having Research API infos back in the "
        "queue. Use --dry-run to only count."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "--chunk-size",
            type=int,
            default=5000,
            help="Videos read and written at a time (default: 5000).",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Only count what would be queued; nothing is written.",
        )

    def handle(self, *args, chunk_size: int, dry_run: bool, **options) -> None:
        if chunk_size < 1:
            msg = "--chunk-size must be at least 1."
            raise CommandError(msg)

        requeued = requeue_covered_by_api(dry_run=dry_run)

        videos = created = ranked = already_queued = already_scraped = 0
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
            result = queue_unqueued_videos(pks, dry_run=dry_run)
            videos += len(pks)
            created += result.created
            ranked += result.ranked
            already_queued += result.already_queued
            already_scraped += result.already_scraped
            chunks += 1
            if chunks % _PROGRESS_EVERY == 0:
                self.stdout.write(f"  {videos} videos read, {created} to queue ...")

        created_label = "Targets to create" if dry_run else "Targets created"
        requeued_label = "To requeue" if dry_run else "Requeued"
        self.stdout.write(
            f"Videos read: {videos}\n"
            f"Already queued: {already_queued}\n"
            f"Already scraped, without a target: {already_scraped}\n"
            f"{created_label}: {created}\n"
            f"  ranked from donation infos: {ranked}\n"
            f"  without rank (queued last): {created - ranked}\n"
            f"{requeued_label}, were covered_by_api: {requeued}"
        )
        if dry_run:
            self.stdout.write("Dry run: nothing written.")
            return
        self.stdout.write(self.style.SUCCESS("Done."))
