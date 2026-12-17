#!/usr/bin/env python3
"""Ensure every Skillpedia skill has a star discussion (resumable backfill).

A star is a thumbs-up reaction on a discussion titled `star:<slug>` in
this repo; count_stars.py turns those reactions into stars.json. This
sync keeps the discussion set complete without manual expansion work:

  1. read the published skill list (Skillpedia api/index.json, built
     from the same skill-dir rule as the site pages);
  2. list existing `star:<slug>` discussions (complete listing or
     nothing is created);
  3. create the missing ones in one bounded batch, so a new skill
     ingested into Skillpedia gets its discussion - and therefore
     enters counting - on the next scheduled run.

Backfill pacing (full library is ~20k skills; see README "Backfill
plan"): the scheduled workflow runs hourly with --max-create 200 and
--delay 2 (30 creations/minute, 200/hour). That stays well under
GitHub's secondary rate limits for content creation (about
80/minute and 500/hour) even when the count-stars fallback batch
(50, every 6 h) lands in the same hour, and finishes a ~16k backlog
in roughly 3-4 days. Hard caps below keep a manual dispatch from
bursting past those limits: --max-create is clamped to 400 and
--delay to at least 1.5 s.

Safety properties:
  - Idempotent / resumable: existing titles are never recreated, so
    any interrupted run is resumed by simply running again; the next
    complete listing skips everything already created. There is no
    cursor to corrupt - GitHub itself is the checkpoint.
  - Never creates from a partial listing: if discussion pagination
    cannot complete, the run creates nothing, so a rate-limited
    listing cannot produce duplicates.
  - Rate limits are checked, not just reacted to: listing responses
    carry rateLimit {cost, remaining, resetAt} (the field does not
    exist on Mutation); creation does not start when remaining
    points fall below --rate-reserve, and re-checks the reserve
    against a fresh rateLimit query every 25 creations (mutation
    responses carry no rateLimit field). A 403 counts as a rate
    limit only with rate-limit markers (Retry-After,
    x-ratelimit-remaining: 0, RATE_LIMITED, or a rate-limit
    message); a permission 403 stops as permission_denied with a
    non-zero exit instead of a silent green rate_limited. HTTP
    429 or GraphQL RATE_LIMITED honours
    Retry-After when it is short (<= --max-rate-wait, bounded
    retries), otherwise stops the batch with partial progress and
    exit 0; the next scheduled run resumes.
  - Definitive per-item create failures (validation errors, 422,
    no discussion node) are recorded in the progress failures list
    and the batch continues; the slug stays missing and is retried
    next run without blocking later slugs.
  - Ambiguous create failures (network error / HTTP 5xx, where the
    discussion may or may not have been created) are never retried
    in-process: the batch stops and the next run's listing decides.
    Read-only listing pages do retry transient failures with
    exponential backoff.
  - Progress is observable: --progress-file writes a JSON checkpoint
    atomically after every creation (totals, created, remaining,
    last slug, rate-limit state, status); the workflow uploads it as
    an artifact and prints it to the run summary.

Discussion title/body format mirrors the pilot discussions and
site/src/lib/star.mjs in zixwei/Skillpedia; keep the two in sync.
Token comes from GITHUB_TOKEN env (Actions) or stdin with
--token-stdin. --dry-run prints the plan without creating anything;
--only-slug restricts the run to one skill (acceptance tests).
"""
import argparse
import datetime
import email.utils
import json
import os
import random
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

API = "https://api.github.com/graphql"
OWNER = "zixwei"
REPO = "skillpedia-stars"
DEFAULT_INDEX_URL = "https://zixwei.github.io/Skillpedia/api/index.json"
SKILL_URL_TEMPLATE = "https://zixwei.github.io/Skillpedia/skills/{slug}/"
USER_AGENT = "skillpedia-stars-sync"
TIMEOUT = 60

HARD_MAX_CREATE = 400
MIN_DELAY = 1.5
DEFAULT_MAX_CREATE = 200
DEFAULT_DELAY = 2.0
DEFAULT_RATE_RESERVE = 300
DEFAULT_MAX_RATE_WAIT = 90

INITIAL_QUERY = """
query($cursor: String) {
  rateLimit { limit cost remaining resetAt }
  repository(owner: "zixwei", name: "skillpedia-stars") {
    id
    discussionCategories(first: 20) { nodes { id slug } }
    discussions(first: 100, after: $cursor) {
      totalCount
      pageInfo { hasNextPage endCursor }
      nodes { number title }
    }
  }
}
"""

