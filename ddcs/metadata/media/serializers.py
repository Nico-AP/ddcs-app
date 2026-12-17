from datetime import UTC
from typing import Any

from rest_framework import serializers

from ddcs.metadata.media.models import MediaFile, MediaTarget
from ddcs.metadata.media.service import (
    OUTCOME_CHOICES,
    MediaKind,
    media_paths,
    slideshow_file_index,
)
from ddcs.metadata.scraper.serializers import ScrapedCaptionSerializer
from ddcs.metadata.scraper.service import ExternalResultStatus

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


# A success carries a whole itemStruct (tens of KB, more for slideshows) and
# possibly a caption file. Django refuses request bodies over
# DATA_UPLOAD_MAX_MEMORY_SIZE (2.5 MB), which 50 results can exceed.
MAX_RESULTS_PER_REQUEST = 10


class MediaFileReportSerializer(serializers.Serializer):
    """One file a worker stored on ddcs-store."""

    path = serializers.CharField(
        max_length=255, help_text="Path relative to the media root."
    )
    role = serializers.ChoiceField(choices=MediaFile.Role.choices)
    size_bytes = serializers.IntegerField(min_value=1)
    sha256 = serializers.RegexField(
        r"^[0-9a-f]{64}$", help_text="SHA-256 of the stored file, lowercase hex."
    )
    width = serializers.IntegerField(min_value=1, required=False, allow_null=True)
    height = serializers.IntegerField(min_value=1, required=False, allow_null=True)
    fps = serializers.FloatField(min_value=0, required=False, allow_null=True)
    duration = serializers.FloatField(
        min_value=0, required=False, allow_null=True, help_text="In seconds."
    )
    audio_mode = serializers.ChoiceField(
        choices=MediaFile.AudioMode.choices,
        required=False,
        help_text="Videos: how the compression handled the audio track.",
    )
    audio_codec = serializers.CharField(max_length=32, required=False, allow_blank=True)


class MediaSourceSerializer(serializers.Serializer):
    """The file TikTok served a video as, before compression."""

    variant = serializers.CharField(
        max_length=64, help_text='The offer it came from, e.g. "play".'
    )
    codec = serializers.CharField(max_length=32, required=False, allow_blank=True)
    size_bytes = serializers.IntegerField(min_value=1, required=False, allow_null=True)


class MediaEncoderSerializer(serializers.Serializer):
    ffmpeg_version = serializers.CharField(max_length=255)
    settings_id = serializers.CharField(
        max_length=64, help_text='Compression settings, e.g. "360p-1fps-crf28-v1".'
    )


class MediaReportSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(choices=MediaKind.choices)
    files = MediaFileReportSerializer(many=True, min_length=1)
    source = MediaSourceSerializer(
        required=False, help_text="Videos: what was compressed."
    )
    encoder = MediaEncoderSerializer(
        required=False, help_text="Videos: how it was compressed."
    )


class MediaResultSerializer(serializers.Serializer):
    id_tiktok = serializers.IntegerField()
    outcome = serializers.ChoiceField(choices=OUTCOME_CHOICES)
    data = serializers.DictField(
        required=False,
        help_text=(
            "Outcome 'success', and optionally 'too_long': the video's raw "
            "itemStruct from the page's rehydration data. Stored as a new "
            "scrape (infos and statistics)."
        ),
    )
    caption = ScrapedCaptionSerializer(
        required=False,
        allow_null=True,
        help_text=(
            "Outcomes 'success' and 'too_long' with 'data': only if the claim "
            "asked for the caption."
        ),
    )
    media = MediaReportSerializer(
        required=False, help_text="Outcome 'success': the stored files."
    )
    tiktok_status_code = serializers.IntegerField(
        required=False,
        allow_null=True,
        help_text="Outcome 'unavailable': statusCode TikTok returned.",
    )
    error_stage = serializers.ChoiceField(
        choices=MediaTarget.Stage.choices,
        required=False,
        help_text="Outcome 'failed': where it failed; only that stage counts.",
    )
    error_type = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=255,
        help_text="Outcome 'failed': short name of the error.",
    )
    error_msg = serializers.CharField(required=False, allow_blank=True)

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        outcome = attrs["outcome"]
        if outcome == MediaTarget.Status.SUCCESS:
            for field in ("data", "media"):
                if not attrs.get(field):
                    raise serializers.ValidationError(
                        {field: "Required when outcome is 'success'."}
                    )
            _validate_media(attrs["id_tiktok"], attrs["media"])
        if outcome == MediaTarget.Status.FAILED and not attrs.get("error_stage"):
            raise serializers.ValidationError(
                {"error_stage": "Required when outcome is 'failed'."}
            )
        return attrs


def _validate_media(id_tiktok: int, media: dict[str, Any]) -> None:
    """Check that the files are the ones the app asked for, at its paths."""
    files = media["files"]
    if media["kind"] == MediaKind.VIDEO:
        if len(files) != 1 or files[0]["role"] != MediaFile.Role.VIDEO:
            raise serializers.ValidationError(
                {"media": "A video is one file with role 'video'."}
            )
        if files[0]["path"] != media_paths(id_tiktok)["video"]:
            raise serializers.ValidationError(
                {"media": "The video is not at the path the claim handed out."}
            )
        missing = [
            field
            for field, value in (
                ("source", media.get("source")),
                ("encoder", media.get("encoder")),
                ("files[0].audio_mode", files[0].get("audio_mode")),
            )
            if not value
        ]
        if missing:
            raise serializers.ValidationError(
                {"media": f"Required for a video: {', '.join(missing)}."}
            )
        return

    numbers = []
    for file in files:
        number = slideshow_file_index(id_tiktok, file["path"])
        expected_role = MediaFile.Role.AUDIO if number == 0 else MediaFile.Role.IMAGE
        if number is None or file["role"] != expected_role:
            raise serializers.ValidationError(
                {"media": f"Not a slideshow file the claim handed out: {file['path']}"}
            )
        numbers.append(number)
    images = sorted(number for number in numbers if number)
    if not images or images != list(range(1, len(images) + 1)) or numbers.count(0) > 1:
        raise serializers.ValidationError(
            {"media": "A slideshow is images numbered from 1, plus at most one audio."}
        )


class MediaResultsRequestSerializer(serializers.Serializer):
    """Documents the request; the view validates each result on its own."""

    scraper_id = serializers.CharField(
        max_length=100, help_text="The name the videos were claimed under."
    )
    results = MediaResultSerializer(
        many=True, min_length=1, max_length=MAX_RESULTS_PER_REQUEST
    )


class MediaResultsEnvelopeSerializer(serializers.Serializer):
    scraper_id = serializers.CharField(max_length=100)
    results = serializers.ListField(
        child=serializers.JSONField(),
        min_length=1,
        max_length=MAX_RESULTS_PER_REQUEST,
    )


class MediaResultStatusSerializer(serializers.Serializer):
    id_tiktok = serializers.IntegerField(allow_null=True)
    status = serializers.ChoiceField(choices=ExternalResultStatus.choices)
    detail = serializers.CharField(allow_blank=True)


class MediaResultsResponseSerializer(serializers.Serializer):
    results = MediaResultStatusSerializer(many=True)
