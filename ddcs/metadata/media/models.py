from django.conf import settings
from django.db import models
from django.db.models import Q


class MediaTarget(models.Model):
    """Queue entry: one TikTok video whose media files should be stored.

    Worked off by external media workers (ddcs-scraper), which claim targets
    through the API, download and compress the media, upload it to
    ddcs-store and report back. Separate from the metadata queue
    (``ScrapeTarget``): the two have different scopes, limits and workers.
    """

    class Status(models.TextChoices):
        PENDING = "pending"
        SUCCESS = "success"
        # TikTok reports the video as gone or private. Not final: TikTok
        # uses the same codes for videos that are only hidden for a while.
        UNAVAILABLE = "unavailable"
        # Retried until the attempt limit of the failing stage is reached.
        FAILED = "failed"
        # Failed again once the failing stage reached its attempt limit: no
        # longer retried, and out of the queue's indexes.
        GAVE_UP = "gave_up"
        # Longer than ``MEDIA_MAX_DURATION_SECONDS``.
        TOO_LONG = "too_long"

    class Stage(models.TextChoices):
        """Where a worker's attempt failed; each stage has its own limit."""

        PAGE = "page"
        DOWNLOAD = "download"
        COMPRESS = "compress"

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    video = models.OneToOneField(
        "ddcs_metadata.TikTokVideo",
        on_delete=models.CASCADE,
        related_name="media_target",
    )

    # Metrics to derive queue order
    priority = models.PositiveSmallIntegerField(
        help_text="Higher is claimed first.",
    )
    donor_count = models.PositiveIntegerField(
        default=0,
        help_text=(
            "Number of donations that show the video as watched, liked or bookmarked."
        ),
    )
    last_interaction_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Most recent view, like or bookmark within the study window.",
    )

    # Why the video is in the queue; both can be true.
    from_window = models.BooleanField(
        default=False,
        help_text="Watched, liked or bookmarked within the study window.",
    )
    from_datapods = models.BooleanField(default=False, help_text="Part of Datapods.")

    status = models.CharField(
        max_length=16, choices=Status.choices, default=Status.PENDING
    )
    page_attempts = models.PositiveSmallIntegerField(default=0)
    download_attempts = models.PositiveSmallIntegerField(default=0)
    compress_attempts = models.PositiveSmallIntegerField(default=0)
    unavailable_checks = models.PositiveSmallIntegerField(
        default=0,
        help_text="How often TikTok reported the video as unavailable.",
    )
    last_attempted_at = models.DateTimeField(null=True, blank=True)

    last_error_stage = models.CharField(
        max_length=16, choices=Stage.choices, blank=True
    )
    last_error_type = models.CharField(max_length=255, blank=True)
    last_error_msg = models.TextField(blank=True)
    tiktok_status_code = models.IntegerField(
        null=True,
        blank=True,
        help_text="statusCode TikTok returned in place of the video data.",
    )

    # Lease information. ``claimed_by`` and ``claimed_by_label`` stay set once
    # the target is done, as a record of who stored the media.
    claimed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        help_text="API account that claimed the target.",
    )
    claimed_by_label = models.CharField(
        max_length=100,
        blank=True,
        help_text=(
            "Name the worker gave itself when claiming (e.g. its host). Not verified."
        ),
    )
    claimed_until = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [
            # The queue, in the order it is claimed in. One index per status
            # that can be due, so that finished targets drop out.
            models.Index(
                fields=["-priority", "-donor_count", "-last_interaction_at", "id"],
                name="mediatarget_pending_idx",
                condition=Q(status="pending"),
            ),
            models.Index(
                fields=["-priority", "-donor_count", "-last_interaction_at", "id"],
                name="mediatarget_failed_idx",
                condition=Q(status="failed"),
            ),
            # Re-checks of unavailable targets, in passes: fewest checks
            # first.
            models.Index(
                fields=["unavailable_checks", "last_attempted_at", "id"],
                name="mediatarget_unavailable_idx",
                condition=Q(status="unavailable"),
            ),
        ]
        permissions = [
            (
                "sync_media_targets",
                "Can claim media targets and submit media results",
            ),
        ]

    def __str__(self) -> str:
        return f"Media target for video {self.video_id} [{self.status}]"


class MediaFile(models.Model):
    """One file stored on ddcs-store for a video.

    A video has one file (the compressed video); a slideshow has one per
    image plus one for its music. One row per file keeps slideshows
    queryable.
    """

    class Role(models.TextChoices):
        VIDEO = "video"
        IMAGE = "image"
        AUDIO = "audio"

    class AudioMode(models.TextChoices):
        """How the compression handled the video's audio track."""

        COPIED = "copied"
        REENCODED = "reencoded"
        # The source has no audio track.
        NONE = "none"

    video = models.ForeignKey(
        "ddcs_metadata.TikTokVideo",
        on_delete=models.CASCADE,
        related_name="media_files",
    )
    role = models.CharField(max_length=8, choices=Role.choices)
    index = models.PositiveSmallIntegerField(
        default=0,
        help_text="Position of a slideshow image, from 1; 0 for videos and audio.",
    )
    path = models.CharField(
        max_length=255,
        unique=True,
        help_text="Path relative to the media root on ddcs-store.",
    )
    size_bytes = models.BigIntegerField()
    sha256 = models.CharField(max_length=64)

    # Probed from the stored file; empty where they don't apply.
    width = models.PositiveIntegerField(null=True, blank=True)
    height = models.PositiveIntegerField(null=True, blank=True)
    fps = models.FloatField(null=True, blank=True)
    duration = models.FloatField(null=True, blank=True, help_text="In seconds.")
    audio_mode = models.CharField(max_length=16, choices=AudioMode.choices, blank=True)
    audio_codec = models.CharField(max_length=32, blank=True)

    # What the file was made from: the offer TikTok served it as, e.g.
    # "play" or "bitrate:<name>" (see tiktok-metadata-kit's ``MediaSource``).
    source_variant = models.CharField(max_length=64, blank=True)
    source_codec = models.CharField(max_length=32, blank=True)
    source_size_bytes = models.BigIntegerField(null=True, blank=True)

    # How it was compressed, so that a later change of settings stays
    # traceable. Empty for files stored as served (slideshows).
    ffmpeg_version = models.CharField(max_length=255, blank=True)
    settings_id = models.CharField(
        max_length=64,
        blank=True,
        help_text='Compression settings, e.g. "360p-1fps-crf28-v1".',
    )

    stored_by_label = models.CharField(
        max_length=100,
        blank=True,
        help_text="Name of the worker that uploaded the file. Not verified.",
    )
    stored_at = models.DateTimeField()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["video", "role", "index"], name="mediafile_unique_role_index"
            ),
            models.CheckConstraint(
                condition=(
                    Q(role="image", index__gte=1) | (~Q(role="image") & Q(index=0))
                ),
                name="mediafile_index_matches_role",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.get_role_display()} file of video {self.video_id}: {self.path}"
