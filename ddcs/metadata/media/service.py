"""Filling and working off the media queue (``MediaTarget``)."""

from __future__ import annotations

import logging
import re
from datetime import timedelta
from itertools import batched
from typing import TYPE_CHECKING, Any, NamedTuple

from django.conf import settings
from django.db import transaction
from django.db.models import Max, Q, TextChoices
from django.utils import timezone

from ddcs.metadata.donations.models import DonationVideoInfos
from ddcs.metadata.media.models import MediaFile, MediaTarget
from ddcs.metadata.models import TikTokVideo
from ddcs.metadata.research_api.models import APIVideoInfos
from ddcs.metadata.scraper.models import ScrapeTarget, VideoInfosScraped
from ddcs.metadata.scraper.service import (
    ExternalResultStatus,
    ScraperService,
    external_caption,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from datetime import datetime

    from django.contrib.auth.models import AbstractBaseUser
    from django.db.models import QuerySet

logger = logging.getLogger(__name__)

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
    target is due once ``MEDIA_RETRY_AFTER_HOURS`` have passed. One whose
    stage reached its attempt limit is ``gave_up`` instead; the limits are
    checked here too, for targets that failed before a limit was lowered.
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


def slideshow_file_index(id_tiktok: int, path: str) -> int | None:
    """Which slideshow file ``path`` is, if it is one the app handed out.

    Returns the image number (from 1) for ``<slideshow_dir><id>_<nn>.<ext>``,
    0 for the music (``<slideshow_dir><id>_audio.<ext>``), and ``None`` for
    any other path.
    """
    folder = re.escape(media_paths(id_tiktok)["slideshow_dir"])
    match = re.fullmatch(
        rf"{folder}{id_tiktok}_(?:(?P<number>\d{{2,}})|audio)\.[a-z0-9]{{1,5}}", path
    )
    if match is None:
        return None
    if match["number"] is None:
        return 0
    return int(match["number"]) or None


# A caption is settled once it was fetched, or TikTok was found to have none.
_SETTLED_CAPTION = (
    VideoInfosScraped.CaptionStatus.FETCHED,
    VideoInfosScraped.CaptionStatus.NONE_AVAILABLE,
)


def videos_needing_caption(video_pks: Sequence[int]) -> set[int]:
    """The videos whose caption is still to be fetched.

    That is the case when the video's newest scrape didn't ask TikTok for a
    caption or failed to download it, or when it has no scrape yet. A
    scrape that found none, or fetched one, settles it.
    """
    newest_status: dict[int, str] = {}
    rows = (
        VideoInfosScraped.objects.filter(video_id__in=video_pks)
        .order_by("video_id", "-created_at", "-id")
        .values_list("video_id", "caption_status")
    )
    for video_id, caption_status in rows:
        newest_status.setdefault(video_id, caption_status)
    return {pk for pk in video_pks if newest_status.get(pk) not in _SETTLED_CAPTION}


# A worker reports the status the target ends its attempt in, or that it
# released the target: not worked on, e.g. because TikTok blocked the worker
# or the upload failed, so back to the queue without counting an attempt.
RELEASED = "released"
# ``gave_up`` is the app's decision after a ``failed``, not a report.
OUTCOME_CHOICES = [
    *(
        choice
        for choice in MediaTarget.Status.choices
        if choice[0] not in (MediaTarget.Status.PENDING, MediaTarget.Status.GAVE_UP)
    ),
    (RELEASED, "Released"),
]


class MediaKind(TextChoices):
    VIDEO = "video"
    SLIDESHOW = "slideshow"


def _is_done(target: MediaTarget) -> bool:
    """Whether a target takes no further results."""
    if target.status in (MediaTarget.Status.SUCCESS, MediaTarget.Status.TOO_LONG):
        return True
    if target.status == MediaTarget.Status.UNAVAILABLE:
        # Takes a result only for a re-check: claimed again since the last
        # check (which ended the lease), with checks left.
        return (
            target.claimed_until is None
            or target.unavailable_checks >= settings.MEDIA_UNAVAILABLE_MAX_CHECKS
        )
    return False


_STAGE_ATTEMPTS = {
    MediaTarget.Stage.PAGE: "page_attempts",
    MediaTarget.Stage.DOWNLOAD: "download_attempts",
    MediaTarget.Stage.COMPRESS: "compress_attempts",
}


def _max_attempts(stage: MediaTarget.Stage) -> int:
    return {
        MediaTarget.Stage.PAGE: settings.MEDIA_MAX_PAGE_ATTEMPTS,
        MediaTarget.Stage.DOWNLOAD: settings.MEDIA_MAX_DOWNLOAD_ATTEMPTS,
        MediaTarget.Stage.COMPRESS: settings.MEDIA_MAX_COMPRESS_ATTEMPTS,
    }[stage]


def _finish(  # noqa: PLR0913
    target: MediaTarget,
    status: MediaTarget.Status,
    *,
    stage: str = "",
    error_type: str = "",
    error_msg: str = "",
    tiktok_status_code: int | None = None,
) -> None:
    """Record the end of an attempt; the lease ends, who held it stays on record.

    A failure that brings its stage to the attempt limit gives the target up.
    """
    target.status = status
    if stage:
        attempts = _STAGE_ATTEMPTS[MediaTarget.Stage(stage)]
        count = getattr(target, attempts) + 1
        setattr(target, attempts, count)
        if count >= _max_attempts(MediaTarget.Stage(stage)):
            target.status = MediaTarget.Status.GAVE_UP
    if status == MediaTarget.Status.UNAVAILABLE:
        target.unavailable_checks += 1
    target.last_attempted_at = timezone.now()
    target.last_error_stage = stage
    target.last_error_type = error_type
    target.last_error_msg = error_msg
    target.tiktok_status_code = tiktok_status_code
    target.claimed_until = None
    target.save()


@transaction.atomic
def record_media_result(
    user: AbstractBaseUser, label: str, result: Mapping[str, Any]
) -> tuple[ExternalResultStatus, str]:
    """Store what a worker reports for one target it claimed.

    ``result`` has the shape validated by
    ``ddcs.metadata.media.serializers.MediaResultSerializer``. Only the
    account and worker name (``label``) that hold the claim may report on a
    target: a worker whose lease ran out can't report on a target another
    worker of the same account has claimed since. A lease that ran out does
    not matter as long as nobody has taken or finished the target since.

    Returns what was done and a detail message (empty unless there is
    something to explain).
    """
    status = ExternalResultStatus
    target = (
        MediaTarget.objects.select_for_update(of=("self",))
        .select_related("video")
        .filter(
            video__id_tiktok=result["id_tiktok"],
            claimed_by=user,
            claimed_by_label=label,
        )
        .first()
    )
    if target is None:
        return status.NOT_CLAIMED, "No target for this video is claimed by you."
    if _is_done(target):
        return status.ALREADY_DONE, f"Target is already '{target.status}'."

    outcome = result["outcome"]
    if outcome == MediaTarget.Status.SUCCESS:
        return _store_success(target, label, result)
    if outcome == MediaTarget.Status.TOO_LONG and result.get("data"):
        return _store_too_long(target, result)
    if outcome == RELEASED:
        target.claimed_until = None
        target.save(update_fields=["claimed_until", "updated_at"])
        return status.RELEASED, ""

    failed = outcome == MediaTarget.Status.FAILED
    _finish(
        target,
        MediaTarget.Status(outcome),
        stage=result["error_stage"] if failed else "",
        error_type=(result.get("error_type") or "") if failed else "",
        error_msg=(result.get("error_msg") or "") if failed else "",
        tiktok_status_code=result.get("tiktok_status_code"),
    )
    return status.RECORDED, ""


def _store_success(
    target: MediaTarget, label: str, result: Mapping[str, Any]
) -> tuple[ExternalResultStatus, str]:
    status = ExternalResultStatus
    video = target.video
    if not _is_data_of(video, result["data"]):
        return status.INVALID, _OTHER_DATA
    try:
        with transaction.atomic():
            _store_scraped_metadata(video, result)
            _create_media_files(video, result["media"], label)
    except Exception as e:
        logger.exception("Could not store media result for video %s.", video.id_tiktok)
        _finish(
            target,
            MediaTarget.Status.FAILED,
            stage=MediaTarget.Stage.PAGE,
            error_type=type(e).__name__,
            error_msg=str(e),
        )
        return status.INVALID, f"Data could not be stored ({type(e).__name__})."

    _finish(target, MediaTarget.Status.SUCCESS)
    return status.STORED, ""


def _store_too_long(
    target: MediaTarget, result: Mapping[str, Any]
) -> tuple[ExternalResultStatus, str]:
    """Record a video as too long, and store the page the worker loaded.

    The page gives a new data point for the video's statistics, as on a
    success. If it can't be stored, the video is still recorded as too long.
    """
    status = ExternalResultStatus
    video = target.video
    if not _is_data_of(video, result["data"]):
        return status.INVALID, _OTHER_DATA
    try:
        with transaction.atomic():
            _store_scraped_metadata(video, result)
    except Exception as e:
        logger.exception("Could not store the page of video %s.", video.id_tiktok)
        _finish(target, MediaTarget.Status.TOO_LONG)
        return status.RECORDED, f"Data could not be stored ({type(e).__name__})."
    _finish(target, MediaTarget.Status.TOO_LONG)
    return status.STORED, ""


_OTHER_DATA = "'data' must be the video's itemStruct ('id' differs)."


def _is_data_of(video: TikTokVideo, data: Mapping[str, Any]) -> bool:
    """Whether ``data`` is the video's page data, not another video's."""
    return str(data.get("id")) == str(video.id_tiktok)


def _store_scraped_metadata(video: TikTokVideo, result: Mapping[str, Any]) -> None:
    """Store the metadata from the page the worker loaded as a scrape of the video.

    The statistics always get a new row: they are what changes between
    scrapes. The infos (with the trimmed page data) only get one if the
    video has none yet; for millions of videos, repeating them would cost
    gigabytes for little that changes. A caption the worker fetched for a
    video with infos goes into its newest infos instead.
    """
    data = result["data"]
    caption = external_caption(result.get("caption"))
    newest = (
        VideoInfosScraped.objects.filter(video=video)
        .order_by("-created_at", "-id")
        .first()
    )
    if newest is None:
        ScraperService.store_video(video, data, caption)
    else:
        ScraperService.store_statistics(video, data)
        if (
            caption["caption_status"] in _SETTLED_CAPTION
            and newest.caption_status not in _SETTLED_CAPTION
        ):
            _set_caption(newest, caption)
    _finish_scrape_target(video)


def _set_caption(infos: VideoInfosScraped, caption: Mapping[str, Any]) -> None:
    """Put a newly fetched caption (or the finding that there is none) on ``infos``."""
    for field, value in caption.items():
        setattr(infos, field, value)
    infos.caption_fetched_at = timezone.now()
    infos.save()


def _finish_scrape_target(video: TikTokVideo) -> None:
    """Count the page as the video's metadata scrape, if one is still due.

    A metadata target another scraper holds a running lease on is left
    alone; that scraper's result is then stored as well.
    """
    now = timezone.now()
    target = (
        ScrapeTarget.objects.select_for_update(of=("self",))
        .filter(video=video)
        .exclude(status__in=[ScrapeTarget.Status.SUCCESS])
        .filter(Q(claimed_until__isnull=True) | Q(claimed_until__lt=now))
        .first()
    )
    if target is not None:
        ScraperService._mark(target, ScrapeTarget.Status.SUCCESS)  # noqa: SLF001


def _create_media_files(
    video: TikTokVideo, media: Mapping[str, Any], label: str
) -> None:
    """Record the files the worker stored."""
    now = timezone.now()
    source = media.get("source") or {}
    encoder = media.get("encoder") or {}
    files = []
    for report in media["files"]:
        if media["kind"] == MediaKind.VIDEO:
            index = 0
        else:
            index = slideshow_file_index(video.id_tiktok, report["path"])
        files.append(
            MediaFile(
                video=video,
                role=report["role"],
                index=index,
                path=report["path"],
                size_bytes=report["size_bytes"],
                sha256=report["sha256"],
                width=report.get("width"),
                height=report.get("height"),
                fps=report.get("fps"),
                duration=report.get("duration"),
                audio_mode=report.get("audio_mode") or "",
                audio_codec=report.get("audio_codec") or "",
                source_variant=source.get("variant", ""),
                source_codec=source.get("codec") or "",
                source_size_bytes=source.get("size_bytes"),
                ffmpeg_version=encoder.get("ffmpeg_version", ""),
                settings_id=encoder.get("settings_id", ""),
                stored_by_label=label,
                stored_at=now,
            )
        )
    MediaFile.objects.bulk_create(files)
