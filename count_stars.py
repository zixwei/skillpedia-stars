#!/usr/bin/env python3
"""Count Skillpedia stars from GitHub Discussions thumbs-up reactions.

Reads discussions titled star:<slug> in zixwei/skillpedia-stars via the
GitHub GraphQL API and writes stars.json: slug -> {stars, discussion}.
A reaction counts only if the account is at least 30 days old
(Cue counting rule); accounts are deduplicated by databaseId.
Token comes from GITHUB_TOKEN env (Actions) or stdin with --token-stdin.

Rate-limit pacing: the listing query asks only for each discussion's
reaction totalCount (reactions(first: 1)); reactor details are fetched
per discussion only when totalCount > 0, which is almost never. The
previous shape nested reactions(first: 100) inside every listing page
and paginated with no delay and no retry: at ~4,700 discussions that
tripped GitHub's secondary rate limit mid-scan and the job failed
(stars.json went stale, 2026-12-16/17). Pages are now spaced by
--page-delay and every request retries 403/429/5xx with backoff,
honouring Retry-After, so a secondary-limit hit pauses the scan
instead of killing it. At the full ~20,556 discussions the listing is
~206 pages; with the default 0.5 s spacing that is a few minutes,
well inside the 6-hourly schedule.
"""
import argparse, datetime, email.utils, json, os, random, sys, time
import urllib.error, urllib.request

API = "https://api.github.com/graphql"
QUERY = """
query($cursor: String) {
  rateLimit { limit cost remaining resetAt }
  repository(owner: "zixwei", name: "skillpedia-stars") {
    discussions(first: 100, after: $cursor) {
      pageInfo { hasNextPage endCursor }
      nodes {
        id number title url
        reactions(first: 1, content: THUMBS_UP) { totalCount }
      }
    }
  }
}
"""
REACT_QUERY = """
query($id: ID!, $cursor: String) {
  node(id: $id) {
    ... on Discussion {
      reactions(first: 100, after: $cursor, content: THUMBS_UP) {
        pageInfo { hasNextPage endCursor }
        nodes { user { databaseId createdAt } }
      }
    }
  }
}
"""
# Secondary rate limits say "wait a few minutes"; the schedule is
# 6-hourly, so waiting is cheap and failing is what went wrong before.
RETRY_WAITS = [15, 30, 60, 120, 180]
MAX_RETRY_WAIT = 300


def parse_retry_after(headers, now=None):
    if not headers:
        return None
    value = headers.get("retry-after")
    if value is None:
        return None
    value = str(value).strip()
    try:
        return max(0, int(value))
    except ValueError:
        pass
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=datetime.timezone.utc)
    now = now or datetime.datetime.now(datetime.timezone.utc)
    return max(0, int((when - now).total_seconds()))


def retry_wait(status, headers, attempt):
    """Seconds to wait before retrying, or None to give up.

    Only 403/429 (rate limits) and 5xx/network (status 0) retry, at
    most len(RETRY_WAITS) times. Retry-After wins when present."""
    if attempt >= len(RETRY_WAITS):
        return None
    if status not in (0, 403, 429) and status < 500:
        return None
    retry_after = parse_retry_after(headers)
    if retry_after is not None:
        return min(retry_after, MAX_RETRY_WAIT)
    return RETRY_WAITS[attempt] + random.uniform(0, 2)


