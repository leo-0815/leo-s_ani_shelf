from __future__ import annotations

import unittest
from inspect import getsource
from datetime import date
from unittest.mock import MagicMock, patch

from app.repository import (
    _crawler_write_data,
    _sync_write_data,
    list_series,
    merge_recommendation_rows,
    resolve_purchased_date,
    search_terms,
    set_book_rating,
)


class RepositorySearchTests(unittest.TestCase):
    def test_series_query_groups_correlated_publisher_for_tidb(self) -> None:
        source = getsource(list_series)
        self.assertIn(
            "GROUP BY b.publisher_id, p.id, p.code, p.name,",
            source,
        )

    def test_purchase_date_defaults_once_and_clears_outside_collection(self) -> None:
        today = date(2026, 8, 24)
        existing = date(2026, 8, 1)
        self.assertEqual(resolve_purchased_date("purchased", None, None, today), today)
        self.assertEqual(resolve_purchased_date("purchased", None, existing, today), existing)
        self.assertEqual(
            resolve_purchased_date("purchased", date(2026, 7, 2), existing, today),
            date(2026, 7, 2),
        )
        self.assertIsNone(resolve_purchased_date("wanted", existing, existing, today))

    def test_search_terms_are_partial_and_space_separated(self) -> None:
        self.assertEqual(search_terms("  月刊少女　野崎  "), ["月刊少女", "野崎"])

    def test_search_terms_normalize_width_and_case(self) -> None:
        self.assertEqual(search_terms("ＷＩＮＤ Breaker"), ["wind", "breaker"])

    def test_recommendations_prioritize_series_and_deduplicate_books(self) -> None:
        common = {
            "id": 20,
            "title": "測試作品 2",
            "author": "作者甲",
            "release_status": "scheduled",
            "release_date": "2026-08-01",
            "volume_label": "2",
            "seed_volume_label": "1",
            "seed_title": "測試作品 1",
        }
        items = merge_recommendation_rows(
            [{**common, "recommendation_type": "same_series"}],
            [{**common, "recommendation_type": "same_author"}],
            10,
        )

        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["recommendation_types"], ["same_author", "same_series"])
        self.assertIn("同系列", items[0]["recommendation_reason"])
        self.assertGreater(items[0]["recommendation_score"], 110)

    def test_recommendations_respect_limit(self) -> None:
        rows = [
            {
                "id": book_id,
                "title": f"書 {book_id}",
                "author": "作者",
                "release_status": "available",
                "release_date": None,
                "volume_label": str(book_id),
                "seed_volume_label": "1",
                "seed_title": "種子書",
                "recommendation_type": "same_series",
            }
            for book_id in range(1, 5)
        ]
        self.assertEqual(len(merge_recommendation_rows(rows, [], 2)), 2)

    def test_followed_series_is_a_recommendation_source(self) -> None:
        followed = {
            "id": 30,
            "title": "追蹤系列新書",
            "author": "作者乙",
            "release_status": "scheduled",
            "release_date": "2026-09-01",
            "volume_label": "3",
            "seed_volume_label": None,
            "seed_title": "追蹤系列",
            "recommendation_type": "followed_series",
        }
        items = merge_recommendation_rows([], [], 10, [followed])

        self.assertEqual(items[0]["recommendation_types"], ["followed_series"])
        self.assertIn("追蹤了", items[0]["recommendation_reason"])
        self.assertGreater(items[0]["recommendation_score"], 95)

    def test_locked_manual_rating_survives_crawler_updates(self) -> None:
        existing = {
            "rating_locked": True,
            "content_rating": "restricted_18",
            "rating_raw": "管理員確認",
            "rating_source": "manual",
            "rating_confidence": 100,
        }
        incoming = {
            "content_rating": "general",
            "rating_raw": "普遍級",
            "rating_source": "publisher",
            "rating_confidence": 100,
            "title": "更新後書名",
        }
        merged = _crawler_write_data(existing, incoming)
        self.assertEqual(merged["content_rating"], "restricted_18")
        self.assertEqual(merged["rating_source"], "manual")
        self.assertEqual(merged["title"], "更新後書名")

    def test_unlocked_rating_accepts_publisher_update(self) -> None:
        incoming = {
            "content_rating": "restricted_18",
            "rating_source": "publisher",
        }
        self.assertEqual(
            _crawler_write_data({"rating_locked": False}, incoming),
            incoming,
        )

    def test_sync_merge_does_not_erase_richer_existing_metadata(self) -> None:
        existing = {
            "rating_locked": False,
            "author": "Known author",
            "isbn": "9780000000000",
            "release_date": "2026-07-01",
            "release_status": "available",
            "content_rating": "guidance_15",
            "rating_confidence": 100,
        }
        incoming = {
            "author": None,
            "isbn": None,
            "release_date": None,
            "release_status": "unknown",
            "content_rating": "unknown",
            "rating_confidence": 0,
        }
        merged = _sync_write_data(existing, incoming)
        self.assertEqual(merged["author"], "Known author")
        self.assertEqual(merged["isbn"], "9780000000000")
        self.assertEqual(merged["release_status"], "available")
        self.assertEqual(merged["content_rating"], "guidance_15")

    def test_manual_rating_emits_catalog_change(self) -> None:
        connection = MagicMock()
        cursor = connection.cursor.return_value.__enter__.return_value
        cursor.fetchone.return_value = {
            "id": 8,
            "source_hash": "a" * 64,
            "content_rating": "unknown",
            "rating_raw": None,
            "rating_source": "unknown",
            "rating_confidence": 0,
            "rating_locked": False,
        }
        manager = MagicMock()
        manager.__enter__.return_value = connection
        with patch("app.repository.transaction", return_value=manager):
            changed = set_book_rating(
                8,
                "restricted_18",
                raw_label="管理員確認",
            )

        self.assertTrue(changed)
        statements = [call.args[0] for call in cursor.execute.call_args_list]
        self.assertTrue(any("UPDATE books SET content_rating" in sql for sql in statements))
        self.assertTrue(any("INSERT INTO catalog_changes" in sql for sql in statements))

    def test_manual_rating_rejects_unknown_values(self) -> None:
        with self.assertRaises(ValueError):
            set_book_rating(8, "adult")

    def test_rebuild_book_metadata_updates_hash_changes_and_followed_series_in_one_tx(self) -> None:
        from contextlib import contextmanager
        from datetime import datetime
        from app.models import BookRecord, SYNC_HASH_VERSION, catalog_sync_hash
        from app.repository import rebuild_book_metadata

        row = BookRecord(
            publisher_code="tongli",
            source_key="IC0001",
            title="航海王 (100)",
            media_type="manga",
            source_url="https://www.tongli.com.tw/BooksDetail.aspx?BD=IC0001",
            release_date=date(2026, 8, 1),
            release_precision="day",
        ).prepared()
        expected_hash = row["source_hash"]
        expected_sync_hash = catalog_sync_hash(row)
        stale_row = {
            **row,
            "id": 10,
            "publisher_id": 4,
            "series_title": "航海王",
            "series_key": "航海王",
            "source_hash": "0" * 64,
        }
        follow_row = {
            "user_id": 7,
            "publisher_id": 4,
            "publisher_code": "tongli",
            "series_title": "航海王",
            "normalized_series": "航海王",
            "follow_scope": "all",
            "media_type": "manga",
            "created_at": datetime(2026, 1, 1, 0, 0, 0),
        }

        cursor = MagicMock()
        cursor.fetchall.side_effect = [
            [],
            [stale_row],
            [follow_row],
            [],
            [{"matched_key": "航海王"}],
            [],
        ]
        connection = MagicMock()
        connection.cursor.return_value.__enter__.return_value = cursor
        tx_calls = 0

        @contextmanager
        def fake_tx():
            nonlocal tx_calls
            tx_calls += 1
            yield connection

        with patch("app.repository.transaction", fake_tx):
            count = rebuild_book_metadata()

        self.assertEqual(count, 1)
        self.assertEqual(tx_calls, 1)
        self.assertEqual(SYNC_HASH_VERSION, 1)
        self.assertEqual(catalog_sync_hash({**stale_row, "series_title": "ONE PIECE～航海王～"}), expected_sync_hash)
        cursor.executemany.assert_called_once()
        update_sql, update_rows = cursor.executemany.call_args.args
        self.assertIn("source_hash = %s", update_sql)
        self.assertEqual(update_rows[0][0], "ONE PIECE～航海王～")
        self.assertEqual(update_rows[0][1], "onepiece航海王")
        self.assertEqual(update_rows[0][4], expected_hash)
        executed_sqls = [call.args[0] for call in cursor.execute.call_args_list]
        self.assertTrue(any("INSERT INTO catalog_changes" in sql for sql in executed_sqls))
        self.assertTrue(any("INSERT INTO followed_series" in sql for sql in executed_sqls))
        self.assertTrue(any("DELETE FROM followed_series" in sql for sql in executed_sqls))

    def test_rebuild_book_metadata_propagates_failure_to_rollback_transaction(self) -> None:
        from contextlib import contextmanager
        from app.models import BookRecord
        from app.repository import rebuild_book_metadata

        row = BookRecord(
            publisher_code="tongli",
            source_key="IC0002",
            title="航海王 (101)",
            media_type="manga",
            source_url="https://www.tongli.com.tw/BooksDetail.aspx?BD=IC0002",
        ).prepared()
        stale_row = {
            **row,
            "id": 11,
            "publisher_id": 4,
            "series_title": "航海王",
            "series_key": "航海王",
            "source_hash": "0" * 64,
        }
        cursor = MagicMock()
        cursor.fetchall.side_effect = [[], [stale_row]]
        connection = MagicMock()
        connection.cursor.return_value.__enter__.return_value = cursor
        rolled_back = False

        @contextmanager
        def fake_tx():
            nonlocal rolled_back
            try:
                yield connection
            except Exception:
                rolled_back = True
                raise

        with patch("app.repository.transaction", fake_tx), \
             patch("app.repository._migrate_followed_series_in_tx", side_effect=RuntimeError("boom")):
            with self.assertRaisesRegex(RuntimeError, "boom"):
                rebuild_book_metadata()

        self.assertTrue(rolled_back)

    def test_rebuild_book_metadata_preserves_valid_stable_follow_and_ambiguous_or_unmatched_follows(self) -> None:
        from contextlib import contextmanager
        from datetime import datetime
        from app.models import BookRecord, book_content_hash
        from app.repository import rebuild_book_metadata

        stable_prepared = BookRecord(
            publisher_code="kadokawa",
            source_key="K-STABLE-1",
            title="Old Title (1)",
            series_title="Old Title",
            media_type="novel",
            source_url="https://www.kadokawa.com.tw/products/K-STABLE-1",
        ).prepared()
        stable_row = {
            **stable_prepared,
            "id": 21,
            "publisher_id": 3,
            "series_key": "stable",
            "source_hash": book_content_hash({**stable_prepared, "series_key": "stable"}),
        }
        split_a = {
            **BookRecord(
                publisher_code="kadokawa",
                source_key="K-SPLIT-A",
                title="系列甲 (1)",
                series_title="系列甲",
                media_type="novel",
                source_url="https://www.kadokawa.com.tw/products/K-SPLIT-A",
            ).prepared(),
            "id": 22,
            "publisher_id": 3,
            "series_key": "shared_old",
            "source_hash": "a" * 64,
        }
        split_b = {
            **BookRecord(
                publisher_code="kadokawa",
                source_key="K-SPLIT-B",
                title="系列乙 (1)",
                series_title="系列乙",
                media_type="novel",
                source_url="https://www.kadokawa.com.tw/products/K-SPLIT-B",
            ).prepared(),
            "id": 23,
            "publisher_id": 3,
            "series_key": "shared_old",
            "source_hash": "b" * 64,
        }
        follows = [
            {
                "user_id": 9,
                "publisher_id": 3,
                "series_title": "New Display Title",
                "normalized_series": "stable",
                "follow_scope": "future",
                "media_type": "novel",
                "created_at": datetime(2026, 3, 1, 0, 0, 0),
            },
            {
                "user_id": 9,
                "publisher_id": 3,
                "series_title": "系列甲",
                "normalized_series": "shared_old",
                "follow_scope": "all",
                "media_type": "novel",
                "created_at": datetime(2026, 3, 2, 0, 0, 0),
            },
            {
                "user_id": 9,
                "publisher_id": 3,
                "series_title": "已下架系列",
                "normalized_series": "unmatched_old",
                "follow_scope": "future",
                "media_type": "novel",
                "created_at": datetime(2026, 3, 3, 0, 0, 0),
            },
        ]

        cursor = MagicMock()
        cursor.fetchall.side_effect = [
            [
                {
                    "publisher_id": 3,
                    "alias_key": "oldtitle",
                    "canonical_title": "New Display Title",
                    "canonical_key": "stable",
                }
            ],
            [stable_row, split_a, split_b],
            follows,
            [],
            [{"matched_key": "shared_old"}],
            [],
            [],
        ]
        cursor.fetchone.return_value = {"all_equal": 0}
        connection = MagicMock()
        connection.cursor.return_value.__enter__.return_value = cursor

        @contextmanager
        def fake_tx():
            yield connection

        with patch("app.repository.transaction", fake_tx):
            count = rebuild_book_metadata()

        self.assertEqual(count, 3)
        executed_sqls = [call.args[0] for call in cursor.execute.call_args_list]
        self.assertFalse(any("INSERT INTO followed_series" in sql for sql in executed_sqls))
        self.assertFalse(any("DELETE FROM followed_series" in sql for sql in executed_sqls))
        self.assertFalse(any("UPDATE followed_series" in sql for sql in executed_sqls))


if __name__ == "__main__":
    unittest.main()
