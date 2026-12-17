"""Filling and working off the media queue (``MediaTarget``)."""

from __future__ import annotations

from datetime import timedelta
from itertools import batched
from typing import TYPE_CHECKING, NamedTuple

from django.conf import settings
from django.db import transaction
from django.db.models import Max, Q
from django.utils import timezone

from ddcs.metadata.donations.models import DonationVideoInfos
from ddcs.metadata.media.models import MediaTarget
from ddcs.metadata.models import TikTokVideo
from ddcs.metadata.research_api.models import APIVideoInfos
from ddcs.metadata.scraper.models import ScrapeTarget, VideoInfosScraped

if TYPE_CHECKING:
    from collections.abc import Sequence
    from datetime import datetime

    from django.contrib.auth.models import AbstractBaseUser
    from django.db.models import QuerySet

BASELINE_PRIORITY = 5


class EnqueueMediaResult(NamedTuple):
    created: int
    already_queued: int
    out_of_scope: int


def enqueue_media_targets(
    video_pks: Sequence[int], *, dry_run: bool = False
) -> EnqueueMediaResult:
    """Give every in-scope video among ``video_pks`` a media target.

    In scope are videos watched, liked or bookmarked by a donor within the
    study window, and videos listed in Datapods.

    All targets get ``BASELINE_PRIORITY``. Within a priority the queue is ordered by
    ``donor_count``, then ``last_interaction_at``, both from the study
    window:

    * ``donor_count`` is the scrape target's ``occurrence_count``: the
      donations that show the video as watched, liked or bookmarked. It is
      at least 1 for every video from the window.
    * ``last_interaction_at`` is the last known interaction within the window.

    Videos only in Datapods get a count of 0 and no time. They come from at
    least one donor too, but how many is not known; 0 keeps them after the
    window's videos of the same priority. Because no window video has a
    count of 0, it doesn't matter whether a database sorts the missing time
    first or last.

    Both come from data that donations update one at a time, which can
    miss or double-count a donation. Run ``record_donated_videos`` first: it
    recounts all stored donations, on the donation infos and the scrape
    targets.

    Existing targets keep their status and ranking; only ``from_datapods``
    is set when a queued video turned out to be in Datapods. So this can be
    repeated without effect. With ``dry_run`` nothing is written.
    """
    datapods = set(
        TikTokVideo.objects.filter(pk__in=video_pks, in_datapods=True).values_list(
            "pk", flat=True
        )
    )
    window = _window_interactions(video_pks)
    in_scope = datapods | window.keys()
    existing = set(
        MediaTarget.objects.filter(video_id__in=in_scope).values_list(
            "video_id", flat=True
        )
    )
    missing = [pk for pk in in_scope if pk not in existing]

    if not dry_run:
        MediaTarget.objects.filter(
            video_id__in=existing & datapods, from_datapods=False
        ).update(from_datapods=True)
        if missing:
            MediaTarget.objects.bulk_create(
                _new_targets(missing, datapods, window), ignore_conflicts=True
            )

    return EnqueueMediaResult(
        created=len(missing),
        already_queued=len(existing),
        out_of_scope=len(set(video_pks)) - len(in_scope),
    )


def _window_interactions(video_pks: Sequence[int]) -> dict[int, datetime]:
    """Video -> last interaction within the study window, for those that have one."""
    return dict(
        DonationVideoInfos.objects.filter(
            video_id__in=video_pks, last_interaction_in_window_at__isnull=False
        ).values_list("video_id", "last_interaction_in_window_at")
    )


def _new_targets(
    pks: list[int], datapods: set[int], window: dict[int, datetime]
) -> list[MediaTarget]:
    occurrences = dict(
        ScrapeTarget.objects.filter(
            video_id__in=[pk for pk in pks if pk in window]
        ).values_list("video_id", "occurrence_count")
    )
    targets = []
    for pk in pks:
        target = MediaTarget(
            video_id=pk, priority=BASELINE_PRIORITY, from_datapods=pk in datapods
        )
        if pk in window:
            target.from_window = True
            target.last_interaction_at = window[pk]
            target.donor_count = max(occurrences.get(pk, 0), 1)
        targets.append(target)
    return targets


