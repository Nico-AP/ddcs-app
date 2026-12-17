from django.conf import settings
from drf_spectacular.utils import extend_schema
from rest_framework import authentication, permissions
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from ddcs.metadata.media.serializers import (
    MediaTargetClaimRequestSerializer,
    MediaTargetClaimResponseSerializer,
)
from ddcs.metadata.media.service import (
    claim_media_targets,
    media_paths,
    videos_needing_caption,
)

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
