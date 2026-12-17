#!/usr/bin/env python3
"""Unit tests for count_stars.py and sync_discussions.py helpers.

No network: run with `python3 -m unittest test_stars -v`.
"""
import datetime
import unittest

import count_stars
import sync_discussions

NOW = datetime.datetime(2026, 12, 14, tzinfo=datetime.timezone.utc)


def user(dbid, created):
    return {"databaseId": dbid, "createdAt": created}


class EligibleCountTest(unittest.TestCase):
    def test_counts_only_accounts_at_least_30_days_old(self):
        users = [
            user(1, "2026-01-01T00:00:00Z"),   # old enough
            user(2, "2026-12-01T00:00:00Z"),   # 13 days: too new
            user(3, "2026-11-14T00:00:00Z"),   # exactly 30 days: counts
        ]
        self.assertEqual(count_stars.eligible_count(users, NOW), 2)

    def test_dedupes_by_database_id_and_skips_junk(self):
        users = [
            user(1, "2026-01-01T00:00:00Z"),
            user(1, "2026-01-01T00:00:00Z"),
            None,
            {},
            {"databaseId": None, "createdAt": "2026-01-01T00:00:00Z"},
        ]
        self.assertEqual(count_stars.eligible_count(users, NOW), 1)


class MergeSlugDiscussionsTest(unittest.TestCase):
    def test_single_discussion_passthrough(self):
        rows = [("alpha", 5, "u5", [user(1, "2026-01-01T00:00:00Z")])]
        stars = count_stars.merge_slug_discussions(rows, NOW)
        self.assertEqual(stars, {"alpha": {"stars": 1, "discussion": "u5", "number": 5}})

    def test_duplicates_union_reactors_lowest_number_canonical(self):
        rows = [
            ("alpha", 9, "u9", [user(2, "2026-01-01T00:00:00Z")]),
            ("alpha", 5, "u5", [user(1, "2026-01-01T00:00:00Z"),
                                user(2, "2026-01-01T00:00:00Z")]),
            ("beta", 7, "u7", []),
        ]
        stars = count_stars.merge_slug_discussions(rows, NOW)
        # user 2 reacted on both duplicates: counted once.
        self.assertEqual(stars["alpha"], {"stars": 2, "discussion": "u5", "number": 5})
        self.assertEqual(stars["beta"], {"stars": 0, "discussion": "u7", "number": 7})


class SyncHelpersTest(unittest.TestCase):
    def test_parse_existing_slugs(self):
        titles = ["star:alpha", "star: beta ", "star:", "Announcement", "star:한국어"]
        self.assertEqual(
            sync_discussions.parse_existing_slugs(titles),
            {"alpha", "beta", "한국어"},
        )

    def test_compute_missing_preserves_index_order(self):
        index = [{"slug": "b"}, {"slug": "a"}, {"slug": "c"}]
        missing = sync_discussions.compute_missing(index, {"a"})
        self.assertEqual([s["slug"] for s in missing], ["b", "c"])

    def test_discussion_body_format(self):
        body = sync_discussions.discussion_body("alpha", "Does things", "https://example.com/a/")
        self.assertEqual(
            body,
            "Does things\n\n"
            "Skill page: https://example.com/a/\n\n"
            "帖子上的 👍 相当于一星，撤回则取消，仅注册满 30 天的账号计入。\n"
            "<!-- skillpedia-star v1 slug=alpha -->",
        )

    def test_discussion_body_fallbacks(self):
        body = sync_discussions.discussion_body("my skill", "", None)
        self.assertTrue(body.startswith("(no description)\n\n"))
        self.assertIn("Skill page: https://zixwei.github.io/Skillpedia/skills/my%20skill/", body)
        long_body = sync_discussions.discussion_body("x", "y" * 5000, "u")
        self.assertEqual(len(long_body.split("\n")[0]), 4000)
        self.assertTrue(long_body.split("\n")[0].endswith("..."))

    def test_is_rate_limit_error(self):
        # Bare/permission 403 is NOT a rate limit (F2).
        self.assertFalse(sync_discussions.is_rate_limit_error(403, []))
        self.assertFalse(sync_discussions.is_rate_limit_error(
            403, [{"message": "Resource not accessible by integration"}]))
        self.assertTrue(sync_discussions.is_rate_limit_error(
            403, [], {"retry-after": "60"}))
        self.assertTrue(sync_discussions.is_rate_limit_error(
            403, [], {"x-ratelimit-remaining": "0"}))
        self.assertTrue(sync_discussions.is_rate_limit_error(
            403, [{"message": "You have exceeded a secondary rate limit"}]))
        self.assertTrue(sync_discussions.is_rate_limit_error(429, []))
        self.assertTrue(sync_discussions.is_rate_limit_error(200, [{"type": "RATE_LIMITED"}]))
        self.assertTrue(sync_discussions.is_rate_limit_error(200, [{"message": "API rate limit exceeded"}]))
        self.assertFalse(sync_discussions.is_rate_limit_error(200, [{"message": "not found"}]))
        self.assertFalse(sync_discussions.is_rate_limit_error(500, []))




