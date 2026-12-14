# skillpedia-stars
Star counts for Skillpedia skills (one discussion per skill, 👍 = star)

How it works:

- Every Skillpedia skill page carries a star button linking to a
  discussion titled `star:<slug>` in this repo (category: Stars).
- `sync_discussions.py` (workflow: every 6 h) reads the published
  skill list (`https://zixwei.github.io/Skillpedia/api/index.json`)
  and creates any missing `star:<slug>` discussion, throttled to 500
  per run. New skills therefore enter counting automatically.
- `count_stars.py` (workflow: every 6 h) scans all `star:<slug>`
  discussions, counts 👍 reactions from accounts at least 30 days old
  (deduplicated by account), merges duplicate discussions per slug,
  and writes `stars.json`, which skill pages fetch client-side to
  show the count and link the button.

Tests: `python3 -m unittest test_stars -v` (no network).
