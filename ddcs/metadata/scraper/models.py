from django.conf import settings
from django.db import models


class ScrapeTarget(models.Model):
    """Queue entry: one TikTok video that should be scraped.

    Picking the next batch only ever looks at this table, never at the
    (very large) ``TikTokVideo`` table. Rows are created through
    :func:`ddcs.metadata.scraper.service.enqueue_donated_videos` and worked
    off by :class:`ddcs.metadata.scraper.service.ScraperService`.
    """

    class Status(models.TextChoices):
        PENDING = "pending"
        SUCCESS = "success"
        # TikTok reports the video as gone/private. Checked again once the
        # rest of the queue is done, until
        # ``TIKTOK_SCRAPER_UNAVAILABLE_MAX_CHECKS`` is reached.
        UNAVAILABLE = "unavailable"
        # The Research API delivered the video before it was scraped. No
        # longer set: videos with Research API infos are scraped as well.
        # ``enqueue_all_videos`` puts targets with this status back in the
        # queue.
        COVERED_BY_API = "covered_by_api"
        # Retried until ``TIKTOK_SCRAPER_MAX_ATTEMPTS`` is reached.
        FAILED = "failed"

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    video = models.OneToOneField(
        "ddcs_metadata.TikTokVideo",
        on_delete=models.CASCADE,
        related_name="scrape_target",
    )

    # What the queue is ordered by; see ``ScraperService._select_targets``.
    occurrence_count = models.PositiveIntegerField(
        default=0,
        help_text=(
            "Number of donations that show the video as watched, liked or bookmarked."
        ),
    )
    last_watched_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=("Most recent view, like or bookmark of the video."),
    )
    status = models.CharField(
        max_length=16, choices=Status.choices, default=Status.PENDING
    )
    attempts = models.PositiveIntegerField(default=0)
    unavailable_checks = models.PositiveIntegerField(
        default=0,
        help_text="How often TikTok reported the video as unavailable.",
    )
    last_attempted_at = models.DateTimeField(null=True, blank=True)

    last_error_type = models.CharField(max_length=255, blank=True)
    last_error_msg = models.TextField(blank=True)
    tiktok_status_code = models.IntegerField(
        null=True,
        blank=True,
        help_text="statusCode TikTok returned in place of the video data.",
    )

    # Lease: who is working on the target, and until when nobody else should
    # pick it up. Taken by external scrapers through the API and by the
    # built-in scraper for its batch; see ``service.claim_targets``.
    # ``claimed_by`` and ``claimed_by_label`` stay set once the target is
    # done, as a record of who scraped it.
    claimed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        help_text="API account that claimed the target (empty: built-in scraper).",
    )
    claimed_by_label = models.CharField(
        max_length=100,
        blank=True,
        help_text=(
            "Name the scraper gave itself when claiming (e.g. its host). Not verified."
        ),
    )
    claimed_until = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(
                fields=["status", "-occurrence_count", "-last_watched_at"],
                name="scrapetarget_queue_idx",
            ),
            # The queue beyond the priority group, in the order it is
            # claimed in (see ``service._claim_due_targets``). One index per
            # status that can be due, so that finished targets drop out.
            models.Index(
                fields=["-last_watched_at", "id"],
                name="scrapetarget_pending_idx",
                condition=models.Q(status="pending", last_watched_at__isnull=False),
            ),
            models.Index(
                fields=["-last_watched_at", "id"],
                name="scrapetarget_failed_idx",
                condition=models.Q(status="failed", last_watched_at__isnull=False),
            ),
            # Re-checks of unavailable targets, in passes: fewest checks
            # first (see ``service._claim_due_targets``).
            models.Index(
                fields=["unavailable_checks", "last_attempted_at", "id"],
                name="scrapetarget_unavailable_idx",
                condition=models.Q(status="unavailable"),
            ),
        ]
        permissions = [
            (
                "sync_scrape_targets",
                "Can claim scrape targets and submit scraped results",
            ),
        ]

    def __str__(self) -> str:
        return f"Scrape target for video {self.video_id} [{self.status}]"


class ScrapedDataModel(models.Model):
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


