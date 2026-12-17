"""Filling and working off the media queue (``MediaTarget``)."""

from __future__ import annotations

from typing import TYPE_CHECKING, NamedTuple

from ddcs.metadata.donations.models import DonationVideoInfos
from ddcs.metadata.media.models import MediaTarget
from ddcs.metadata.models import TikTokVideo
from ddcs.metadata.scraper.models import ScrapeTarget

if TYPE_CHECKING:
    from collections.abc import Sequence
    from datetime import datetime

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
