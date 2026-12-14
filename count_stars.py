#!/usr/bin/env python3
"""Count Skillpedia stars from GitHub Discussions thumbs-up reactions.

Reads discussions titled star:<slug> in zixwei/skillpedia-stars via the
GitHub GraphQL API and writes stars.json: slug -> {stars, discussion}.
A reaction counts only if the account is at least 30 days old
(Cue counting rule); accounts are deduplicated by databaseId.
Token comes from GITHUB_TOKEN env (Actions) or stdin with --token-stdin.
"""
import argparse, datetime, json, os, sys, urllib.request

API = "https://api.github.com/graphql"
QUERY = """
query($cursor: String) {
  repository(owner: "zixwei", name: "skillpedia-stars") {
    discussions(first: 100, after: $cursor) {
      pageInfo { hasNextPage endCursor }
      nodes {
        id number title url
        reactions(first: 100, content: THUMBS_UP) {
          totalCount
          pageInfo { hasNextPage endCursor }
          nodes { user { databaseId createdAt } }
        }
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

def gql(token, query, variables):
    req = urllib.request.Request(API, data=json.dumps(
        {"query": query, "variables": variables}).encode(),
        headers={"Authorization": f"Bearer {token}",
                 "Content-Type": "application/json",
                 "User-Agent": "skillpedia-stars-counter"})
    with urllib.request.urlopen(req, timeout=60) as r:
        out = json.load(r)
    if out.get("errors"):
        raise RuntimeError(f"GraphQL errors: {out['errors']}")
    return out["data"]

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

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--output", default="stars.json")
    ap.add_argument("--token-stdin", action="store_true")
    args = ap.parse_args()
    token = sys.stdin.read().strip() if args.token_stdin else os.environ["GITHUB_TOKEN"]
    now = datetime.datetime.now(datetime.timezone.utc)
    rows, cursor = [], None
    while True:
        data = gql(token, QUERY, {"cursor": cursor})
        conn = data["repository"]["discussions"]
        for d in conn["nodes"]:
            title = d["title"]
            if not title.startswith("star:"):
                continue
            slug = title[5:].strip()
            users = [n["user"] for n in d["reactions"]["nodes"]]
            page = d["reactions"]["pageInfo"]
            # reaction pagination beyond 100 handled via discussion node id
            while page["hasNextPage"]:
                more = gql(token, REACT_QUERY,
                           {"id": d.get("id"), "cursor": page["endCursor"]})
                rc = more["node"]["reactions"]
                users += [n["user"] for n in rc["nodes"]]
                page = rc["pageInfo"]
            rows.append((slug, d["number"], d["url"], users))
        if not conn["pageInfo"]["hasNextPage"]:
            break
        cursor = conn["pageInfo"]["endCursor"]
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