class FakeClient:
    """Scripted GraphQL client: each request pops one response tuple."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def request(self, query, variables=None):
        self.calls.append((query, variables))
        return self.responses.pop(0)


def listing_page(titles, has_next=False, cursor=None, remaining=4999):
    return ({
        "rateLimit": {"limit": 5000, "cost": 1, "remaining": remaining,
                      "resetAt": "2026-12-17T13:00:00Z"},
        "repository": {
            "id": "R_1",
            "discussionCategories": {"nodes": [{"id": "DIC_1", "slug": "stars"}]},
            "discussions": {
                "totalCount": len(titles),
                "pageInfo": {"hasNextPage": has_next, "endCursor": cursor},
                "nodes": [{"number": i + 1, "title": t}
                          for i, t in enumerate(titles)],
            },
        },
    }, [], 200, {})


def created_ok(number=99):
    # Mutation responses carry no rateLimit field in production.
    return ({
        "createDiscussion": {"discussion": {
            "number": number,
            "url": f"https://github.com/zixwei/skillpedia-stars/discussions/{number}",
        }},
    }, [], 200, {})


class BackfillPacingTest(unittest.TestCase):
    def test_clamp_pacing_hard_caps(self):
        self.assertEqual(sync_discussions.clamp_pacing(200, 2.0), (200, 2.0, []))
        max_create, delay, notes = sync_discussions.clamp_pacing(20000, 0)
        self.assertEqual(max_create, sync_discussions.HARD_MAX_CREATE)
        self.assertEqual(delay, sync_discussions.MIN_DELAY)
        self.assertEqual(len(notes), 2)
        self.assertEqual(sync_discussions.clamp_pacing(-5, 2.0)[0], 0)

    def test_dedupe_index_first_wins(self):
        index = [{"slug": "a", "description": "1"}, {"slug": "b"},
                 {"slug": "a", "description": "2"}]
        skills, dups = sync_discussions.dedupe_index(index)
        self.assertEqual([s["slug"] for s in skills], ["a", "b"])
        self.assertEqual(skills[0]["description"], "1")
        self.assertEqual(dups, 1)

    def test_parse_retry_after(self):
        self.assertEqual(sync_discussions.parse_retry_after({"retry-after": "30"}), 30)
        self.assertIsNone(sync_discussions.parse_retry_after({}))
        self.assertIsNone(sync_discussions.parse_retry_after({"retry-after": "junk"}))
        now = datetime.datetime(2026, 12, 17, 12, 0, 0,
                                tzinfo=datetime.timezone.utc)
        self.assertEqual(
            sync_discussions.parse_retry_after(
                {"retry-after": "Thu, 17 Dec 2026 12:01:00 GMT"}, now=now), 60)

    def test_backoff_delay_exponential_capped(self):
        self.assertEqual(sync_discussions.backoff_delay(0), 5.0)
        self.assertEqual(sync_discussions.backoff_delay(1), 10.0)
        self.assertEqual(sync_discussions.backoff_delay(10), 60.0)


class BackfillListingTest(unittest.TestCase):
    def test_listing_retries_transient_then_succeeds(self):
        client = FakeClient([
            (None, [{"message": "boom"}], 502, {}),
            listing_page(["star:a", "star:a", "other"]),
        ])
        sleeps = []
        repo_id, cat_id, existing, meta = sync_discussions.list_existing(
            client, sleep=sleeps.append)
        self.assertEqual((repo_id, cat_id), ("R_1", "DIC_1"))
        self.assertEqual(existing, {"a"})
        self.assertEqual(meta["duplicate_titles"], 1)
        self.assertEqual(len(sleeps), 1)

    def test_listing_rate_limit_long_retry_after_creates_nothing(self):
        client = FakeClient([
            (None, [{"type": "RATE_LIMITED"}], 403, {"retry-after": "3600"}),
        ])
        with self.assertRaises(SystemExit) as cm:
            sync_discussions.list_existing(client, sleep=lambda s: None)
        self.assertEqual(cm.exception.code, 0)

    def test_listing_rate_limit_short_retry_after_waits(self):
        client = FakeClient([
            (None, [{"type": "RATE_LIMITED"}], 429, {"retry-after": "7"}),
            listing_page(["star:b"]),
        ])
        sleeps = []
        _, _, existing, _ = sync_discussions.list_existing(
            client, sleep=sleeps.append)
        self.assertEqual(existing, {"b"})
        self.assertEqual(sleeps, [7])


class BackfillCreateTest(unittest.TestCase):
    def missing(self, *slugs):
        return [{"slug": s, "description": "d", "url": None} for s in slugs]

    def test_create_batch_and_progress_callback(self):
        client = FakeClient([created_ok(1), created_ok(2)])
        progress = []
        created, status, _ = sync_discussions.create_missing(
            client, "R_1", "DIC_1", self.missing("a", "b", "c"),
            max_create=2, delay=0, sleep=lambda s: None,
            on_progress=lambda c, slug, rl: progress.append((len(c), slug)))
        self.assertEqual(status, "complete")
        self.assertEqual([s for s, _ in created], ["a", "b"])
        self.assertEqual(progress, [(1, "a"), (2, "b")])

    def test_create_rate_limit_short_wait_then_success(self):
        client = FakeClient([
            (None, [{"type": "RATE_LIMITED"}], 403, {"retry-after": "3"}),
            created_ok(1),
        ])
        sleeps = []
        created, status, _ = sync_discussions.create_missing(
            client, "R_1", "DIC_1", self.missing("a"),
            max_create=1, delay=0, sleep=sleeps.append)
        self.assertEqual(status, "complete")
        self.assertEqual(len(created), 1)
        self.assertEqual(sleeps, [3])

    def test_create_rate_limit_long_wait_stops_partial(self):
        client = FakeClient([
            created_ok(1),
            (None, [{"type": "RATE_LIMITED"}], 403, {"retry-after": "3600"}),
        ])
        created, status, _ = sync_discussions.create_missing(
            client, "R_1", "DIC_1", self.missing("a", "b"),
            max_create=2, delay=0, sleep=lambda s: None)
        self.assertEqual(status, "rate_limited")
        self.assertEqual([s for s, _ in created], ["a"])

    def test_create_ambiguous_failure_never_retried(self):
        client = FakeClient([
            (None, [{"message": "network error: reset"}], 0, {}),
            created_ok(1),  # must stay unused
        ])
        created, status, _ = sync_discussions.create_missing(
            client, "R_1", "DIC_1", self.missing("a"),
            max_create=1, delay=0, sleep=lambda s: None)
        self.assertEqual(status, "ambiguous_error")
        self.assertEqual(created, [])
        self.assertEqual(len(client.calls), 1)

    def test_create_stops_at_rate_reserve(self):
        client = FakeClient([created_ok(1)])
        created, status, _ = sync_discussions.create_missing(
            client, "R_1", "DIC_1", self.missing("a"),
            max_create=1, delay=0, sleep=lambda s: None,
            rate_reserve=300,
            rate_limit={"remaining": 299, "resetAt": "2026-12-17T13:00:00Z"})
        self.assertEqual(status, "rate_limited")
        self.assertEqual(created, [])
        self.assertEqual(client.calls, [])


class ProgressFileTest(unittest.TestCase):
    def test_write_progress_atomic_roundtrip(self):
        import json
        import os
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "progress.json")
            sync_discussions.write_progress(path, {"status": "batch_complete",
                                                   "created_this_run": 200})
            with open(path, encoding="utf-8") as f:
                self.assertEqual(json.load(f)["created_this_run"], 200)
            self.assertFalse(os.path.exists(path + ".tmp"))



class CountBackoffTest(unittest.TestCase):
    def test_retry_wait_policy(self):
        self.assertEqual(count_stars.retry_wait(403, {"retry-after": "45"}, 0), 45)
        self.assertEqual(count_stars.retry_wait(429, {"retry-after": "9999"}, 0),
                         count_stars.MAX_RETRY_WAIT)
        wait = count_stars.retry_wait(403, {}, 0)
        self.assertTrue(15 <= wait <= 17)
        self.assertIsNone(count_stars.retry_wait(404, {}, 0))
        self.assertIsNone(count_stars.retry_wait(403, {}, len(count_stars.RETRY_WAITS)))

    def test_collect_rows_fetches_reactors_only_when_present(self):
        pages = [
            {"rateLimit": {"remaining": 4999}, "repository": {"discussions": {
                "pageInfo": {"hasNextPage": True, "endCursor": "c1"},
                "nodes": [
                    {"id": "D1", "number": 1, "title": "star:a", "url": "u1",
                     "reactions": {"totalCount": 0}},
                    {"id": "D2", "number": 2, "title": "star:b", "url": "u2",
                     "reactions": {"totalCount": 2}},
                    {"id": "D3", "number": 3, "title": "Announcement", "url": "u3",
                     "reactions": {"totalCount": 5}},
                ]}}},
            {"rateLimit": {"remaining": 4998}, "repository": {"discussions": {
                "pageInfo": {"hasNextPage": False, "endCursor": None},
                "nodes": [
                    {"id": "D4", "number": 4, "title": "star:c", "url": "u4",
                     "reactions": {"totalCount": 0}},
                ]}}},
        ]
        reactor_calls = []
        orig_gql, orig_fetch = count_stars.gql, count_stars.fetch_reactors
        count_stars.gql = lambda token, q, v, sleep=None: pages.pop(0)
        count_stars.fetch_reactors = lambda token, did, sleep=None, page_delay=0: (
            reactor_calls.append(did) or [{"databaseId": 1,
                                           "createdAt": "2026-01-01T00:00:00Z"}])
        try:
            rows = count_stars.collect_rows("tok", sleep=lambda s: None,
                                            page_delay=0)
        finally:
            count_stars.gql, count_stars.fetch_reactors = orig_gql, orig_fetch
        self.assertEqual(reactor_calls, ["D2"])
        self.assertEqual([(r[0], len(r[3])) for r in rows],
                         [("a", 0), ("b", 1), ("c", 0)])


class ListingNoRetryAfterTest(unittest.TestCase):
    def test_secondary_limit_without_header_waits_60(self):
        client = FakeClient([
            (None, [{"message": "You have exceeded a secondary rate limit"}], 403, {}),
            listing_page(["star:a"]),
        ])
        sleeps = []
        _, _, existing, _ = sync_discussions.list_existing(
            client, sleep=sleeps.append, page_delay=0)
        self.assertEqual(existing, {"a"})
        self.assertEqual(sleeps, [60])


class MutationShapeTest(unittest.TestCase):
    def test_create_mutation_has_no_ratelimit_field(self):
        # rateLimit exists on Query, not Mutation; including it made
        # every create fail validation (caught by the 1-slug dispatch).
        self.assertNotIn("rateLimit", sync_discussions.CREATE_MUTATION)
        self.assertIn("rateLimit", sync_discussions.INITIAL_QUERY)


class FailFixRegressionTest(unittest.TestCase):
    def missing(self, *slugs):
        return [{"slug": s, "description": "d", "url": None} for s in slugs]

    def test_f1_validation_error_mid_batch_continues(self):
        client = FakeClient([
            (None, [{"message": "Title is too long"}], 200, {}),
            created_ok(1), created_ok(2)])
        failures = []
        created, status, _ = sync_discussions.create_missing(
            client, "R_1", "DIC_1", self.missing("bad", "good1", "good2"),
            max_create=3, delay=0, sleep=lambda s: None, failures=failures)
        self.assertEqual([s for s, _ in created], ["good1", "good2"])
        self.assertEqual(status, "complete_with_failures")
        self.assertEqual([f["slug"] for f in failures], ["bad"])

    def test_f1_422_and_no_node_continue(self):
        client = FakeClient([
            (None, [{"message": "unprocessable"}], 422, {}),
            ({"createDiscussion": {"discussion": None}}, [], 200, {}),
            created_ok(3)])
        failures = []
        created, status, _ = sync_discussions.create_missing(
            client, "R_1", "DIC_1", self.missing("bad", "empty", "good"),
            max_create=3, delay=0, sleep=lambda s: None, failures=failures)
        self.assertEqual([s for s, _ in created], ["good"])
        self.assertEqual([f["slug"] for f in failures], ["bad", "empty"])

    def test_f2_permission_403_listing_raises_not_exit0(self):
        client = FakeClient([
            (None, [{"message": "Resource not accessible by integration"}],
             403, {})])
        with self.assertRaises(sync_discussions.PermissionDeniedError):
            sync_discussions.list_existing(client, sleep=lambda s: None)

    def test_f2_permission_403_create_stops_permission_denied(self):
        client = FakeClient([
            (None, [{"message": "Resource not accessible by integration"}],
             403, {}), created_ok(1)])
        created, status, _ = sync_discussions.create_missing(
            client, "R_1", "DIC_1", self.missing("a", "b"),
            max_create=2, delay=0, sleep=lambda s: None)
        self.assertEqual(status, "permission_denied")
        self.assertEqual(created, [])
        self.assertEqual(len(client.calls), 1)

    def test_r2_reserve_refresh_every_25(self):
        responses = [created_ok(i) for i in range(25)]
        responses.append(({"rateLimit": {"remaining": 100,
            "resetAt": "2026-12-17T13:00:00Z"}}, [], 200, {}))
        client = FakeClient(responses)
        created, status, rl = sync_discussions.create_missing(
            client, "R_1", "DIC_1",
            self.missing(*[f"s{i}" for i in range(50)]),
            max_create=50, delay=0, sleep=lambda s: None,
            rate_reserve=300, rate_limit={"remaining": 350})
        self.assertEqual(len(created), 25)
        self.assertEqual(status, "rate_limited")
        self.assertEqual(rl["remaining"], 100)

    def test_r1_count_200_rate_limited_retries(self):
        import io, json as _json
        bodies = [
            _json.dumps({"errors": [{"type": "RATE_LIMITED",
                                     "message": "API rate limit exceeded"}]}),
            _json.dumps({"data": {"ok": True}})]
        class Resp:
            status = 200
            headers = {}
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return bodies.pop(0).encode()
        orig = count_stars.urllib.request.urlopen
        count_stars.urllib.request.urlopen = lambda req, timeout=60: Resp()
        sleeps = []
        try:
            data = count_stars.gql("tok", "q", {}, sleep=sleeps.append)
        finally:
            count_stars.urllib.request.urlopen = orig
        self.assertEqual(data, {"ok": True})
        self.assertEqual(len(sleeps), 1)


if __name__ == "__main__":
    unittest.main()
