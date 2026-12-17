import json
from typing import Any

from django.conf import settings
from drf_spectacular.utils import extend_schema
from rest_framework import authentication, permissions
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from ddcs.metadata.media.serializers import (
    MediaResultsEnvelopeSerializer,
    MediaResultSerializer,
    MediaResultsRequestSerializer,
    MediaResultsResponseSerializer,
    MediaTargetClaimRequestSerializer,
    MediaTargetClaimResponseSerializer,
)
from ddcs.metadata.media.service import (
    claim_media_targets,
    media_paths,
    record_media_result,
    videos_needing_caption,
)
from ddcs.metadata.scraper.service import ExternalResultStatus

SYNC_PERMISSION = "ddcs_metadata_media.sync_media_targets"


class CanSyncMediaTargets(permissions.BasePermission):
    """Only accounts set up as media workers may work on the media queue."""

    def has_permission(self, request: Request, view: APIView) -> bool:
        return request.user.has_perm(SYNC_PERMISSION)


class MediaWorkerAPIView(APIView):
    authentication_classes = [authentication.TokenAuthentication]
    permission_classes = [permissions.IsAuthenticated, CanSyncMediaTargets]


class MediaTargetClaimView(MediaWorkerAPIView):
    """
    Claim the next videos whose media files should be stored.

    * Requires token authentication and the permission
      "Can claim media targets and submit media results".
    * Returns the videos in queue order (most relevant first) and reserves
      them for the caller until `lease_expires_at`. Submit a result for each
      of them to the results endpoint; videos without one return to the
      queue when the lease runs out.
    * Each video comes with the paths its files must be stored under,
      whether its caption is still needed, and the longest duration to
      collect.
    * An empty `results` list means there is nothing to collect right now.
    """

    @extend_schema(
        request=MediaTargetClaimRequestSerializer,
        responses=MediaTargetClaimResponseSerializer,
    )
    def post(self, request: Request) -> Response:
        serializer = MediaTargetClaimRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        targets, lease_expires_at = claim_media_targets(
            request.user,
            serializer.validated_data["limit"],
            serializer.validated_data["scraper_id"],
        )
        need_caption = videos_needing_caption([t.video_id for t in targets])
        results = [
            {
                "id_tiktok": target.video.id_tiktok,
                "need_caption": target.video_id in need_caption,
                "max_duration": settings.MEDIA_MAX_DURATION_SECONDS,
                "paths": media_paths(target.video.id_tiktok),
            }
            for target in targets
        ]
        return Response(
            MediaTargetClaimResponseSerializer(
                {"lease_expires_at": lease_expires_at, "results": results}
            ).data
        )


class MediaResultsView(MediaWorkerAPIView):
    """
    Submit what was collected for previously claimed videos.

    * Requires token authentication and the permission
      "Can claim media targets and submit media results".
    * `scraper_id` must be the name the videos were claimed under; results
      for videos claimed by another account or name are not accepted.
    * One entry per video, with an `outcome`:
      `success` (with the raw `data`, the stored files in `media`, and the
      `caption` if the claim asked for it),
      `unavailable` (TikTok reports the video as gone or private; checked
      again once the rest of the queue is done, a limited number of times),
      `failed` (with the `error_stage` it failed in; only that stage's
      attempts count),
      `too_long` (longer than the claim's `max_duration`; send the `data`
      too, to store the page as a new scrape) or
      `released` (not worked on, e.g. because TikTok blocked the worker or
      the upload failed: the video returns to the queue without counting as
      an attempt).
    * A success's files must be at the paths the claim handed out: a video
      at `paths.video`, a slideshow's files in `paths.slideshow_dir`.
    * Entries are handled independently. The response lists, in the same
      order, what became of each: `stored`, `recorded`, `released`,
      `already_done`, `not_claimed` or `invalid` (see `detail`).
    """

    @extend_schema(
        request=MediaResultsRequestSerializer,
        responses=MediaResultsResponseSerializer,
    )
    def post(self, request: Request) -> Response:
        envelope = MediaResultsEnvelopeSerializer(data=request.data)
        envelope.is_valid(raise_exception=True)
        label = envelope.validated_data["scraper_id"]
        return Response(
            {
                "results": [
                    self._record(request, label, item)
                    for item in envelope.validated_data["results"]
                ]
            }
        )

    @staticmethod
    def _record(request: Request, label: str, item: Any) -> dict[str, Any]:  # noqa: ANN401
        serializer = MediaResultSerializer(data=item)
        if not serializer.is_valid():
            id_tiktok = item.get("id_tiktok") if isinstance(item, dict) else None
            return {
                "id_tiktok": id_tiktok if isinstance(id_tiktok, int) else None,
                "status": ExternalResultStatus.INVALID,
                "detail": json.dumps(serializer.errors),
            }
        status, detail = record_media_result(
            request.user, label, serializer.validated_data
        )
        return {
            "id_tiktok": serializer.validated_data["id_tiktok"],
            "status": status,
            "detail": detail,
        }