_UPDATE_CHUNK_SIZE = 500


def _queue_key(target: MediaTarget) -> tuple:
    """Sorts targets the way the queue indexes order them."""
    interaction = target.last_interaction_at
    return (
        -target.priority,
        -target.donor_count,
        -interaction.timestamp() if interaction else 0,
        target.pk,
    )


def _due_querysets(now: datetime) -> list[QuerySet[MediaTarget]]:
    """Pending targets, and failed ones due for another try, in queue order.

    Read separately so that each read follows one of the queue indexes
    (``MediaTarget.Meta.indexes``) and stops after the rows needed. A failed
    target is due once ``MEDIA_RETRY_AFTER_HOURS`` have passed, unless one
    of its stages reached its attempt limit.
    """
    lease_free = Q(claimed_until__isnull=True) | Q(claimed_until__lt=now)
    retry_after = timedelta(hours=settings.MEDIA_RETRY_AFTER_HOURS)
    failed_due = Q(
        status=MediaTarget.Status.FAILED,
        last_attempted_at__lt=now - retry_after,
        page_attempts__lt=settings.MEDIA_MAX_PAGE_ATTEMPTS,
        download_attempts__lt=settings.MEDIA_MAX_DOWNLOAD_ATTEMPTS,
        compress_attempts__lt=settings.MEDIA_MAX_COMPRESS_ATTEMPTS,
    )
    return [
        MediaTarget.objects.filter(status_filter)
        .filter(lease_free)
        .select_related("video")
        # Two workers asking at the same moment get different targets
        # instead of waiting for each other.
        .select_for_update(skip_locked=True, of=("self",))
        .order_by("-priority", "-donor_count", "-last_interaction_at", "id")
        for status_filter in (Q(status=MediaTarget.Status.PENDING), failed_due)
    ]


def _unavailable_due(now: datetime) -> QuerySet[MediaTarget]:
    """Unavailable targets to check again, fewest checks first."""
    lease_free = Q(claimed_until__isnull=True) | Q(claimed_until__lt=now)
    return (
        MediaTarget.objects.filter(
            status=MediaTarget.Status.UNAVAILABLE,
            unavailable_checks__lt=settings.MEDIA_UNAVAILABLE_MAX_CHECKS,
        )
        .filter(lease_free)
        .select_related("video")
        .select_for_update(skip_locked=True, of=("self",))
        .order_by("unavailable_checks", "last_attempted_at", "id")
    )


def known_durations(video_pks: Sequence[int]) -> dict[int, int]:
    """Video -> longest duration known from scraping or the Research API."""
    durations: dict[int, int] = {}
    for model in (VideoInfosScraped, APIVideoInfos):
        rows = (
            model.objects.filter(video_id__in=video_pks, duration__isnull=False)
            .values("video_id")
            .annotate(longest=Max("duration"))
            .values_list("video_id", "longest")
        )
        for video_id, duration in rows:
            durations[video_id] = max(duration, durations.get(video_id, 0))
    return durations


def _drop_too_long(targets: list[MediaTarget]) -> list[MediaTarget]:
    """Mark targets known to be longer than the cap as too long; return the rest."""
    cap = settings.MEDIA_MAX_DURATION_SECONDS
    if cap is None or not targets:
        return targets
    durations = known_durations([t.video_id for t in targets])
    too_long = [t.pk for t in targets if durations.get(t.video_id, 0) > cap]
    MediaTarget.objects.filter(pk__in=too_long).update(
        status=MediaTarget.Status.TOO_LONG, updated_at=timezone.now()
    )
    return [t for t in targets if t.pk not in too_long]


