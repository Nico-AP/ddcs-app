from datetime import UTC

from rest_framework import serializers

MAX_CLAIM_LIMIT = 100


class MediaTargetClaimRequestSerializer(serializers.Serializer):
    limit = serializers.IntegerField(
        min_value=1,
        max_value=MAX_CLAIM_LIMIT,
        default=20,
        help_text="Maximum number of videos to claim.",
    )
    scraper_id = serializers.CharField(
        max_length=100,
        help_text=(
            "Name of the worker (e.g. its host), unique among the workers of "
            "one account: results are only accepted from the account and "
            "name that claimed the videos."
        ),
    )


class MediaPathsSerializer(serializers.Serializer):
    video = serializers.CharField(
        help_text="Path of the compressed video, relative to the media root."
    )
    slideshow_dir = serializers.CharField(
        help_text=(
            "Folder for a slideshow's files, relative to the media root: the "
            'images as "<id>_01.<ext>", "<id>_02.<ext>", ... and the music as '
            '"<id>_audio.<ext>".'
        )
    )


class ClaimedMediaTargetSerializer(serializers.Serializer):
    id_tiktok = serializers.IntegerField()
    need_caption = serializers.BooleanField(
        help_text="Fetch the caption too: the app has none for this video yet."
    )
    max_duration = serializers.IntegerField(
        allow_null=True,
        help_text=(
            "Longest duration in seconds to collect; report longer videos as "
            "too_long. Null: no limit."
        ),
    )
    paths = MediaPathsSerializer(help_text="Where to store the files.")


class MediaTargetClaimResponseSerializer(serializers.Serializer):
    lease_expires_at = serializers.DateTimeField(
        default_timezone=UTC,
        help_text="Videos no result was submitted for by then return to the queue.",
    )
    results = ClaimedMediaTargetSerializer(many=True)
