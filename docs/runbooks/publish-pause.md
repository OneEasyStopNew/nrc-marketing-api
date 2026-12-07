# Emergency publish pause (NRC-14)

Facebook Page publishing is live on staging (`PUBLISHING_MODE=live`). Three stops, smallest first:

| Stop | How | Effect |
|---|---|---|
| One tenant | `POST /v1/marketing/publishing-controls/pause {"reason": "..."}` (role `publisher`); `POST .../resume` to lift | The next dispatch step waits (`state_code` `PUBLISHING_PAUSED`). Nothing is cancelled; new publications are still accepted and wait. No deploy. |
| All tenants | `PUBLISHING_PAUSED=true`, restart the connector worker | Same, for every tenant. Also set it before workers start after a database restore. |
| Switch off | `PUBLISHING_MODE=off`, redeploy | Due publications become BLOCKED (`PUBLISHING_DISABLED`); retry them once it is back on. Posts already sent can't be looked up while off (UNKNOWN `CONFIRMATION_UNAVAILABLE`; `reconcile` `lookup` after it is back on). |

`GET /v1/marketing/publishing-controls` shows the mode and both pauses. Pause and resume are
logged at WARNING with who and why.

A pause never affects a post already sent: an UNKNOWN or PROCESSING publication is still looked
up, and anything Meta shows stays on the Page until someone deletes it there (the app can't
delete posts). After resuming, anything that waited longer than
`PUBLICATION_MISSED_WINDOW_SECONDS` is BLOCKED (`SCHEDULE_MISSED`) for a person to retry instead
of posting late.

Generation spend has its own stop: the generation pause in [cost-spike.md](cost-spike.md).