def _next_due(now: datetime, limit: int, skip: list[int]) -> list[MediaTarget]:
    candidates = [
        target
        for queryset in _due_querysets(now)
        for target in queryset.exclude(pk__in=skip)[:limit]
    ]
    targets = sorted(candidates, key=_queue_key)[:limit]
    if len(targets) < limit:
        targets += list(
            _unavailable_due(now).exclude(pk__in=skip)[: limit - len(targets)]
        )
    return targets


@transaction.atomic
def claim_media_targets(
    user: AbstractBaseUser, limit: int, label: str = ""
) -> tuple[list[MediaTarget], datetime]:
    """Lease the next ``limit`` due targets to a media worker.

    Queue order: pending targets and failed ones due for another try, by
    ``priority``, then ``donor_count``, then ``last_interaction_at``. Only
    once none of those is due, targets TikTok reported as unavailable are
    checked again, fewest checks first. Targets somebody else holds a
    running lease on are passed over.

    With ``MEDIA_MAX_DURATION_SECONDS`` set, targets whose duration is
    already known (from scraping or the Research API) and longer are not
    handed out but set to ``too_long``. The worker checks the others after
    loading the page.

    ``label`` is the name the worker gave itself; it is stored for
    information only. Returns the targets in queue order and the time the
    lease runs out.
    """
    now = timezone.now()
    targets: list[MediaTarget] = []
    seen: list[int] = []
    while len(targets) < limit:
        candidates = _next_due(now, limit - len(targets), seen)
        if not candidates:
            break
        seen += [t.pk for t in candidates]
        targets += _drop_too_long(candidates)

    claimed_until = now + timedelta(minutes=settings.MEDIA_LEASE_MINUTES)
    for chunk in batched(targets, _UPDATE_CHUNK_SIZE):
        MediaTarget.objects.filter(pk__in=[t.pk for t in chunk]).update(
            claimed_by=user,
            claimed_by_label=label,
            claimed_until=claimed_until,
            updated_at=now,
        )
    for target in targets:
        target.claimed_by = user
        target.claimed_by_label = label
        target.claimed_until = claimed_until
    return targets, claimed_until


def requeue_too_long_targets() -> int:
    """Put every ``too_long`` target back to ``pending``.

    For when the length cap was raised or removed. Targets still above the
    cap are set to ``too_long`` again when they come up in the queue.
    Returns the number of targets reset.
    """
    return MediaTarget.objects.filter(status=MediaTarget.Status.TOO_LONG).update(
        status=MediaTarget.Status.PENDING, updated_at=timezone.now()
    )


# Files are spread over this many subfolders per kind, by video ID.
_SHARDS = 1000


def media_paths(id_tiktok: int) -> dict[str, str]:
    """Where a worker stores a video's files, relative to the media root.

    ``video`` is the compressed video's file. A slideshow's files go into
    ``slideshow_dir``: its images as ``<id>_01.<ext>``, ``<id>_02.<ext>``,
    ... and its music as ``<id>_audio.<ext>``, each in the format TikTok
    served it in.
    """
    shard = f"{id_tiktok % _SHARDS:03d}"
    return {
        "video": f"videos/{shard}/{id_tiktok}_360p_1fps.mp4",
        "slideshow_dir": f"slideshows/{shard}/{id_tiktok}/",
    }


def videos_needing_caption(video_pks: Sequence[int]) -> set[int]:
    """The videos whose caption is still to be fetched.

    That is the case when the video's newest scrape didn't ask TikTok for a
    caption or failed to download it, or when it has no scrape yet. A
    scrape that found none, or fetched one, settles it.
    """
    settled = (
        VideoInfosScraped.CaptionStatus.FETCHED,
        VideoInfosScraped.CaptionStatus.NONE_AVAILABLE,
    )
    newest_status: dict[int, str] = {}
    rows = (
        VideoInfosScraped.objects.filter(video_id__in=video_pks)
        .order_by("video_id", "-created_at", "-id")
        .values_list("video_id", "caption_status")
    )
    for video_id, caption_status in rows:
        newest_status.setdefault(video_id, caption_status)
    return {pk for pk in video_pks if newest_status.get(pk) not in settled}
