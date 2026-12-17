# skillpedia-stars
Star counts for Skillpedia skills (one discussion per skill, 👍 = star)

How it works:

- Every Skillpedia skill page carries a star button linking to a
  discussion titled `star:<slug>` in this repo (category: Stars).
- `sync_discussions.py` reads the published skill list
  (`https://zixwei.github.io/Skillpedia/api/index.json`), lists the
  existing `star:<slug>` discussions, and creates the missing ones
  in one bounded batch. New skills therefore enter counting
  automatically.
- `count_stars.py` (workflow: every 6 h) scans all `star:<slug>`
  discussions (light listing: reaction totals only, reactors
  fetched only when present; pages spaced, rate limits retried
  with backoff), counts 👍 reactions from accounts at least 30 days old
  (deduplicated by account), merges duplicate discussions per slug,
  and writes `stars.json`, which skill pages fetch client-side to
  show the count and link the button.

Stars are a reputation/recognition signal, not a safety signal,
and must not be presented as a safety conclusion.

Tests: `python3 -m unittest test_stars -v` (no network).

## Backfill plan (full library)

Measured 2026-12-17 06:30 ET: index 20,556 skills, 4,701 star
discussions exist, 15,855 missing, 0 duplicate titles. (The old
201-entry pilot figure is stale; the pipeline has been running.)

Pacing, chosen to stay well under GitHub's secondary rate limits
for content creation (about 80/minute and 500/hour) and the GraphQL
points budget (5,000/hour; a 100-discussion listing page costs
1 point, so a full 20k listing is ~206 points):

| Phase | Batch | Cadence | Rate |
|---|---|---|---|
| Acceptance | 1 slug, twice (second run must create 0) | manual dispatch `only_slug` | - |
| Small batch | 5, then 50 | manual dispatch `max_create` | 30/min |
| Full backfill | 200 | hourly (`sync-discussions`, :47) | 200/hour |
| Fallback | 50 | every 6 h (inside `count-stars`, :17) | +200/day |

Combined worst hour is 250 creations, half the secondary limit.
A manual 400-cap dispatch in the same hour as the scheduled 200
+ fallback 50 could reach 650, above the ~500/hour guidance;
reactive rate-limit handling is the net there.
At ~5,000/day the 15,855 backlog drains in roughly 3-4 days.
Hard caps in the script clamp any manual dispatch to
`--max-create <= 400` and `--delay >= 1.5 s`, so a typo cannot
burst the API. Do not raise the hourly batch without re-checking
the secondary limits.

Resume / idempotency: there is no cursor file to corrupt. Every run
re-lists all existing discussions first (a partial listing creates
nothing) and only creates titles that are absent, so an interrupted
or rate-limited run is resumed by the next scheduled run. Rate
limits are checked via the GraphQL `rateLimit` field on listing
responses and refreshed every 25 creations (mutation responses
carry no `rateLimit`; creation stops below a 300-point reserve).
A 403 counts as a rate limit only with rate-limit markers; a
permission 403 stops as `permission_denied` with a non-zero exit.
Definitive per-item create failures are recorded in the progress
`failures` list and the batch continues; the slug stays missing
and is retried next run. A short
`Retry-After` (<= 90 s) is honoured with bounded retries, a long
one stops the batch with partial progress and exit 0. Ambiguous
create failures (network / HTTP 5xx) are never retried in-process,
because the discussion may already exist; the next listing decides.

Progress: each sync run writes `backfill-progress.json`
(index total, existing, missing, created this run, remaining,
batches-remaining estimate, last slug, rate-limit state, failures,
status: `batch_complete` / `complete` / `complete_with_failures` /
`rate_limited` / `ambiguous_error` / `permission_denied` /
`dry_run` / `error`), printed
to the workflow run summary and uploaded as an artifact
(`backfill-progress-<run_id>`, 30-day retention). Completion is
`missing_before: 0` / status `complete`, cross-checked against
`stars.json` count and the discussions total. After completion the
hourly run only creates discussions for newly ingested skills;
dropping the cron back to every 6 h is an optional follow-up.
