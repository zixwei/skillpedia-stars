#!/usr/bin/env python3
"""Ensure every Skillpedia skill has a star discussion.

A star is a 👍 reaction on a discussion titled `star:<slug>` in this
repo; count_stars.py turns those reactions into stars.json. This sync
keeps the discussion set complete without manual expansion work:

  1. read the published skill list (Skillpedia api/index.json, built
     from the same skill-dir rule as the site pages);
  2. list existing `star:<slug>` discussions;
  3. create the missing ones, throttled (--max-create per run,
     --delay seconds apart), so a new skill ingested into Skillpedia
     gets its discussion — and therefore enters counting — on the next
     scheduled run.

Safety properties:
  - Idempotent: existing titles are never recreated.
  - Never creates from a partial listing: if discussion pagination
    cannot complete, the run creates nothing and exits 0 (the next
    scheduled run retries), so a rate-limited listing cannot produce
    duplicates.
  - Rate limits (HTTP 403/429 or GraphQL RATE_LIMITED) stop creation
    and exit 0 with partial progress; other errors exit 1.

Discussion title/body format mirrors the pilot discussions and
site/src/lib/star.mjs in zixwei/Skillpedia; keep the two in sync.
Token comes from GITHUB_TOKEN env (Actions) or stdin with
--token-stdin. --dry-run prints the plan without creating anything;
--only-slug restricts the run to one skill (acceptance tests).
"""
import argparse
import json
import os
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

INITIAL_QUERY = """
query($cursor: String) {
  repository(owner: "zixwei", name: "skillpedia-stars") {
    id
    discussionCategories(first: 20) { nodes { id slug } }
    discussions(first: 100, after: $cursor) {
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


def compute_missing(index_skills, existing_slugs):
    return [s for s in index_skills if s["slug"] not in existing_slugs]


def is_rate_limit_error(http_status, gql_errors):
    if http_status in (403, 429):
        return True
    for err in gql_errors or []:
        if isinstance(err, dict):
            if err.get("type") == "RATE_LIMITED":
                return True
            if "rate limit" in (err.get("message") or "").lower():
                return True
    return False


class GraphQLClient:
    """Returns (data, gql_errors, http_status); never raises for HTTP."""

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
                return body.get("data"), body.get("errors") or [], resp.status
        except urllib.error.HTTPError as e:
            try:
                gql_errors = json.loads(e.read().decode(errors="replace")).get("errors") or []
            except (ValueError, AttributeError):
                gql_errors = []
            return None, gql_errors, e.code
        except urllib.error.URLError as e:
            return None, [{"message": f"network error: {e.reason}"}], 0


def fetch_index_skills(args):
    if args.index_file:
        with open(args.index_file, encoding="utf-8") as f:
            data = json.load(f)
    else:
        req = urllib.request.Request(args.index_url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            data = json.loads(resp.read().decode())
    return data["skills"]


def list_existing(client):
    """Return (repo_id, stars_category_id, existing_slugs) or raise
    SystemExit(0) on rate limit / SystemExit(1) on other errors. The
    listing must be complete before anything is created."""
    repo_id = category_id = None
    existing = set()
    cursor = None
    while True:
        data, errors, status = client.request(INITIAL_QUERY, {"cursor": cursor})
        if errors:
            if is_rate_limit_error(status, errors):
                print("listing rate-limited; creating nothing this run")
                raise SystemExit(0)
            print(f"listing error: {errors}", file=sys.stderr)
            raise SystemExit(1)
        repo = (data or {}).get("repository")
        if not repo:
            print("unexpected listing response: no repository", file=sys.stderr)
            raise SystemExit(1)
        repo_id = repo["id"]
        for cat in repo["discussionCategories"]["nodes"]:
            if cat["slug"] == "stars":
                category_id = cat["id"]
        conn = repo["discussions"]
        existing.update(parse_existing_slugs([n["title"] for n in conn["nodes"]]))
        if not conn["pageInfo"]["hasNextPage"]:
            break
        cursor = conn["pageInfo"]["endCursor"]
    if not category_id:
        print("stars discussion category not found", file=sys.stderr)
        raise SystemExit(1)
    return repo_id, category_id, existing


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--index-url", default=DEFAULT_INDEX_URL)
    ap.add_argument("--index-file", help="read the skill index from a local file")
    ap.add_argument("--only-slug", help="restrict the run to this slug")
    ap.add_argument("--max-create", type=int, default=500)
    ap.add_argument("--delay", type=float, default=1.0)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--token-stdin", action="store_true")
    args = ap.parse_args()

    token = sys.stdin.read().strip() if args.token_stdin else os.environ.get("GITHUB_TOKEN", "")
    if not token and not args.dry_run:
        print("no token: set GITHUB_TOKEN or pass --token-stdin", file=sys.stderr)
        return 1

    try:
        index_skills = fetch_index_skills(args)
    except Exception as e:  # index fetch is a hard prerequisite
        print(f"cannot fetch skill index: {e}", file=sys.stderr)
        return 1
    print(f"index skills {len(index_skills)}")

    if args.only_slug:
        index_skills = [s for s in index_skills if s["slug"] == args.only_slug]
        if not index_skills:
            print(f"slug {args.only_slug!r} not in index", file=sys.stderr)
            return 2

    if args.dry_run and not token:
        # Offline plan: without a token we cannot list discussions, so
        # report the full index as the upper bound.
        print(f"dry-run (no token): would check {len(index_skills)} skills against discussions")
        return 0

    client = GraphQLClient(token)
    repo_id, category_id, existing = list_existing(client)
    print(f"existing star discussions {len(existing)}")

    missing = compute_missing(index_skills, existing)
    print(f"missing {len(missing)}")

    if args.dry_run:
        for skill in missing[: args.max_create]:
            print(f"would create {discussion_title(skill['slug'])}")
        print(f"would create {min(len(missing), args.max_create)} of {len(missing)} missing")
        return 0

    created = []
    for skill in missing[: args.max_create]:
        slug = skill["slug"]
        variables = {"input": {
            "repositoryId": repo_id,
            "categoryId": category_id,
            "title": discussion_title(slug),
            "body": discussion_body(slug, skill.get("description"), skill.get("url")),
        }}
        data, errors, status = client.request(CREATE_MUTATION, variables)
        if errors:
            if is_rate_limit_error(status, errors):
                print(f"rate-limited while creating {slug}; stopping with partial progress")
                break
            print(f"create failed for {slug}: {errors}", file=sys.stderr)
            return 1
        disc = ((data or {}).get("createDiscussion") or {}).get("discussion")
        if not disc:
            print(f"unexpected create response for {slug}", file=sys.stderr)
            return 1
        created.append((slug, disc["url"]))
        if len(created) < min(len(missing), args.max_create) and args.delay > 0:
            time.sleep(args.delay)

    print(f"created {len(created)}")
    for slug, url in created[:10]:
        print(f"  {slug} -> {url}")
    print(f"remaining {len(missing) - len(created)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
