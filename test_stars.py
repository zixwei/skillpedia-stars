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
        self.assertTrue(sync_discussions.is_rate_limit_error(403, []))
        self.assertTrue(sync_discussions.is_rate_limit_error(429, []))
        self.assertTrue(sync_discussions.is_rate_limit_error(200, [{"type": "RATE_LIMITED"}]))
        self.assertTrue(sync_discussions.is_rate_limit_error(200, [{"message": "API rate limit exceeded"}]))
        self.assertFalse(sync_discussions.is_rate_limit_error(200, [{"message": "not found"}]))
        self.assertFalse(sync_discussions.is_rate_limit_error(500, []))


if __name__ == "__main__":
    unittest.main()
