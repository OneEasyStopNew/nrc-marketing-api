# Feed video (NRC-9)

A 1:1, 4:5 or 16:9 video can be a feed post on a Facebook Page or an Instagram account. A 9:16
video stays a Reel. Frontend notes: `contracts/examples/nrc9-video-format.md`.

| | Reel | Feed video |
|---|---|---|
| `post_format` | `short_video` | `feed_video` |
| publication `content_type` | `short_video` | `video` |
| video shape | 9:16 | 1:1, 4:5 or 16:9 (within 1%) |

`GET /capabilities` lists `feed_video` once per channel with `accepted_aspect_ratios`
`["4:5", "1:1", "16:9"]` and `aspect_ratio` `1:1` (the shape shown by default). Other formats have
an empty list. The post format is chosen by the shape of the video: `post_format_for_video(width,
height)` in `app/services/video_formats.py` answers `short_video`, `feed_video` or nothing (5:4,
4:3 and any other shape).

## Limits

| | Facebook Page | Instagram |
|---|---|---|
| file type | MP4 | MP4 (MOV accepted by Instagram, uploads are MP4) |
| size | not stated by Meta (unverified) | 300 MB |
| duration | not stated by Meta (unverified) | 3 to 900 s |
| codecs | not stated by Meta (unverified) | H.264 or HEVC, AAC; checked by Instagram |
| sent as | `POST /{page}/videos` with `file_url` | Reel container, `share_to_feed=true` |

Sources: Graph API Page videos reference (Facebook), IG User Media reference (Instagram, checked
17 Dec 2026). The shapes are this app's choice, not Meta's: Instagram takes 0.01:1 to 10:1. The
Page videos reference and the video publishing guide name no size, duration, codec or shape limit,
so none is enforced for Facebook beyond file type and the upload limits; the record's note says so
(`shortcut:`). Instagram has no feed video type: the Content Publishing API publishes videos as
Reels, and `share_to_feed` only asks for the feed as well as the Reels tab; Instagram decides.

## Publishing

- Approval covers one content type per post format: a `feed_video` approval publishes as `video`
  only, a `short_video` one as `short_video` only. Anything else is
  `409 PUBLICATION_NOT_ALLOWED` with reason `CONTENT_TYPE_NOT_APPROVED`.
- Facebook: one `POST /{page}/videos` makes the video visible, and it answers the video id only.
  The id is kept as `provider_media_id` and polled with `GET /{video}?fields=status` (`ready` is
  published, `error` fails). There is no post id, so no permalink. A lost answer has nothing to
  look up: the publication is UNKNOWN and a person reconciles it, as for a text post.
- Instagram: the same container, quota and status flow as a Reel.
- No database change: post formats and content types are plain text columns with no constraint.
- Record versions moved to `meta-v26.0-2026-12-17` and `instagram-v26.0-2026-12-17`, so a post
  scheduled before this is blocked at send with `CAPABILITY_CHANGED` and has to be scheduled again.