CREATE_MUTATION = """
mutation($input: CreateDiscussionInput!) {
  createDiscussion(input: $input) {
    discussion { number url }
  }
}
"""


RATE_LIMIT_QUERY = """
query { rateLimit { limit cost remaining resetAt } }
"""


class PermissionDeniedError(Exception):
    pass


def discussion_title(slug):
    return f"star:{slug}"


def discussion_body(slug, description, url):
    desc = (description or "").strip() or "(no description)"
    if len(desc) > 4000:
        desc = desc[:3997].rstrip() + "..."
    if not url:
        url = SKILL_URL_TEMPLATE.format(slug=urllib.parse.quote(slug, safe=""))
    return (
        f"{desc}\n\n"
        f"Skill page: {url}\n\n"
        "帖子上的 👍 相当于一星，撤回则取消，仅注册满 30 天的账号计入。\n"
        f"<!-- skillpedia-star v1 slug={slug} -->"
    )


def parse_existing_slugs(titles):
    slugs = set()
    for title in titles:
        if title.startswith("star:"):
            slug = title[5:].strip()
            if slug:
                slugs.add(slug)
    return slugs


def dedupe_index(index_skills):
    seen = set()
    skills = []
    duplicates = 0
    for skill in index_skills:
        slug = skill["slug"]
        if slug in seen:
            duplicates += 1
            continue
        seen.add(slug)
        skills.append(skill)
    return skills, duplicates


def compute_missing(index_skills, existing_slugs):
    return [s for s in index_skills if s["slug"] not in existing_slugs]


def clamp_pacing(max_create, delay):
    notes = []
    if max_create < 0:
        notes.append(f"max-create {max_create} clamped to 0")
        max_create = 0
    if max_create > HARD_MAX_CREATE:
        notes.append(f"max-create {max_create} clamped to {HARD_MAX_CREATE} (hard cap)")
        max_create = HARD_MAX_CREATE
    if delay < MIN_DELAY:
        notes.append(f"delay {delay} clamped to {MIN_DELAY} (minimum spacing)")
        delay = MIN_DELAY
    return max_create, delay, notes


def is_rate_limit_error(http_status, gql_errors, headers=None):
    if http_status == 429:
        return True
    headers = headers or {}
    if http_status == 403 and (
            headers.get("retry-after") is not None
            or str(headers.get("x-ratelimit-remaining", "")).strip() == "0"):
        return True
    for err in gql_errors or []:
        if isinstance(err, dict):
            if err.get("type") == "RATE_LIMITED":
                return True
            msg = (err.get("message") or "").lower()
            if "rate limit" in msg or "secondary rate" in msg:
                return True
    return False


def is_permission_error(http_status, gql_errors, headers=None):
    return http_status in (401, 403) and not is_rate_limit_error(
        http_status, gql_errors, headers)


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


def backoff_delay(attempt, base=5.0, cap=60.0, jitter=0.0):
    return min(cap, base * (2 ** attempt)) + jitter


def write_progress(path, payload):
    if not path:
        return
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1, sort_keys=True)
        f.write("\n")
    os.replace(tmp, path)