class VideoInfosScraped(ScrapedDataModel):
    """Scraped counterpart of ``research_api.APIVideoInfos``.

    Fields both sources provide carry the same name, type and value format
    as on ``APIVideoInfos``; everything else is scraper-only.
    """

    class CaptionStatus(models.TextChoices):
        # Caption collection was switched off when the video was scraped.
        NOT_REQUESTED = "not_requested"
        # The video has no original-language caption.
        NONE_AVAILABLE = "none_available"
        FETCHED = "fetched"
        # The video has one, but downloading it failed. Not retried: the
        # link expires, so a retry would mean scraping the video again.
        FAILED = "failed"

    video = models.ForeignKey(
        "ddcs_metadata.TikTokVideo",
        on_delete=models.CASCADE,
        related_name="scraped_infos",
    )

    # Shared with APIVideoInfos
    description = models.TextField(blank=True)
    create_time = models.DateTimeField(null=True, blank=True)
    duration = models.IntegerField(null=True, blank=True)
    video_mention_list = models.JSONField(null=True, blank=True)
    effect_list = models.JSONField(null=True, blank=True)
    # Plain text of the original-language caption (see "Caption" below).
    voice_to_text = models.TextField(blank=True)

    # Caption: TikTok's transcript of the spoken audio, original language
    # only. See docs/8_scraper.md.
    caption_status = models.CharField(
        max_length=16,
        choices=CaptionStatus.choices,
        default=CaptionStatus.NOT_REQUESTED,
    )
    caption_vtt = models.TextField(
        blank=True, help_text="The WebVTT caption file as downloaded (with timestamps)."
    )
    caption_language = models.CharField(
        blank=True,
        max_length=32,
        help_text='TikTok\'s language tag of the caption, e.g. "deu-DE".',
    )
    caption_is_auto_generated = models.BooleanField(null=True, blank=True)
    caption_fetched_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "When TikTok was asked for the caption fields above (fetched or none "
            "available). Older than the row when they were copied from an "
            "earlier scrape."
        ),
    )

    # General information
    # Same information as APIVideoInfos.region_code, kept under the name the
    # page gives it; the prioritised video API serves it as "region_code".
    location_created = models.CharField(blank=True, max_length=255)
    text_language = models.CharField(blank=True, max_length=255)
    category_type = models.IntegerField(blank=True, null=True)

    original_item = models.BooleanField(blank=True, null=True)
    official_item = models.BooleanField(blank=True, null=True)
    private_item = models.BooleanField(blank=True, null=True)
    is_ad = models.BooleanField(blank=True, null=True)

    # Diversification information
    diversification_labels = models.JSONField(blank=True, null=True)
    diversification_id = models.BigIntegerField(blank=True, null=True)

    # Information on AI use
    is_aigc = models.BooleanField(blank=True, null=True)
    aigc_description = models.TextField(blank=True)

    # File metadata
    height = models.IntegerField(blank=True, null=True)
    width = models.IntegerField(blank=True, null=True)

    # The scraped structure minus URLs and encoding details. TikTok changes
    # its page data without notice; keeping it allows recovering fields we
    # don't map (yet) without scraping again.
    raw = models.JSONField(blank=True, null=True)

    class Meta:
        verbose_name = "Scraped Video Infos"
        verbose_name_plural = "Scraped Video Infos"

    def __str__(self) -> str:
        return f"Scraped metadata for video {self.video}"


class VideoStatisticsScraped(ScrapedDataModel):
    """Scraped counterpart of ``research_api.APIVideoStatistics``."""

    video = models.ForeignKey(
        "ddcs_metadata.TikTokVideo",
        on_delete=models.CASCADE,
        related_name="scraped_statistics",
    )

    # Shared with APIVideoStatistics
    view_count = models.PositiveIntegerField(null=True, blank=True)
    like_count = models.PositiveIntegerField(null=True, blank=True)
    comment_count = models.PositiveIntegerField(null=True, blank=True)
    share_count = models.PositiveIntegerField(null=True, blank=True)
    favorites_count = models.PositiveIntegerField(null=True, blank=True)

    # Scraper only
    repost_count = models.PositiveIntegerField(null=True, blank=True)

    class Meta:
        verbose_name = "Scraped Video Statistics"
        verbose_name_plural = "Scraped Video Statistics"

    def __str__(self) -> str:
        return f"Scraped statistics for video {self.video}"
