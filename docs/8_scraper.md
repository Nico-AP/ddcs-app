# TikTok scraper

This section describes how video metadata is scraped from the public TikTok
website, what is stored, how captions (transcripts) are collected, and how to
run and diagnose the scraper.

The code lives in [`ddcs/metadata/scraper`](../ddcs/metadata/scraper). For how
the scraped models relate to the rest of the metadata registry, see
[4_metadata.md](4_metadata.md).


## Purpose and scope

The Research API only returns videos of monitored users and keywords. Videos
that enter the database another way, mainly through data donations, have no
Research API details. The scraper fills that gap by loading the public video
page on tiktok.com and reading the data embedded in it.

It scrapes every video a donor **watched, liked or bookmarked**, at any time,
starting with the videos most donors interacted with recently. Videos the
Research API delivered are scraped too: the page carries fields and a caption
the API does not, and statistics of a later date. Every other video in the
database can be queued in one go with `enqueue_all_videos` (see
[Queueing](#1-queueing)).

Until 2026-12, only videos with an interaction within the study period
(2026-07-01 to 2026-09-20) and without Research API infos were queued; the
targets of that time keep their status.

| Scraped                                                                                   | Not scraped                                                     |
|-------------------------------------------------------------------------------------------|-----------------------------------------------------------------|
| Videos a donor watched, liked or bookmarked, with or without Research API infos           | Videos that were only shared or commented on, unless queued with `enqueue_all_videos` |
| The video's metadata, statistics and original caption                                     | Video files, cover images, comments                             |
|                                                                                           | User pages (the code can fetch them, but nothing uses it)       |
|                                                                                           | Translated captions and creator-written caption files           |

The scraper is **off by default**. Nothing is queued or scraped until
`TIKTOK_SCRAPER_ENABLED` is set.


## How a video gets scraped

```
donation / management command        hourly Celery task
            │                                │
            ▼                                ▼
     ScrapeTarget (queue)  ──────►  ScraperService.scrape_batch
                                             │
                    ┌────────────────────────┼─────────────────────────┐
                    ▼                        ▼                         ▼
           video page (1 request)   caption file (0–1 request)   store + mark target
```

### 1. Queueing

A video is scraped only if it has a `ScrapeTarget` row.

**Which videos are queued.** A video is queued if at least one donation shows
it as **watched, liked or bookmarked**, at any time (donated timestamps are
parsed as UTC). The watch-history, liked-videos and video-bookmarks blueprints
count, including their backup variants; shares and comments do not. Research
API infos are no reason to skip a video. The watch window (2026-07-01 to
2026-09-20, `WATCH_WINDOW_START`/`END` in
[`scraper/config.py`](../ddcs/metadata/scraper/config.py)) no longer limits
the queue; it still defines priority 3 of the
[prioritised video API](4_metadata.md#prioritised-video-api).

**What is recorded per target.**

| Field              | Meaning                                                                                                                                         |
|--------------------|-------------------------------------------------------------------------------------------------------------------------------------------------|
| `occurrence_count` | Number of **donations** that show the video as watched, liked or bookmarked. A donor who watched and liked it counts once.                       |
| `last_watched_at`  | The most recent view, like or bookmark of the video, across all donations. (Named after views for historical reasons.)                          |

**How targets get there.** Three paths through
`ddcs.metadata.scraper.service.enqueue_donated_videos`, and one command that
queues every remaining video:

- **The retrospective command** goes through all stored donations:

  ```
  python manage.py record_donated_videos [--dry-run]
  ```

  It takes the participants that have a successfully extracted donation of
  watched, liked or bookmarked videos one at a time and decrypts only those
  donations. For every video the donor interacted with it
  raises the video's count by one (or creates the target) and keeps the later
  interaction. In the same pass it rebuilds the donation infos (see
  [4_metadata.md → Donation Information Models](4_metadata.md#donation-information-models-ddcsmetadatadonationsmodels)),
  so both are always based on the same donations.

  Known test participants (`EXCLUDED_PARTICIPANT_IDS` in
  [`donations/config.py`](../ddcs/metadata/donations/config.py)) are left
  out.

  Each donation is written to the database before the next one is read.
  Nothing is collected in memory, so the number of donated videos (about 9.5
  million in total) does not affect how much memory the command needs. A
  donation that cannot be read is logged, counted and skipped.

  Because the command **adds** to the counts, it first **resets all counts
  to zero**. A run therefore always counts from scratch and can be repeated;
  a target that no interaction backs any more (for example one only test
  participants contributed) stays at 0 and at the end of the queue. The status of a target is never changed, so
  nothing that was already scraped is queued again.

  | Option      | Effect                                                                      |
  |-------------|-----------------------------------------------------------------------------|
  | `--dry-run` | Only read the donations and print the summary; nothing is reset or written  |

  The watch window cannot be changed per run; it is the constant in
  `scraper/config.py`.

  It ends with a summary (figures are illustrative):

  ```
  Watch window: 2026-07-01 to 2026-09-20 (UTC, both days included)
  Donations read: 25
  Donations that could not be read: 0
  Test participants left out: 2
  Summed over donations:
    Videos watched: 5310
    Videos liked: 412
    Videos bookmarked: 87
    Videos with an interaction in the window: 2140
  Donation infos:
    Rows with counts reset: 0
    Rows created: 5120
    Counts raised on existing rows: 689
    Rows no donation backs any more, deleted: 12
  Scrape queue:
    Targets with ranking reset: 0
    Targets created: 680
    Counts raised on existing targets: 1460
  ```

  "Summed over donations" counts a video once per donor, so each figure is an
  upper bound on the number of distinct videos, which the command does not
  track. A dry run stops after that block.

  If the command is interrupted, the counts are partial. Run it again; the
  reset makes it start over. The scraper can keep running in the meantime: it
  simply works with the counts as they fill in.

- **New donations.** `register_donation_metadata` applies the same rule to
  every incoming donation: each video it shows as watched, liked or
  bookmarked gets its count raised by one (or a new target),
  and the later interaction is kept.

**The counts are not exact, by design.** They only rank the queue. A donation
is counted twice if its processing is retried after a later step failed, or
if it arrives while the command is running and is then also read by it.
Running the command again brings the counts back in line.

- **Imported links.** Lists of videos from outside the donations (e.g. a
  partner dataset) are queued from a CSV file:

  ```
  python manage.py import_video_links videos.csv --origin DATAPODS [--column link] [--dry-run]
  ```

  The file needs a header row; `--column` (default `link`) names the column
  with the video links (`https://www.tiktok.com/@user/video/<id>`, photo links
  and bare IDs work too; short links such as `vm.tiktok.com/...` cannot be
  resolved and are counted as unparseable). Other columns are ignored. The
  file is streamed in chunks (`--chunk-size`, default 5000), each committed on
  its own, so millions of rows are fine.

  Imported targets have no count and no watch date, so they are scraped
  **after all donated videos**; `record_donated_videos` leaves them there.
  Existing targets keep their status and ranking. The import can be
  repeated without effect, so an interrupted run is simply started again.
  Start with `--dry-run` to check how many rows cannot be parsed.

  With `--origin DATAPODS`, every video in the file is also marked
  `in_datapods`, new or already in the database. That ranks it like a donated
  video in the prioritised video API (priority 3 or 4, see
  [4_metadata.md](4_metadata.md#priorities)); the scrape queue order is not
  affected.

- **Everything else.** Every video in the database that has neither a target
  nor scraped infos is queued with

  ```
  python manage.py enqueue_all_videos [--chunk-size 5000] [--dry-run]
  ```

  This covers donated videos queued under the earlier, narrower rule (only
  interactions in the watch window, no Research API infos) and videos only
  the Research API delivered. Donated videos are ranked from their
  [donation infos](4_metadata.md#donation-information-models-ddcsmetadatadonationsmodels)
  without decrypting anything: the most recent interaction, and the highest
  of the per-kind donor counts (never more than the number of donations).
  Videos without donation infos get no rank and are scraped last. Targets
  marked `covered_by_api` are set back to `pending`. Existing targets are
  otherwise untouched, so nothing scraped or given up on is queued again.

  The videos are read in chunks of primary keys, each written on its own,
  so the command needs little memory and no long-running statement. It can
  be repeated without effect; an interrupted run is simply started again.
  Run it with `--dry-run` first to see how many targets it would create.
  It does not run on its own: videos the Research API delivers later are
  only queued by running it again. A later `record_donated_videos` run
  replaces the estimated counts with exact ones.

Videos that have no `TikTokVideo` row yet get one (`added_by = DONATION`, or
the `--origin` of an import). Videos already in the database keep their
`added_by`.

### 2. Order: widely seen recent videos, then most recent

The queue is worked off in three steps:

1. **Priority group, most donors first.** Targets with an
   `occurrence_count` of at least 15 and a `last_watched_at` on or after
   2026-08-01 (UTC), ordered by count, then most recent interaction. Videos
   that many donors saw matter most for the study.
2. **Everything else, most recent interaction first**, whatever the count.
   The videos donors interacted with most recently are the most likely to
   still be online. Targets with a last interaction before 2026-08-01
   therefore follow after the newer ones, and targets without a date come
   last.
3. **Re-checks of unavailable videos**, only once nothing from steps 1 and 2
   is due. TikTok's "unavailable" answer is not always permanent (a private
   video can be made public again), so each such video is checked up to
   `TIKTOK_SCRAPER_UNAVAILABLE_MAX_CHECKS` times (default 3) in total. The
   re-checks go in passes, fewest checks first: every unavailable video is
   checked a second time before any is checked a third time. There is no
   minimum wait between two checks of the same video.

The thresholds are defined in
[`scraper/config.py`](../ddcs/metadata/scraper/config.py)
(`PRIORITY_MIN_OCCURRENCES`, `PRIORITY_WATCHED_SINCE`). Below the count
threshold the count plays no role, so a handful of duplicate donations
cannot push a video to the front.

### 3. The task

`ddcs.metadata.scraper.tasks.scrape_pending_videos` is scheduled hourly at
minute 15, and while there is work it runs continuously:

- One run takes up to `TIKTOK_SCRAPER_BATCH_SIZE` targets (default 3000) and
  stops starting new videos about 50 minutes in.
- **Runs follow each other without a gap.** A run that leaves pending targets
  behind queues the next run itself (5 seconds later). The chain ends when the
  queue is empty or a run was aborted.
- The hourly schedule entry is what (re)starts the chain: after the queue was
  empty, after a worker restart, and once a
  [cool-down](#cool-down-after-aborts) has passed.
- A Redis lock ensures only one run is active; a run that finds the lock held
  skips.
- A run started by hand with `max_videos` is a one-off and queues nothing.

### 4. Pacing

`TIKTOK_SCRAPER_RATE_DELAY` (default 1 second) is the minimum time between the
**starts** of two video-page requests. Time spent loading a page, downloading
its caption and storing the result counts towards that interval, so the
scraper only waits for what is left of it. With the default, the ceiling is
60 videos per minute.

**Jitter.** Each interval is stretched or shortened by a random factor,
`TIKTOK_SCRAPER_RATE_JITTER` (default 0.3, so between 70% and 130% of the
delay). Requests then don't arrive in a perfectly regular rhythm, while the
average rate stays the same. This removes one, fairly weak, sign of
automation. It does not hide the volume of requests, where they come from, or
that they are not made by a browser; do not expect it to prevent blocking.

Caption downloads are **not** paced by default. They go to a different host (a
CDN) than the pages, so slowing them down would not protect the page host.
`TIKTOK_SCRAPER_CAPTION_DELAY` adds a pause before each caption download if
that host turns out to object.

Measured on 2026-10-06 from a development machine, twelve videos of which
eight had a caption: 27 seconds (27 videos/min) with the earlier pacing, where
the delay was added after every request including captions, and 12 seconds
(about 60 videos/min) with the pacing described here. This shows the effect of
the pacing change on a small sample; it is not a production throughput figure.

### 5. Outcome per target

| `ScrapeTarget.status` | Meaning                                                                             | Retried?                                                                                                                                       |
|-----------------------|-------------------------------------------------------------------------------------|------------------------------------------------------------------------------------------------------------------------------------------------|
| `pending`             | Waiting. Also what a target stays when TikTok blocked the request.                  | yes                                                                                                                                            |
| `success`             | Infos and statistics stored, `TikTokVideo.scraped_at` set.                          | no                                                                                                                                             |
| `unavailable`         | TikTok reports the video as gone or private (`tiktok_status_code`).                 | once the queue is done, `TIKTOK_SCRAPER_UNAVAILABLE_MAX_CHECKS` checks in total ([order](#2-order-widely-seen-recent-videos-then-most-recent)) |
| `covered_by_api`      | No longer set. Until 2026-12, the Research API having the video was a reason to skip it. | no; `enqueue_all_videos` sets these back to `pending`                                                                                     |
| `failed`              | Anything else: network error, unexpected page structure, data that can't be stored. | after 6 hours, at most `TIKTOK_SCRAPER_MAX_ATTEMPTS` times                                                                                     |

### 6. When TikTok blocks

A run is **aborted** when it looks as if TikTok has stopped serving us. There
are two signs, counted separately:

| Sign                                                                                                                            | Rule              | `abort_reason`         |
|---------------------------------------------------------------------------------------------------------------------------------|-------------------|------------------------|
| TikTok refuses outright: HTTP 403 or 429. The scraper first fetches fresh cookies and retries that video once.                  | 3 videos in a row | `blocked`              |
| Videos fail without a refusal: the page has no data, the data has an unexpected structure, or the request fails on the network. | 5 videos in a row | `consecutive_failures` |

A success or an `unavailable` answer resets both counts, because either one
shows that pages are being served.

**Aborting protects the queue.** The videos in the streak that triggered the
abort stay `pending` and no attempt is counted for them. Failures are only
written as `failed` once a later video shows that scraping still works (or the
run ends with a streak too short to abort on). Without this, a night of being
blocked would use up all three attempts of thousands of targets.

The second rule rests on an assumption: that a "soft" block, where TikTok
answers normally but without the data, shows up as many failures in a row.
What such a block actually looks like on TikTok has **not** been observed. The
rule keys on the pattern, not on the page content, so it also catches the
other likely cause of mass failures: TikTok changing its page structure. In
that case runs keep aborting, the queue is preserved, and the parser needs
fixing.

An abort logs an error (which emails the admins) with the reason and the time
scraping will resume.

#### Cool-down after aborts

After an aborted run, scraping pauses:

| Aborted runs in a row  | Pause    |
|------------------------|----------|
| 1                      | 1 hour   |
| 2                      | 2 hours  |
| 3                      | 4 hours  |
| 4                      | 8 hours  |
| 5                      | 16 hours |
| 6 or more              | 24 hours |

- During the pause, scheduled runs are skipped. The first scheduled run after
  the pause tries again.
- A run that gets at least one success or `unavailable` answer ends the
  cool-down and resets the count. Another abort lengthens it.
- A run started by hand with `max_videos` ignores the pause (it is an explicit
  test), but its result still counts: an abort lengthens the pause, a healthy
  run ends it.
- The state is kept in the cache (Redis) for a week. If the cache is flushed,
  the cool-down is gone and the next scheduled run proceeds.

**Resuming right away.** While a cool-down is active, the metadata dashboard
shows a notice in the "Scraper queue" card with a **Resume scraping now**
button. It ends the cool-down and queues a run. The same from a shell
(`python manage.py shell`):

```python
from ddcs.metadata.scraper.service import clear_cooldown
from ddcs.metadata.scraper.tasks import scrape_pending_videos
clear_cooldown()
scrape_pending_videos.delay()
```

Resuming while TikTok is still blocking leads to another abort and a longer
pause.


## What is stored

All writes go through `ScraperService`. Fields that the Research API also
provides have the **same name, type and value format** as on the Research API
models, so both sources can be read the same way.

### `VideoInfosScraped` (one row per successful scrape)

| Field                                                                             | Shared with `APIVideoInfos` | Notes                                                                                                                 |
|-----------------------------------------------------------------------------------|:---------------------------:|-----------------------------------------------------------------------------------------------------------------------|
| `description`                                                                     |             ✓              |                                                                                                                       |
| `create_time`                                                                     |             ✓              | Publish time as reported on the page                                                                                  |
| `duration`                                                                        |             ✓              | Seconds                                                                                                               |
| `video_mention_list`                                                              |             ✓              | Mentions as written in the description, without "@". Checked against Research API rows of the same videos: identical. |
| `effect_list`                                                                     |             ✓              | Stored as scraped. **Not** compared with the Research API's format (no sample video with effects was available).      |
| `voice_to_text`                                                                   |             ✓              | Text of the original-language caption, see [Captions](#captions)                                                      |
| `caption_status`, `caption_vtt`, `caption_language`, `caption_is_auto_generated`  |  See [Captions](#captions)  |
| `location_created`                                                                |      as `region_code`       | Same information as the Research API's `region_code`, stored under the page's name. The prioritised video API serves it as `region_code`. |
| `text_language`, `category_type`                                                  |                             |                                                                                                                       |
| `is_ad`, `is_aigc`, `aigc_description`                                            |                             |                                                                                                                       |
| `original_item`, `official_item`, `private_item`                                  |                             |                                                                                                                       |
| `diversification_id`, `diversification_labels`                                    |                             |                                                                                                                       |
| `height`, `width`                                                                 |                             |                                                                                                                       |
| `raw`                                                                             |                             | See below                                                                                                             |

The Research API fields `is_stem_verified` and `video_label` have no scraped
counterpart.

**`raw`** holds the complete video object from the page
(`__DEFAULT_SCOPE__` → `webapp.video-detail` → `itemInfo` → `itemStruct`) with
two things removed: every URL value (they are signed and expire) and the
per-bitrate encoding blocks (`bitrateInfo`, `PlayAddrStruct`). TikTok changes
this structure without notice; keeping it means fields we don't map today can
be recovered later without scraping again. Nothing outside `itemStruct` is
stored.

### `VideoStatisticsScraped` (one row per successful scrape)

| Field                                                                         | Shared with `APIVideoStatistics`  |
|-------------------------------------------------------------------------------|:---------------------------------:|
| `view_count`, `like_count`, `comment_count`, `share_count`, `favorites_count` |                ✓                 |
| `repost_count`                                                                |                                   |

### Changes to `TikTokVideo`

On success the service sets `scraped_at` and fills in `user`, `music` and
`inferred_create_time` and adds hashtags, **only where they are empty**. It
never replaces a value another source has set. Users, music and hashtags it
has to create get `added_by = SCRAPER`.


## Captions

### What a caption is

A caption is TikTok's transcript of what is spoken in a video. It is a small
text file in WebVTT format: a list of timed cues.

```
WEBVTT

00:00:00.400 --> 00:00:01.600
Hallo zusammen

00:00:02.200 --> 00:00:03.520
heute geht es um die Wahl
```

A video can have several caption files: the transcript in the spoken language,
machine translations into other languages, and sometimes a file written by the
creator. Many videos have none.

### What is collected

Only the **original-language** caption, one file per video.

| Collected                                  | Not collected                                     | Why not                                                    |
|--------------------------------------------|---------------------------------------------------|------------------------------------------------------------|
| The caption flagged as original, in WebVTT | Machine translations (e.g. English)               | Derived from the original; each would cost another request |
|                                            | Creator-written files (`creator_caption` format)  | Different format, not examined                             |

### Where it comes from

The video page does not contain the transcript, only links to the files:

- `itemStruct.video.claInfo.captionInfos`: one entry per caption with
  `language`, `captionFormat`, `isOriginalCaption`, `isAutoGen` and `url`.
- `itemStruct.video.subtitleInfos`: a second listing of the same files (not
  used).

**Selection rule** (`TikTokParser.select_original_caption`): the first
`captionInfos` entry with `isOriginalCaption` true, `captionFormat` equal to
`webvtt`, and a `url`. If there is none, the video counts as having no caption
and no request is made.

The file is then downloaded with one additional request
(`TikTokScraper.fetch_original_caption`), after the usual rate-limit delay.

### What is stored

| Field                       | Content                                                                                                                                                        |
|-----------------------------|----------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `caption_status`            | What happened, see below                                                                                                                                       |
| `voice_to_text`             | The spoken text as one line: cue texts joined with single spaces, without header, timestamps, cue identifiers or inline markup (`TikTokParser.webvtt_to_text`) |
| `caption_vtt`               | The file exactly as downloaded, including timestamps                                                                                                           |
| `caption_language`          | TikTok's language tag of the caption, e.g. `deu-DE`                                                                                                            |
| `caption_is_auto_generated` | TikTok's `isAutoGen` flag, see the caveat below                                                                                                                |

| `caption_status` | Meaning                                                        |
|------------------|----------------------------------------------------------------|
| `fetched`        | Caption downloaded and stored                                  |
| `none_available` | The video has no original-language WebVTT caption              |
| `failed`         | The video has one, but the download failed                     |
| `not_requested`  | Caption collection was switched off when the video was scraped |

The caption links themselves are not stored (they are removed from `raw` like
every other URL). The listing without links stays in `raw`, so it remains
visible which other captions a video had.

### Relation to the Research API's `voice_to_text`

`voice_to_text` on `VideoInfosScraped` is the same content in the same format
as `APIVideoInfos.voice_to_text`. This was checked on 2026-10-06 against six
videos (three German, three Arabic) that have both: the text derived from the
scraped caption was **identical**, character for character, to the Research
API value. Six videos is a small sample; treat the two as equivalent, but not
as guaranteed to match in every case.

### Limits

- **No backfilling.** Caption links are signed and expire about two to three
  days after the page was loaded. A caption can only be collected while the
  video is being scraped. Videos scraped while the feature was off
  (`not_requested`) or whose download failed (`failed`) do not get a caption
  later unless the video is scraped again, which the queue does not do.
- **Coverage.** Videos without speech, and many others, have no caption. How
  large the share is has not been measured.
- **Quality.** The transcripts are produced by speech recognition and contain
  recognition errors. The language TikTok detects can be wrong.
- **`caption_is_auto_generated` is not a quality indicator.** In the videos
  examined, the original transcripts carried `isAutoGen: false` although they
  are evidently machine transcripts, while machine translations carried
  `true`. The flag seems to mark translations, not human-written text.

### Cost

Each captioned video needs two requests instead of one. The caption download
is not paced (see [Pacing](#4-pacing)) and its duration counts towards the
interval between page requests, so with the default settings captions cost
little or no throughput. They do add load on TikTok's CDN. To collect metadata
only, set `TIKTOK_SCRAPER_FETCH_CAPTIONS` to false.

### Failure handling

A caption problem never fails the video. The video's metadata and statistics
are stored, the target becomes `success`, and `caption_status` is `failed`.
Failed downloads are not retried.

Caption files are served from a different host (a TikTok CDN) than the video
pages. If that host starts refusing requests, video scraping continues and the
run does **not** abort; the sign is a high `captions_failed` count in the
run's statistics. Whether that host applies its own rate limits is not known.
If it does, raise `TIKTOK_SCRAPER_CAPTION_DELAY`.

### Data protection

A transcript is what a person said in a video. It is more personal than counts
and flags and should be handled like the Research API's `voice_to_text`:
covered by the project's data protection and ethics framing, and not passed on
more freely than that field.


## External scrapers

Scrapers running outside this application can work on the same queue through
two API endpoints: they **claim** videos that are missing metadata, scrape
them, and **submit** what they found. The server stores it with the same code
the built-in scraper uses, so the stored data is identical whichever scraper
produced it.

Both endpoints are listed in the API docs (`/api/docs/`).

### Access

Token authentication, as for the rest of the API, plus a permission. To set up
a scraper, in the Django admin:

1. Create a user for it (it needs no staff status and no usable password).
2. Give the user the permission **"Can claim scrape targets and submit scraped
   results"** (`ddcs_metadata_scraper.sync_scrape_targets`), directly or
   through a group.
3. Create a token for the user (Auth Token → Tokens) and hand it to the
   scraper, which sends it as `Authorization: Token <key>`.

A token without the permission can read the metadata API but gets `403` here.

### Claiming videos

```
POST /metadata/api/v1/tiktok/scrape-targets/claim/
{"limit": 100, "scraper_id": "uzh-vm-2"}
```

| Field        | Meaning                                                                                                                           |
|--------------|-----------------------------------------------------------------------------------------------------------------------------------|
| `limit`      | Number of videos wanted, 1 to 500 (default 100)                                                                                   |
| `scraper_id` | Optional free text (up to 100 characters) naming the scraper instance, e.g. its host. Stored with the targets, see below.         |

```
{
  "lease_expires_at": "2026-10-07T09:15:00Z",
  "results": [
    {"id_tiktok": 7470493179767344430, "occurrence_count": 21, "last_watched_at": "2026-09-12T18:03:11Z"}
  ]
}
```

The videos come in [queue order](#2-order-widely-seen-recent-videos-then-most-recent).
An empty list means there is nothing to scrape at the moment.

Claiming **leases** the videos to the caller for
`TIKTOK_SCRAPER_EXTERNAL_LEASE_MINUTES` (default 60). While the lease runs,
no other scraper gets them, including the built-in one, which leases its own
batch in the same way. A video no result arrives for returns to the queue
when the lease runs out. Claim only as much as can be scraped within the
lease.

### Submitting results

```
POST /metadata/api/v1/tiktok/scrape-targets/results/
{"results": [ {...}, {...} ]}
```

At most 50 entries per request, one per video:

| Field                     | For outcome   | Content                                                                                                                                |
|---------------------------|---------------|----------------------------------------------------------------------------------------------------------------------------------------|
| `id_tiktok`               | all           | The video                                                                                                                              |
| `outcome`                 | all           | `success`, `unavailable`, `failed` or `released`, see below                                                                            |
| `data`                    | `success`     | The video's **raw** `itemStruct` object from the page (`__DEFAULT_SCOPE__` → `webapp.video-detail` → `itemInfo` → `itemStruct`), as is |
| `caption`                 | `success`     | Optional, see below                                                                                                                    |
| `tiktok_status_code`      | `unavailable` | The `statusCode` TikTok returned in place of the video                                                                                 |
| `error_type`, `error_msg` | `failed`      | What went wrong, in the scraper's words                                                                                                |

| `outcome`     | When                                                  | Effect on the target                                                                                                        |
|---------------|-------------------------------------------------------|-----------------------------------------------------------------------------------------------------------------------------|
| `success`     | The page was loaded and contained the video           | Data stored as described under [What is stored](#what-is-stored); `success`                                                 |
| `unavailable` | TikTok reports the video as gone or private           | `unavailable`, check counted; checked again once the queue is done, `TIKTOK_SCRAPER_UNAVAILABLE_MAX_CHECKS` checks in total |
| `failed`      | Something specific to this video went wrong           | `failed`, attempt counted; retried after 6 hours, at most `TIKTOK_SCRAPER_MAX_ATTEMPTS`                                     |
| `released`    | The video was not scraped, e.g. because TikTok blocks | Back in the queue at once, no attempt counted                                                                               |

**A blocked scraper must release, not fail.** The built-in scraper leaves
targets untouched when TikTok stops serving it
(see [When TikTok blocks](#6-when-tiktok-blocks)). The server cannot tell
this for a remote scraper: reporting such videos as `failed` uses up their
attempts. Send `released` for them, or nothing at all and let the lease run
out.

**Caption.** `caption` is an object with a `status`:

| `status`         | Other fields                                                                 |
|------------------|------------------------------------------------------------------------------|
| `fetched`        | `vtt` (the WebVTT file as downloaded), `language`, `is_auto_generated`       |
| `none_available` |                                                                              |
| `failed`         |                                                                              |

Without `caption`, the video is stored as `not_requested`. The server derives
`voice_to_text` from `vtt`; the meaning of the fields and which caption to
pick are described under [Captions](#captions).

**Response.** Always `200` with one entry per submitted entry, in the same
order: `{"id_tiktok": ..., "status": ..., "detail": "..."}`. Entries are
handled independently, so one unusable entry does not affect the others.

| `status`       | Meaning                                                                                                                         |
|----------------|---------------------------------------------------------------------------------------------------------------------------------|
| `stored`       | `success` accepted, data stored                                                                                                 |
| `recorded`     | `unavailable` or `failed` noted                                                                                                 |
| `released`     | Lease ended                                                                                                                     |
| `already_done` | The target was finished before (e.g. the same result sent twice). Nothing changed.                                              |
| `not_claimed`  | The video is not claimed by this account: never claimed, unknown, or claimed by someone else after the lease ran out            |
| `invalid`      | The entry is malformed, `data` belongs to another video (target left untouched), or the data could not be stored (target `failed`) |

A result that arrives after the lease ran out is still accepted, as long as
nobody else has claimed or finished the video since. Only a request whose
outer structure is wrong (no `results` list, more than 50 entries) is
answered with `400`.

### Who scraped what

`ScrapeTarget` records the account that claimed a target (`claimed_by`), the
`scraper_id` it gave (`claimed_by_label`) and the end of the lease
(`claimed_until`). Account and label stay on the target after it is finished.
The built-in scraper has no account and the label `internal`. The label is
whatever the client sent: it tells instances apart, it does not prove
anything. All three are shown in Admin → Scrape targets, and the dashboard's
"Scraper queue" card shows how many targets are currently claimed.

### Things to know

- **Queueing still depends on `TIKTOK_SCRAPER_ENABLED`.** While it is off,
  donations queue nothing. To use external scrapers only, switch it on and do
  not add the periodic task (or remove it); the endpoints themselves work
  regardless of the setting.
- **Request size.** One entry can be tens of kilobytes (`itemStruct` plus
  caption file). The web server's request size limit has to allow for 50 of
  them, or clients have to send smaller batches.
- **Trust.** An account with the permission can store metadata for the videos
  it claimed, and the server cannot check it against TikTok. It only refuses
  data whose `id` is not the claimed video's.


## Configuration

All settings are read from the environment (see `.env.example`).

| Setting                                 | Default        | Effect                                                                                                                                                            |
|-----------------------------------------|----------------|-------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `TIKTOK_SCRAPER_ENABLED`                | `False`        | Master switch. While off, donations queue nothing and the task returns immediately.                                                                               |
| `TIKTOK_SCRAPER_RATE_DELAY`             | `1.0`          | Minimum seconds between the starts of two video-page requests                                                                                                     |
| `TIKTOK_SCRAPER_RATE_JITTER`            | `0.3`          | Random variation of that interval as a fraction (0.3 = ±30%); `0` switches it off                                                                                 |
| `TIKTOK_SCRAPER_CAPTION_DELAY`          | `0.0`          | Seconds to wait before each caption download                                                                                                                      |
| `TIKTOK_SCRAPER_BATCH_SIZE`             | `3000`         | Maximum number of videos per run                                                                                                                                  |
| `TIKTOK_SCRAPER_MAX_ATTEMPTS`           | `3`            | Attempts before a failing video is given up on                                                                                                                    |
| `TIKTOK_SCRAPER_UNAVAILABLE_MAX_CHECKS` | `3`            | Checks in total of a video TikTok reports as unavailable                                                                                                          |
| `TIKTOK_SCRAPER_FETCH_CAPTIONS`         | `True`         | Also download the original-language caption                                                                                                                       |
| `TIKTOK_SCRAPER_EXTERNAL_LEASE_MINUTES` | `60`           | Minutes an [external scraper](#external-scrapers) keeps the videos it claimed                                                                                     |
| `CELERY_TIKTOK_SCRAPER_QUEUE`           | default queue  | Celery queue for the scraping task. While targets are pending the scraper occupies one worker continuously, so a separate queue with its own worker is advisable. |

The schedule entry is `scraper-scrape-pending-videos` in
`CELERY_BEAT_SCHEDULE`. The beat schedule is stored in the database: on an
existing deployment the entry has to be added once in the Django admin
(Periodic tasks).


## Operating it

### First run in production

Behaviour from the production server's network has not been tested; TikTok may
treat it differently from a development machine. Start small:

1. Set `TIKTOK_SCRAPER_ENABLED=True` and deploy (migrations included). Do not
   add the periodic task yet: without it nothing is scraped on its own.
2. See how much there is: `python manage.py record_donated_videos --dry-run`.
   This already reads and decrypts every donation of watched, liked and
   bookmarked videos, so it also shows how long that part takes. Check that
   the test participants are reported as left out.
3. Fill the queue: `python manage.py record_donated_videos`. This also
   rebuilds the donation infos. Queueing alone sends no requests to TikTok.
4. Run one small batch by hand and look at the returned statistics:

   ```python
   from ddcs.metadata.scraper.tasks import scrape_pending_videos
   scrape_pending_videos(max_videos=50)
   ```

5. If the result looks right, add the periodic task.

Re-run `record_donated_videos` from time to time to bring the counts back in
line (see [Queueing](#1-queueing)).

### Reading a run's statistics

The task logs and returns one dictionary per run. The most recent run is also
shown on the metadata dashboard ("Scraper queue" card) for about a day:

| Key                 | Meaning                                                                                      |
|---------------------|----------------------------------------------------------------------------------------------|
| `scraped`           | Videos stored                                                                                |
| `unavailable`       | Videos TikTok reports as gone or private                                                     |
| `failed`            | Videos that failed for another reason                                                        |
| `blocked`           | Requests TikTok refused                                                                      |
| `captions_fetched`  | Captions stored                                                                              |
| `captions_failed`   | Captions that exist but could not be downloaded                                              |
| `aborted`           | `True` if the run stopped because TikTok appears to be blocking                              |
| `abort_reason`      | `blocked`, `consecutive_failures`, or empty; see [When TikTok blocks](#6-when-tiktok-blocks) |
| `seconds`           | Wall time of the run                                                                         |
| `videos_per_minute` | Videos a page was requested for, per minute, whatever the outcome                            |

`videos_per_minute` is the number to watch when tuning: it should sit just
below `60 / TIKTOK_SCRAPER_RATE_DELAY`. If it is clearly lower, page loads are
slower than the delay and lowering the delay will not help.

### Where to look

- **Metadata dashboard** (`/metadata/dashboard/`): the "Scraper queue" card
  shows the number of targets per status, the time of the last success and the
  last run's statistics. While scraping is paused after aborts it also shows
  until when, and how to resume immediately.
- **Admin → Scrape targets**: every target with status, donor count, last
  watch date, attempts, last error and TikTok's status code, in queue order,
  and who claimed it. Read-only.
- **Admin → TikTok videos**: scraped infos and statistics appear as inlines on
  the video.

### Tests

The scraper's tests run offline as part of `python manage.py test`. Tests that
send real requests to tiktok.com are skipped unless asked for:

```
TIKTOK_LIVE_TESTS=1 python manage.py test ddcs.metadata.scraper
```

They rely on specific public videos still existing and will start failing when
those are removed.


## Known unknowns

- **Production network.** Everything was verified from a development machine.
  Whether TikTok serves the same data to the production server, and at what
  request rate it starts blocking, is untested.
- **Duration of the retrospective run.** `record_donated_videos` needs
  little memory whatever the data size, but its run time on the production
  data (about 9.5 million donated videos) is not measured. It was run
  against a development database with 25 donations, none of which had
  liked or bookmarked videos extracted: reading those two blueprints is
  covered by tests only.
- **What a soft block looks like.** Not observed. The abort on consecutive
  failures assumes it shows up as many failed videos in a row.
- **Production throughput.** No figures yet. Fill them in from the
  `videos_per_minute` of the first production runs before changing the delay
  or adding concurrency.
- **`effect_list`.** Stored as scraped; its format has not been compared with
  the Research API's.
- **Caption host limits.** Not known whether the CDN serving caption files
  rate-limits separately.
- **Caption coverage.** The share of videos with an original-language caption
  has not been measured.
- **Stability.** The page structure is undocumented and can change at any
  time. A change shows up as runs aborting with `consecutive_failures` while
  TikTok is otherwise reachable.