class GraphQLClient:
    """request() -> (data, gql_errors, http_status, headers)."""

    def __init__(self, token):
        self.headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
        }

    def request(self, query, variables=None):
        payload = {"query": query}
        if variables:
            payload["variables"] = variables
        req = urllib.request.Request(
            API, data=json.dumps(payload).encode(),
            headers=self.headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                body = json.loads(resp.read().decode())
                headers = {k.lower(): v for k, v in resp.headers.items()}
                return body.get("data"), body.get("errors") or [], resp.status, headers
        except urllib.error.HTTPError as e:
            try:
                body = json.loads(e.read().decode(errors="replace"))
                gql_errors = body.get("errors") or (
                    [{"message": body["message"]}] if body.get("message") else [])
            except (ValueError, AttributeError):
                gql_errors = []
            headers = {k.lower(): v for k, v in (e.headers or {}).items()}
            return None, gql_errors, e.code, headers
        except urllib.error.URLError as e:
            return None, [{"message": f"network error: {e.reason}"}], 0, {}


def fetch_index_skills(args):
    if args.index_file:
        with open(args.index_file, encoding="utf-8") as f:
            data = json.load(f)
    else:
        req = urllib.request.Request(args.index_url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            data = json.loads(resp.read().decode())
    return data["skills"]


def list_existing(client, sleep=time.sleep, max_rate_wait=DEFAULT_MAX_RATE_WAIT,
                  max_retries=3, page_delay=0.5):
    repo_id = category_id = None
    existing = set()
    star_titles = 0
    total = None
    pages = 0
    rate_limit = None
    cursor = None
    while True:
        attempt = 0
        while True:
            data, errors, status, headers = client.request(
                INITIAL_QUERY, {"cursor": cursor})
            if not errors:
                break
            retry_after = parse_retry_after(headers)
            if is_rate_limit_error(status, errors, headers):
                # Secondary limits often send no Retry-After, only
                # "wait a few minutes"; 60 s is the bounded default.
                wait = retry_after if retry_after is not None else 60
                if wait <= max_rate_wait and attempt < max_retries:
                    print(f"listing rate-limited; waiting {wait}s "
                          f"(retry {attempt + 1}/{max_retries})")
                    sleep(wait)
                    attempt += 1
                    continue
                print("listing rate-limited; creating nothing this run")
                raise SystemExit(0)
            if is_permission_error(status, errors, headers):
                print(f"listing permission denied (HTTP {status}): {errors}",
                      file=sys.stderr)
                raise PermissionDeniedError(str(errors))
            if (status == 0 or status >= 500) and attempt < max_retries:
                wait = backoff_delay(attempt, jitter=random.uniform(0, 1))
                print(f"listing transient error (HTTP {status}); "
                      f"backing off {wait:.1f}s (retry {attempt + 1}/{max_retries})")
                sleep(wait)
                attempt += 1
                continue
            print(f"listing error: {errors}", file=sys.stderr)
            raise SystemExit(1)
        if (data or {}).get("rateLimit"):
            rate_limit = data["rateLimit"]
        repo = (data or {}).get("repository")
        if not repo:
            print("unexpected listing response: no repository", file=sys.stderr)
            raise SystemExit(1)
        repo_id = repo["id"]
        for cat in repo["discussionCategories"]["nodes"]:
            if cat["slug"] == "stars":
                category_id = cat["id"]
        conn = repo["discussions"]
        total = conn.get("totalCount", total)
        titles = [n["title"] for n in conn["nodes"]]
        star_titles += sum(1 for t in titles if t.startswith("star:"))
        existing.update(parse_existing_slugs(titles))
        pages += 1
        if not conn["pageInfo"]["hasNextPage"]:
            break
        cursor = conn["pageInfo"]["endCursor"]
        if page_delay > 0:
            # Pace pagination: ~206 pages at full library, rapid
            # paging is what trips secondary rate limits.
            sleep(page_delay)
    if not category_id:
        print("stars discussion category not found", file=sys.stderr)
        raise SystemExit(1)
    meta = {
        "total_discussions": total,
        "duplicate_titles": star_titles - len(existing),
        "pages": pages,
        "rate_limit": rate_limit,
    }
    return repo_id, category_id, existing, meta


def create_missing(client, repo_id, category_id, missing, max_create, delay,
                   sleep=time.sleep, max_rate_wait=DEFAULT_MAX_RATE_WAIT,
                   rate_reserve=DEFAULT_RATE_RESERVE, rate_limit=None,
                   on_progress=None, failures=None):
    created = []
    if failures is None:
        failures = []
    batch = missing[:max_create]
    for skill in batch:
        slug = skill["slug"]
        if rate_limit and rate_limit.get("remaining") is not None \
                and rate_limit["remaining"] < rate_reserve:
            print(f"rate-limit reserve reached (remaining "
                  f"{rate_limit['remaining']} < {rate_reserve}, resets "
                  f"{rate_limit.get('resetAt')}); stopping batch")
            return created, "rate_limited", rate_limit
        variables = {"input": {
            "repositoryId": repo_id,
            "categoryId": category_id,
            "title": discussion_title(slug),
            "body": discussion_body(slug, skill.get("description"), skill.get("url")),
        }}
        rate_waits = 0
        while True:
            data, errors, status, headers = client.request(CREATE_MUTATION, variables)
            if (data or {}).get("rateLimit"):
                rate_limit = data["rateLimit"]
            if not errors:
                break
            if is_rate_limit_error(status, errors, headers):
                retry_after = parse_retry_after(headers)
                wait = retry_after if retry_after is not None else 60
                if wait <= max_rate_wait and rate_waits < 2:
                    print(f"rate-limited creating {slug}; waiting "
                          f"{wait}s (wait {rate_waits + 1}/2)")
                    sleep(wait)
                    rate_waits += 1
                    continue
                print(f"rate-limited while creating {slug}; "
                      f"stopping with partial progress")
                return created, "rate_limited", rate_limit
            if is_permission_error(status, errors, headers):
                print(f"create permission denied for {slug} "
                      f"(HTTP {status}): {errors}", file=sys.stderr)
                return created, "permission_denied", rate_limit
            if status == 0 or status >= 500:
                print(f"ambiguous create failure for {slug} (HTTP {status}): "
                      f"{errors}; not retrying, next listing decides",
                      file=sys.stderr)
                return created, "ambiguous_error", rate_limit
            # Definitive per-item failure: record and continue so one
            # bad slug cannot poison the whole backfill. It stays in
            # missing and is retried next run.
            print(f"create failed for {slug}: {errors}; "
                  f"recording failure and continuing", file=sys.stderr)
            failures.append({"slug": slug, "error": str(errors),
                             "http_status": status})
            break
        disc = ((data or {}).get("createDiscussion") or {}).get("discussion") \
            if not errors else None
        if errors:
            if on_progress:
                on_progress(created, slug, rate_limit)
            if delay > 0:
                sleep(delay)
            continue
        if not disc:
            print(f"unexpected create response for {slug}; "
                  f"recording failure and continuing", file=sys.stderr)
            failures.append({"slug": slug,
                             "error": "no discussion node in response",
                             "http_status": status})
            if on_progress:
                on_progress(created, slug, rate_limit)
            if delay > 0:
                sleep(delay)
            continue
        created.append((slug, disc["url"]))
        if on_progress:
            on_progress(created, slug, rate_limit)
        if len(created) % 25 == 0 and len(created) + len(failures) < len(batch):
            # Mutation responses carry no rateLimit; refresh it so
            # the reserve check uses current points, not listing-time.
            rdata, rerrors, rstatus, rheaders = client.request(
                RATE_LIMIT_QUERY)
            if is_permission_error(rstatus, rerrors, rheaders):
                return created, "permission_denied", rate_limit
            if is_rate_limit_error(rstatus, rerrors, rheaders):
                return created, "rate_limited", rate_limit
            if (rdata or {}).get("rateLimit"):
                rate_limit = rdata["rateLimit"]
            remaining_pts = (rate_limit or {}).get("remaining")
            print(f"progress created {len(created)}/{len(batch)} "
                  f"last {slug} rate_remaining {remaining_pts}")
        if len(created) < len(batch) and delay > 0:
            sleep(delay)
    return created, ("complete_with_failures" if failures else "complete"), rate_limit


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--index-url", default=DEFAULT_INDEX_URL)
    ap.add_argument("--index-file", help="read the skill index from a local file")
    ap.add_argument("--only-slug", help="restrict the run to this slug")
    ap.add_argument("--max-create", type=int, default=DEFAULT_MAX_CREATE)
    ap.add_argument("--delay", type=float, default=DEFAULT_DELAY)
    ap.add_argument("--rate-reserve", type=int, default=DEFAULT_RATE_RESERVE,
                    help="stop creating when GraphQL points remaining "
                         "fall below this")
    ap.add_argument("--max-rate-wait", type=int, default=DEFAULT_MAX_RATE_WAIT,
                    help="honour Retry-After only up to this many seconds")
    ap.add_argument("--listing-delay", type=float, default=0.5,
                    help="seconds between discussion listing pages")
    ap.add_argument("--progress-file",
                    help="write a JSON progress checkpoint to this path")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--token-stdin", action="store_true")
    args = ap.parse_args()

    args.max_create, args.delay, notes = clamp_pacing(args.max_create, args.delay)
    for note in notes:
        print(note)
    print(f"pacing max_create {args.max_create} delay {args.delay}s "
          f"rate_reserve {args.rate_reserve}")

    token = sys.stdin.read().strip() if args.token_stdin else os.environ.get("GITHUB_TOKEN", "")
    if not token and not args.dry_run:
        print("no token: set GITHUB_TOKEN or pass --token-stdin", file=sys.stderr)
        return 1

    started = datetime.datetime.now(datetime.timezone.utc)
    progress = {
        "status": "running",
        "started_at": started.isoformat().replace("+00:00", "Z"),
        "updated_at": None,
        "index_total": None,
        "existing_before": None,
        "missing_before": None,
        "created_this_run": 0,
        "last_slug": None,
        "remaining_after": None,
        "batches_remaining_estimate": None,
        "rate_limit": None,
        "failures": [],
        "only_slug": args.only_slug,
        "dry_run": args.dry_run,
    }

    def checkpoint(status=None, created=None, last_slug=None, rate_limit=None):
        if status:
            progress["status"] = status
        if created is not None:
            progress["created_this_run"] = len(created)
            if progress["missing_before"] is not None:
                progress["remaining_after"] = progress["missing_before"] - len(created)
                if args.max_create > 0:
                    progress["batches_remaining_estimate"] = -(
                        -progress["remaining_after"] // args.max_create)
        if last_slug:
            progress["last_slug"] = last_slug
        if rate_limit:
            progress["rate_limit"] = rate_limit
        progress["updated_at"] = datetime.datetime.now(
            datetime.timezone.utc).isoformat().replace("+00:00", "Z")
        write_progress(args.progress_file, progress)

    try:
        index_skills = fetch_index_skills(args)
    except Exception as e:
        print(f"cannot fetch skill index: {e}", file=sys.stderr)
        checkpoint(status="error")
        return 1
    index_skills, dup_slugs = dedupe_index(index_skills)
    if dup_slugs:
        print(f"index contained {dup_slugs} duplicate slugs; deduped")
    progress["index_total"] = len(index_skills)
    print(f"index skills {len(index_skills)}")

    if args.only_slug:
        index_skills = [s for s in index_skills if s["slug"] == args.only_slug]
        if not index_skills:
            print(f"slug {args.only_slug!r} not in index", file=sys.stderr)
            checkpoint(status="error")
            return 2

    if args.dry_run and not token:
        print(f"dry-run (no token): would check {len(index_skills)} skills against discussions")
        checkpoint(status="dry_run")
        return 0

    client = GraphQLClient(token)
    try:
        repo_id, category_id, existing, meta = list_existing(
            client, max_rate_wait=args.max_rate_wait,
            page_delay=args.listing_delay)
    except PermissionDeniedError:
        checkpoint(status="permission_denied")
        return 1
    except SystemExit as e:
        checkpoint(status="rate_limited" if e.code == 0 else "error")
        raise
    progress["existing_before"] = len(existing)
    print(f"existing star discussions {len(existing)} "
          f"(total discussions {meta['total_discussions']}, "
          f"duplicate titles {meta['duplicate_titles']}, "
          f"listing pages {meta['pages']}, rate_limit {meta['rate_limit']})")

    missing = compute_missing(index_skills, existing)
    progress["missing_before"] = len(missing)
    print(f"missing {len(missing)}")
    checkpoint(rate_limit=meta["rate_limit"])

    if args.dry_run:
        for skill in missing[: args.max_create]:
            print(f"would create {discussion_title(skill['slug'])}")
        print(f"would create {min(len(missing), args.max_create)} of {len(missing)} missing")
        checkpoint(status="dry_run", created=[])
        return 0

    def on_progress(created, slug, rate_limit):
        checkpoint(created=created, last_slug=slug, rate_limit=rate_limit)

    failures = progress["failures"]
    created, status, rate_limit = create_missing(
        client, repo_id, category_id, missing, args.max_create, args.delay,
        max_rate_wait=args.max_rate_wait, rate_reserve=args.rate_reserve,
        rate_limit=meta["rate_limit"], on_progress=on_progress,
        failures=failures)

    if status in ("complete", "complete_with_failures"):
        done = len(missing) <= len(created) + len(failures)
        final_status = status if done else "batch_complete"
    else:
        final_status = status
    checkpoint(status=final_status, created=created, rate_limit=rate_limit)
    print(f"created {len(created)} status {status}")
    for slug, url in created[:10]:
        print(f"  {slug} -> {url}")
    print(f"remaining {len(missing) - len(created)}")
    return 1 if status in ("error", "permission_denied", "complete_with_failures") else 0


if __name__ == "__main__":
    sys.exit(main())
