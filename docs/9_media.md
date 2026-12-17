# Media collection

The video files and slideshows of selected videos are collected to
ddcs-store. External workers (the `ddcs-scraper` project) download,
compress and upload them over SFTP to the store; this application keeps the queue, 
hands out work and records what was stored. The code lives in
[`ddcs/metadata/media`](../ddcs/metadata/media).


## Queue

A video is collected only if it has a `MediaTarget`. Targets are created
deliberately, by a command, for videos a donor interacted with during the
study period and videos in Datapods:

```
python manage.py record_donated_videos
python manage.py enqueue_media_targets [--dry-run] [--reset-too-long]
```

`record_donated_videos` first recounts the donations, which the ranking is
based on. The second command only adds videos that have no target yet;
`--reset-too-long` puts targets marked too long back in the queue, e.g.
after raising the length limit.

Targets are handed out by `priority` (the same for all when created), then
by number of donors, then by the last interaction in the study period.
Videos only in Datapods have neither and come last within their priority.

| Status        | Meaning                                                                                                 |
|---------------|---------------------------------------------------------------------------------------------------------|
| `pending`     | Not collected yet                                                                                       |
| `success`     | Stored. Final.                                                                                          |
| `failed`      | Failed while loading the page, downloading or compressing. Tried again after `MEDIA_RETRY_AFTER_HOURS`. |
| `gave_up`     | Failed as often as its stage's attempt limit allows. Not tried again.                                   |
| `unavailable` | TikTok reports the video as gone or private. Checked again a few times, since this can be temporary.    |
| `too_long`    | Longer than `MEDIA_MAX_DURATION_SECONDS`, if set                                                        |


## What is stored

The application decides the paths. Files are spread over 1000 folders by
the video ID modulo 1000 (`<shard>`, three digits):

- Video: `videos/<shard>/<id>_360p_1fps.mp4`
- Slideshow: `slideshows/<shard>/<id>/<id>_01.jpg`, … and `<id>_audio.mp3`

Each stored file gets a `MediaFile` record with its path, size, checksum
and how it was produced. The application trusts these reports and does not
look at ddcs-store itself.

The video page the worker loads also carries metadata, which is stored as
by the metadata scraper (see [8_scraper.md](8_scraper.md)): always a new
statistics row, but infos only if the video has none yet.


## Workers

A worker needs a token of a user with the permission **"Can claim media
targets and submit media results"**. It uses two endpoints, documented in
detail at `/api/docs/`:

- `POST /metadata/api/v1/tiktok/media-targets/claim/` leases videos for
  `MEDIA_LEASE_MINUTES` and returns where to upload each one.
- `POST /metadata/api/v1/tiktok/media-targets/results/` reports each video
  as `success` (with the stored files), `unavailable`, `failed`,
  `too_long`, or `released` (not worked on; back to the queue), at most 10
  videos per request.

Several workers may share an account, but each needs its own `scraper_id`:
results are accepted only from the account and `scraper_id` that claimed
the video.


## Settings

| Setting                        | Default | Meaning                                                                    |
|--------------------------------|---------|----------------------------------------------------------------------------|
| `MEDIA_LEASE_MINUTES`          | 60      | How long claimed videos stay reserved                                      |
| `MEDIA_MAX_DURATION_SECONDS`   | unset   | Longest video collected. Unset means no limit; don't set it empty.         |
| `MEDIA_MAX_PAGE_ATTEMPTS`      | 3       | Attempt limit for loading the page                                         |
| `MEDIA_MAX_DOWNLOAD_ATTEMPTS`  | 3       | Attempt limit for downloading                                              |
| `MEDIA_MAX_COMPRESS_ATTEMPTS`  | 2       | Attempt limit for compressing                                              |
| `MEDIA_RETRY_AFTER_HOURS`      | 6       | Wait before a failed video is tried again                                  |
| `MEDIA_UNAVAILABLE_MAX_CHECKS` | 3       | How often an unavailable video is checked                                  |

The queue is shown on the metadata dashboard ("Media queue") and in the
admin ("Media targets", "Media files").
