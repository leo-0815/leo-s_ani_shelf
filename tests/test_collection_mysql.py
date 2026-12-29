"""Opt-in, rollback-only MySQL smoke test using session-local temporary tables."""
import os
import unittest
from pathlib import Path
from contextlib import contextmanager, ExitStack
from datetime import date, datetime, timedelta
from unittest.mock import patch


@unittest.skipUnless(os.getenv("ANISHELF_TEST_LOCAL_MYSQL") == "1", "opt-in local MySQL test")
class CollectionMySQLTests(unittest.TestCase):
    def test_full_flow_without_changing_real_user_data(self):
        from app.config import load_dotenv, get_settings
        from app.db import connect
        from app.models import BookRecord
        from app.repository import (upsert_book, set_series_follow, set_wishlist, delete_wishlist,
                                    get_book, list_series, get_series, list_recommendations, stats)
        from app.collection import (set_owned, list_collection, save_custom, get_custom, remove_owned)
        from app.notifications import collect_email_events
        load_dotenv(Path(__file__).resolve().parents[2] / ".env")
        settings = get_settings()
        self.assertIn(settings.db_host, {"127.0.0.1", "localhost"}, "Never run this smoke test against a cloud DB")
        connection = connect(settings)

        @contextmanager
        def local_transaction():
            yield connection

        try:
            with connection.cursor() as cursor:
                for table in (
                    "books",
                    "book_source_aliases",
                    "collection_items",
                    "catalog_changes",
                    "release_history",
                    "recommendation_dismissals",
                    "wishlist_items",
                    "followed_series",
                ):
                    cursor.execute(f"CREATE TEMPORARY TABLE _smoke_{table} LIKE {table}")
                    cursor.execute(f"ALTER TABLE _smoke_{table} RENAME TO {table}")
                for table, pk_cols in (
                    ("wishlist_items", "user_id,book_id"),
                    ("recommendation_dismissals", "user_id,book_id"),
                    ("followed_series", "user_id,publisher_id,normalized_series,media_type"),
                ):
                    cursor.execute(f"SHOW COLUMNS FROM {table} LIKE 'user_id'")
                    if not cursor.fetchone():
                        cursor.execute(f"ALTER TABLE {table} ADD COLUMN user_id BIGINT UNSIGNED NOT NULL DEFAULT 0")
                        cursor.execute(f"ALTER TABLE {table} DROP PRIMARY KEY, ADD PRIMARY KEY({pk_cols})")
                cursor.execute(
                    "CREATE TEMPORARY TABLE users("
                    "id BIGINT PRIMARY KEY,email VARCHAR(200),display_name VARCHAR(100),"
                    "role VARCHAR(20),is_active BOOLEAN)"
                )
                cursor.execute(
                    "INSERT INTO users VALUES"
                    "(1,'admin@example.test','admin','admin',TRUE),"
                    "(2,'reader@example.test','reader','user',TRUE)"
                )
                cursor.execute(
                    "CREATE TEMPORARY TABLE notification_preferences("
                    "user_id BIGINT,email_enabled BOOLEAN,lead_days VARCHAR(100),"
                    "notify_release_date_changes BOOLEAN,notify_followed_series BOOLEAN)"
                )
                cursor.execute("INSERT INTO notification_preferences VALUES(1,TRUE,'7,3,1,0',TRUE,TRUE)")
            with ExitStack() as stack:
                for module in ("app.repository", "app.collection", "app.notifications"):
                    stack.enter_context(patch(module + ".transaction", local_transaction))
                title = "__verify_collection_pr26__"
                for key, media, release in (
                    ("v1", "novel", date.today() + timedelta(days=7)),
                    ("v2", "novel", date(2020, 1, 1)),
                    ("m1", "manga", date.today() + timedelta(days=7)),
                ):
                    upsert_book(BookRecord(
                        publisher_code="spp",
                        source_key=key,
                        title=title + " " + key,
                        series_title=title,
                        media_type=media,
                        author="驗證作者",
                        release_date=release,
                        release_precision="day",
                        source_url="https://example.test/" + key,
                    ))
                with connection.cursor() as cursor:
                    cursor.execute("SELECT id,source_key FROM books")
                    ids = {row["source_key"]: row["id"] for row in cursor.fetchall()}
                self.assertEqual(set_series_follow(1, "spp", title, "novel", True, "future"), 1)
                self.assertEqual(set_series_follow(1, "spp", title, "novel", True, "all"), 1)
                set_wishlist(1, ids["v2"], "preordered", "keep me", None, priority=3)
                set_series_follow(1, "spp", title, "novel", True, "all")
                self.assertEqual(get_book(ids["v2"], 1)["wishlist_notes"], "keep me")
                set_owned(1, ids["v2"], {"paid_price": 200})
                delete_wishlist(1, ids["v2"])
                self.assertTrue(get_book(ids["v2"], 1)["is_owned"])
                self.assertFalse(get_book(ids["v2"], 2)["is_owned"])
                self.assertEqual(list_collection(2, {})["total"], 0)
                custom_id = save_custom(1, {"title": "私人測試書"})
                with self.assertRaises(KeyError):
                    get_custom(2, custom_id)
                self.assertEqual(list_collection(1, {})["total"], 2)
                self.assertEqual(stats(1)["purchased"], 2)
                series = list_series({}, 1, 100)
                self.assertEqual(series["total"], 2)
                owned_series = [row for row in series["items"] if row["media_type"] == "novel"][0]
                self.assertEqual(owned_series["owned_count"], 1)
                self.assertEqual(len(get_series(1, "spp", title, "novel")["items"]), 2)
                # MySQL forbids reopening temporary tables in self-joins. Validate the
                # recommendation SQL read-only against real catalog/ownership tables.
                with connection.cursor() as cursor:
                    cursor.execute("ALTER TABLE books RENAME TO _smoke_books")
                    cursor.execute("ALTER TABLE collection_items RENAME TO _smoke_collection_items")
                try:
                    self.assertIn("items", list_recommendations(1))
                finally:
                    with connection.cursor() as cursor:
                        cursor.execute("ALTER TABLE _smoke_books RENAME TO books")
                        cursor.execute("ALTER TABLE _smoke_collection_items RENAME TO collection_items")
                events = collect_email_events(datetime(2000, 1, 1))
                self.assertFalse(
                    any(event.book_id == ids["v2"] for event in events),
                    "Old/owned backfill must not send new-book notices",
                )
                set_series_follow(1, "spp", title, "novel", False)
                self.assertEqual(list_collection(1, {})["total"], 2)
                remove_owned(2, custom_id)
                self.assertEqual(get_custom(1, custom_id)["title"], "私人測試書")
                # Preferences and one-time legacy general-audience default migration.
                from app.preferences import (
                    visibility_scope,
                    get_preferences,
                    set_preferences,
                    migrate_general_audience_default,
                )
                from app.repository import list_books, upcoming_books, list_publishers, quality_report
                # Create user_preferences/app_migrations temporary tables after
                # collect_email_events, because MySQL forbids reopening a temporary
                # table twice in notification_visibility_sql()'s correlated subqueries.
                with connection.cursor() as cursor:
                    for table in ("user_preferences", "app_migrations"):
                        cursor.execute(f"CREATE TEMPORARY TABLE _smoke_{table} LIKE {table}")
                        cursor.execute(f"ALTER TABLE _smoke_{table} RENAME TO {table}")
                with patch("app.preferences.transaction", local_transaction):
                    self.assertFalse(get_preferences(1)["general_audience"])
                    set_preferences(1, {"general_audience": True})
                    self.assertTrue(get_preferences(1)["general_audience"])
                    self.assertTrue(get_preferences(2)["general_audience"])
                    with connection.cursor() as cursor:
                        cursor.execute("INSERT INTO users VALUES(3,'admin2@example.test','admin2','admin',TRUE)")
                        # Seed legacy pre-content_mode rows (content_mode IS NULL) for PR28 migration check.
                        cursor.execute("DELETE FROM user_preferences")
                        cursor.execute(
                            "INSERT INTO user_preferences (user_id, general_audience, content_mode) "
                            "VALUES (1, FALSE, NULL), (2, FALSE, NULL), (3, TRUE, NULL)"
                        )
                        self.assertTrue(migrate_general_audience_default(cursor, cloud=True))
                        self.assertFalse(get_preferences(1)["general_audience"])
                        self.assertTrue(get_preferences(3)["general_audience"])
                        self.assertTrue(get_preferences(2)["general_audience"])
                        set_preferences(2, {"general_audience": False})
                        self.assertFalse(migrate_general_audience_default(cursor, cloud=True))
                        self.assertFalse(get_preferences(1)["general_audience"])
                        self.assertFalse(get_preferences(2)["general_audience"])
                # Current visibility policy (non-BL, non-R18): unknown content stays visible
                # in general mode; only explicit R18 and/or explicit BL are filtered by mode.
                baseline_total = list_books({}, 1)["total"]
                for key, rating, source, confidence, bl_cat in (
                    ("unknown-ok", "unknown", "unknown", 0, None),
                    ("verified", "general", "publisher", 100, None),
                    ("bl-only", "general", "publisher", 100, "bl"),
                    ("adult", "restricted_18", "publisher", 100, None),
                    ("bl-adult", "restricted_18", "publisher", 100, "bl"),
                ):
                    upsert_book(BookRecord(
                        publisher_code="chingwin",
                        source_key=key,
                        title="青文測試 " + key,
                        series_title="青文測試",
                        media_type="novel",
                        author="測試作者",
                        release_date=date.today() + timedelta(days=7),
                        release_precision="day",
                        source_url="https://example.test/" + key,
                        content_rating=rating,
                        rating_source=source,
                        rating_confidence=confidence,
                        bl_category=bl_cat,
                    ))
                upsert_book(BookRecord(
                    publisher_code="spp",
                    source_key="other-adult",
                    title="其他限制級",
                    media_type="manga",
                    source_url="https://example.test/other-adult",
                    content_rating="restricted_18",
                    rating_source="publisher",
                    rating_confidence=100,
                ))
                with connection.cursor() as cursor:
                    cursor.execute("SELECT id, source_key FROM books WHERE source_key IN ('unknown-ok', 'adult')")
                    cw_ids = {row["source_key"]: row["id"] for row in cursor.fetchall()}
                set_owned(1, cw_ids["adult"], {})
                with visibility_scope(True):
                    # general mode: unknown-ok + verified remain visible; bl-only, adult, bl-adult, other-adult hidden.
                    self.assertEqual(list_books({}, 1)["total"], baseline_total + 2)
                    self.assertEqual(list_books({"publishers": "chingwin,spp"}, 1)["total"], baseline_total + 2)
                    self.assertEqual(list_books({"publishers": "none"}, 1)["total"], 0)
                    self.assertIsNotNone(get_book(cw_ids["unknown-ok"], 1))
                    self.assertIsNone(get_book(cw_ids["adult"], 1))
                    self.assertEqual(list_collection(1, {"publishers": "chingwin"})["total"], 0)
                    self.assertFalse(any(b["id"] == cw_ids["adult"] for b in upcoming_books(1)))
                    self.assertTrue(any(b["id"] == cw_ids["unknown-ok"] for b in upcoming_books(1)))
                    q = list_books({"publishers": "chingwin"}, 1, 1, 0)
                    self.assertEqual(q["total"], 2)
                    self.assertEqual(len(q["items"]), 1)
                    self.assertEqual(list_books({"publishers": "chingwin"}, 1, 1, 1)["total"], 2)
                    self.assertEqual(len(get_series(1, "chingwin", "青文測試", "novel")["items"]), 2)
                    self.assertEqual([p["book_count"] for p in list_publishers() if p["code"] == "chingwin"], [2])
                    self.assertEqual(stats(1)["total"], baseline_total + 2)
                    self.assertIn("items", quality_report())
                with visibility_scope("bl"):
                    # general + BL: unknown-ok, verified, bl-only (still excludes R18 and BL+R18).
                    self.assertEqual(list_books({"publishers": "chingwin"}, 1)["total"], 3)
                with visibility_scope("r18"):
                    # general + R18: unknown-ok, verified, adult (still excludes BL and BL+R18).
                    self.assertEqual(list_books({"publishers": "chingwin"}, 1)["total"], 3)
                # Hiding in general mode never deletes owned collection items.
                self.assertEqual(list_books({"publishers": "chingwin"}, 1)["total"], 5)
                self.assertTrue(get_book(cw_ids["adult"], 1)["is_owned"])
                # General-mode recommendation self-joins need real read-only tables.
                with connection.cursor() as cursor:
                    cursor.execute("ALTER TABLE books RENAME TO _smoke_books")
                    cursor.execute("ALTER TABLE collection_items RENAME TO _smoke_collection_items")
                try:
                    with visibility_scope(True):
                        result = list_recommendations(1)
                        for b in result["items"]:
                            self.assertNotEqual(b.get("content_rating"), "restricted_18")
                            self.assertFalse(b.get("bl_category"))
                finally:
                    with connection.cursor() as cursor:
                        cursor.execute("ALTER TABLE _smoke_books RENAME TO books")
                        cursor.execute("ALTER TABLE _smoke_collection_items RENAME TO collection_items")
        finally:
            connection.rollback()
            connection.close()
