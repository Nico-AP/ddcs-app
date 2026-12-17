from django.urls import path

from ddcs.metadata.api import PrioritisedTikTokVideoList, TikTokVideoList
from ddcs.metadata.dashboard.views import MetadataDashboardView
from ddcs.metadata.media.api import MediaResultsView, MediaTargetClaimView
from ddcs.metadata.scraper.api import ScrapeResultsView, ScrapeTargetClaimView

app_name = "metadata"
urlpatterns = [
    path("api/v1/tiktok/videos/", TikTokVideoList.as_view(), name="tiktokvideo-list"),
    path(
        "api/v1/tiktok/videos/prioritised/",
        PrioritisedTikTokVideoList.as_view(),
        name="tiktokvideo-prioritised-list",
    ),
    path(
        "api/v1/tiktok/scrape-targets/claim/",
        ScrapeTargetClaimView.as_view(),
        name="scrapetarget-claim",
    ),
    path(
        "api/v1/tiktok/scrape-targets/results/",
        ScrapeResultsView.as_view(),
        name="scrapetarget-results",
    ),
    path(
        "api/v1/tiktok/media-targets/claim/",
        MediaTargetClaimView.as_view(),
        name="mediatarget-claim",
    ),
    path(
        "api/v1/tiktok/media-targets/results/",
        MediaResultsView.as_view(),
        name="mediatarget-results",
    ),
    path("dashboard/", MetadataDashboardView.as_view(), name="dashboard"),
]