def gql(token, query, variables, sleep=time.sleep):
    attempt = 0
    while True:
        req = urllib.request.Request(API, data=json.dumps(
            {"query": query, "variables": variables}).encode(),
            headers={"Authorization": f"Bearer {token}",
                     "Content-Type": "application/json",
                     "User-Agent": "skillpedia-stars-counter"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                out = json.load(r)
            status, headers = 200, {}
        except urllib.error.HTTPError as e:
            status = e.code
            headers = {k.lower(): v for k, v in (e.headers or {}).items()}
            try:
                out = json.loads(e.read().decode(errors="replace"))
            except (ValueError, AttributeError):
                out = {}
        except urllib.error.URLError as e:
            status, headers, out = 0, {}, {"errors": [{"message": str(e.reason)}]}
        errors = out.get("errors") or []
        # A 403 is a rate limit only with markers; a permission 403
        # must fail loudly, not retry as throttling.
        rate_limited = status == 429 or (
            status == 403 and (headers.get("retry-after") is not None
                or str(headers.get("x-ratelimit-remaining", "")).strip() == "0")) or any(
            isinstance(err, dict) and (
                err.get("type") == "RATE_LIMITED"
                or "rate limit" in (err.get("message") or "").lower()
                or "secondary rate" in (err.get("message") or "").lower())
            for err in errors)
        if not errors and status == 200:
            return out["data"]
        # HTTP 200 + RATE_LIMITED retries as a rate limit (403 shape).
        wait = retry_wait(403 if rate_limited else status,
                          headers, attempt) if (rate_limited or status != 200) else None
        if wait is None:
            raise RuntimeError(f"GraphQL errors (HTTP {status}): {errors}")
        print(f"request hit HTTP {status} ({errors[:1]}); "
              f"backing off {wait:.0f}s (retry {attempt + 1}/{len(RETRY_WAITS)})")
        sleep(wait)
        attempt += 1


def eligible_count(users, now):
    cutoff = now - datetime.timedelta(days=30)
    seen = {}
    for u in users:
        if not u or not u.get("databaseId"):
            continue
        created = datetime.datetime.fromisoformat(
            u["createdAt"].replace("Z", "+00:00"))
        seen[u["databaseId"]] = created
    return sum(1 for c in seen.values() if c <= cutoff)


def merge_slug_discussions(rows, now):
    """rows: [(slug, number, url, users)] -> stars dict.

    Duplicate `star:<slug>` discussions (two users racing the prefilled
    create form before sync_discussions.py runs) merge into one entry:
    reactors union across duplicates (eligible_count dedupes by
    databaseId) and the lowest-numbered discussion is canonical.
    """
    by_slug = {}
    for slug, number, url, users in rows:
        by_slug.setdefault(slug, []).append((number, url, users))
    stars = {}
    for slug, discs in by_slug.items():
        discs.sort(key=lambda x: x[0])
        users = [u for _, _, us in discs for u in us]
        stars[slug] = {"stars": eligible_count(users, now),
                       "discussion": discs[0][1], "number": discs[0][0]}
    return stars


def fetch_reactors(token, discussion_id, sleep=time.sleep, page_delay=0.5):
    users, cursor = [], None
    while True:
        data = gql(token, REACT_QUERY, {"id": discussion_id, "cursor": cursor},
                   sleep=sleep)
        rc = data["node"]["reactions"]
        users += [n["user"] for n in rc["nodes"]]
        if not rc["pageInfo"]["hasNextPage"]:
            return users
        cursor = rc["pageInfo"]["endCursor"]
        if page_delay > 0:
            sleep(page_delay)


def collect_rows(token, sleep=time.sleep, page_delay=0.5):
    rows, cursor, pages = [], None, 0
    while True:
        data = gql(token, QUERY, {"cursor": cursor}, sleep=sleep)
        conn = data["repository"]["discussions"]
        pages += 1
        for d in conn["nodes"]:
            title = d["title"]
            if not title.startswith("star:"):
                continue
            slug = title[5:].strip()
            users = []
            if (d.get("reactions") or {}).get("totalCount", 0) > 0:
                users = fetch_reactors(token, d["id"], sleep=sleep,
                                       page_delay=page_delay)
            rows.append((slug, d["number"], d["url"], users))
        if pages % 50 == 0:
            rl = data.get("rateLimit") or {}
            print(f"count progress pages {pages} rows {len(rows)} "
                  f"rate_remaining {rl.get('remaining')}")
        if not conn["pageInfo"]["hasNextPage"]:
            return rows
        cursor = conn["pageInfo"]["endCursor"]
        if page_delay > 0:
            sleep(page_delay)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--output", default="stars.json")
    ap.add_argument("--page-delay", type=float, default=0.5,
                    help="seconds between listing pages (secondary-limit pacing)")
    ap.add_argument("--token-stdin", action="store_true")
    args = ap.parse_args()
    token = sys.stdin.read().strip() if args.token_stdin else os.environ["GITHUB_TOKEN"]
    now = datetime.datetime.now(datetime.timezone.utc)
    rows = collect_rows(token, page_delay=args.page_delay)
    stars = merge_slug_discussions(rows, now)
    payload = {"generated_at": now.isoformat().replace("+00:00", "Z"),
               "count": len(stars),
               "stars": dict(sorted(stars.items()))}
    with open(args.output, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)
        f.write("\n")
    print(f"wrote {args.output}: {len(stars)} skills, "
          f"total stars {sum(v['stars'] for v in stars.values())}")


if __name__ == "__main__":
    main()
