"""Opt-in real MySQL 8 integration smoke test using an isolated disposable DB."""
import os
import secrets
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch


def _drop_database(base_settings, db_name: str) -> None:
    from app.db import close_connection_pools, connect

    close_connection_pools()
    conn = connect(base_settings, include_database=False)
    try:
        with conn.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS `{db_name}`")
        conn.commit()
    finally:
        conn.close()


@unittest.skipUnless(os.getenv("ANISHELF_TEST_LOCAL_MYSQL") == "1", "opt-in local MySQL test")
class CollectionMySQLTests(unittest.TestCase):
    def setUp(self):
        from app.config import get_settings, load_dotenv
        from app.db import close_connection_pools, connect, ensure_schema

        load_dotenv(Path(__file__).resolve().parents[1] / ".env")
        base_settings = get_settings()
        self.assertIn(
            base_settings.db_host,
            {"127.0.0.1", "localhost"},
            "Never run this smoke test against a cloud DB",
        )
        self.db_name = f"_anishelf_ci_col_{secrets.token_hex(6)}"
        admin_conn = connect(base_settings, include_database=False)
        try:
            with admin_conn.cursor() as cur:
                cur.execute(
                    f"CREATE DATABASE `{self.db_name}` "
                    "CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci"
                )
            admin_conn.commit()
        except Exception as exc:
            if getattr(exc, "args", None) and exc.args[0] in {1044, 1142}:
                self.skipTest(
                    "MySQL user lacks CREATE DATABASE privilege; refusing to query non-dedicated DB: "
                    f"{exc}"
                )
            raise
        finally:
            admin_conn.close()

        # Register every cleanup immediately upon resource acquisition (LIFO order).
        self.addCleanup(_drop_database, base_settings, self.db_name)
        env_patch = patch.dict(os.environ, {"ANISHELF_DB_NAME": self.db_name})
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self.addCleanup(close_connection_pools)

        close_connection_pools()
        ensure_schema()

    def test_full_flow_in_isolated_database(self):
        from app.collection import (
            get_custom,
            list_collection,
            remove_owned,
            save_custom,
            set_owned,
        )
        from app.db import transaction
        from app.models import BookRecord
        from app.notifications import collect_email_events
        from app.preferences import (
            get_preferences,
            migrate_general_audience_default,
            set_preferences,
            visibility_scope,
        )
        from app.repository import (
            delete_wishlist,
            get_book,
            get_series,
            list_books,
            list_publishers,
            list_recommendations,
            list_series,
            quality_report,
            set_series_follow,
            set_wishlist,
            stats,
            upcoming_books,
            upsert_book,
        )

        with transaction() as connection, connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO users (id, provider, provider_subject, email, display_name, role, is_active) VALUES "
                "(1, 'google', 'sub-admin-1', 'admin@example.test', 'admin', 'admin', TRUE), "
                "(2, 'google', 'sub-reader-2', 'reader@example.test', 'reader', 'user', TRUE)"
            )
            cursor.execute(
                "INSERT INTO notification_preferences "
                "(user_id, email_enabled, lead_days, notify_release_date_changes, notify_followed_series) "
                "VALUES (1, TRUE, '7,3,1,0', TRUE, TRUE)"
            )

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

        with transaction() as connection, connection.cursor() as cursor:
            cursor.execute("SELECT id, source_key FROM books")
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
        self.assertIn("items", list_recommendations(1))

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
        self.assertFalse(get_preferences(1)["general_audience"])
        set_preferences(1, {"general_audience": True})
        self.assertTrue(get_preferences(1)["general_audience"])
        self.assertTrue(get_preferences(2)["general_audience"])
        with transaction() as connection, connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO users (id, provider, provider_subject, email, display_name, role, is_active) "
                "VALUES (3, 'google', 'sub-admin-3', 'admin2@example.test', 'admin2', 'admin', TRUE)"
            )
            cursor.execute("DELETE FROM app_migrations WHERE migration_key = 'general_audience_default_v1'")
            cursor.execute("DELETE FROM user_preferences")
            # Seed legacy pre-content_mode rows (content_mode IS NULL) for PR28 migration check.
            cursor.execute(
                "INSERT INTO user_preferences (user_id, general_audience, content_mode) "
                "VALUES (1, FALSE, NULL), (2, FALSE, NULL), (3, TRUE, NULL)"
            )
            self.assertTrue(migrate_general_audience_default(cursor, cloud=True))
        self.assertFalse(get_preferences(1)["general_audience"])
        self.assertTrue(get_preferences(3)["general_audience"])
        self.assertTrue(get_preferences(2)["general_audience"])
        set_preferences(2, {"general_audience": False})
        with transaction() as connection, connection.cursor() as cursor:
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

        with transaction() as connection, connection.cursor() as cursor:
            cursor.execute(
                "SELECT id, source_key FROM books WHERE source_key IN ('unknown-ok', 'verified', 'adult')"
            )
            cw_ids = {row["source_key"]: row["id"] for row in cursor.fetchall()}

        # Own both 'verified' (visible seed for recommendations) and 'adult' (hidden in general).
        set_owned(1, cw_ids["verified"], {})
        set_owned(1, cw_ids["adult"], {})

        with visibility_scope(True):
            # general mode: unknown-ok + verified remain visible; bl-only, adult, bl-adult, other-adult hidden.
            self.assertEqual(list_books({}, 1)["total"], baseline_total + 2)
            self.assertEqual(list_books({"publishers": "chingwin,spp"}, 1)["total"], baseline_total + 2)
            self.assertEqual(list_books({"publishers": "none"}, 1)["total"], 0)
            self.assertIsNotNone(get_book(cw_ids["unknown-ok"], 1))
            self.assertIsNone(get_book(cw_ids["adult"], 1))
            # Only owned visible Chingwin book is 'verified' (adult is hidden, not deleted).
            self.assertEqual(list_collection(1, {"publishers": "chingwin"})["total"], 1)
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

            # Positive & negative recommendation assertions against real isolated tables.
            rec_general = list_recommendations(1)
            rec_keys = {b["source_key"] for b in rec_general["items"]}
            self.assertIn("unknown-ok", rec_keys)
            self.assertNotIn("bl-only", rec_keys)
            self.assertNotIn("adult", rec_keys)
            self.assertNotIn("bl-adult", rec_keys)
            self.assertNotIn("other-adult", rec_keys)

        with visibility_scope("bl"):
            # general + BL: unknown-ok, verified, bl-only (still excludes R18 and BL+R18).
            self.assertEqual(list_books({"publishers": "chingwin"}, 1)["total"], 3)
            rec_bl_keys = {b["source_key"] for b in list_recommendations(1)["items"]}
            self.assertTrue({"unknown-ok", "bl-only"} <= rec_bl_keys)
            self.assertNotIn("bl-adult", rec_bl_keys)

        with visibility_scope("r18"):
            # general + R18: unknown-ok, verified, adult (still excludes BL and BL+R18).
            self.assertEqual(list_books({"publishers": "chingwin"}, 1)["total"], 3)
            rec_r18_keys = {b["source_key"] for b in list_recommendations(1)["items"]}
            self.assertIn("unknown-ok", rec_r18_keys)
            self.assertNotIn("bl-only", rec_r18_keys)
            self.assertNotIn("bl-adult", rec_r18_keys)

        # Hiding in general mode never deletes owned collection items.
        self.assertEqual(list_books({"publishers": "chingwin"}, 1)["total"], 5)
        self.assertEqual(list_collection(1, {"publishers": "chingwin"})["total"], 2)
        self.assertTrue(get_book(cw_ids["adult"], 1)["is_owned"])
        rec_all_keys = {b["source_key"] for b in list_recommendations(1)["items"]}
        self.assertTrue({"unknown-ok", "bl-only", "bl-adult"} <= rec_all_keys)
