"""Opt-in real MySQL 8 integration tests using a disposable test database.

Verifies ensure_schema() idempotency, setup-failure cleanup safety,
upsert_book() with TongLi edition/alias handling,
catalog_reconciliation.merge_pair() rollback and commit with real foreign keys,
and guest_import.migrate() rollback and commit.
"""
import os
import secrets
import unittest
from datetime import date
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
class SchemaAndTransactionsMySQLTests(unittest.TestCase):
    def setUp(self):
        from app.config import get_settings, load_dotenv
        from app.db import close_connection_pools, connect, ensure_schema

        load_dotenv(Path(__file__).resolve().parents[1] / ".env")
        base_settings = get_settings()
        self.assertIn(base_settings.db_host, {"127.0.0.1", "localhost"}, "Never run against a cloud DB")
        self.base_settings = base_settings
        self.db_name = f"_anishelf_ci_{secrets.token_hex(6)}"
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
                self.skipTest(f"MySQL user lacks CREATE DATABASE privilege for disposable DB: {exc}")
            raise
        finally:
            admin_conn.close()

        # Register cleanup immediately after each acquired resource so failures
        # during setUp() still drop only this test's DB and restore env/pools.
        self.addCleanup(_drop_database, base_settings, self.db_name)
        env_patch = patch.dict(os.environ, {"ANISHELF_DB_NAME": self.db_name})
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self.addCleanup(close_connection_pools)

        close_connection_pools()
        ensure_schema()

    def test_setup_failure_restores_env_and_drops_only_created_db(self):
        from app.config import get_settings
        from app.db import connect, transaction
        from tests.test_collection_mysql import CollectionMySQLTests

        orig_env = os.environ.get("ANISHELF_DB_NAME")
        orig_db = get_settings().db_name
        cases = [
            SchemaAndTransactionsMySQLTests("test_ensure_schema_is_idempotent_under_strict_mysql8"),
            CollectionMySQLTests("test_full_flow_in_isolated_database"),
        ]
        for failed_case in cases:
            result = unittest.TestResult()
            with patch("app.db.ensure_schema", side_effect=RuntimeError("simulated init failure")):
                failed_case.run(result)

            self.assertEqual(len(result.errors), 1)
            self.assertIn("simulated init failure", result.errors[0][1])
            self.assertNotEqual(failed_case.db_name, orig_db)
            # Environment override and connection target must be restored to prior values.
            self.assertEqual(os.environ.get("ANISHELF_DB_NAME"), orig_env)
            self.assertEqual(get_settings().db_name, orig_db)

            # Only the failed run's disposable DB was dropped; pre-existing DBs remain intact.
            conn = connect(self.base_settings, include_database=False)
            try:
                with conn.cursor() as cur:
                    cur.execute("SHOW DATABASES LIKE %s", (failed_case.db_name,))
                    self.assertIsNone(cur.fetchone(), "Failed setUp() must drop its disposable DB")
                    cur.execute("SHOW DATABASES LIKE %s", (orig_db,))
                    self.assertIsNotNone(cur.fetchone(), "Cleanup must not drop active DB")
                    cur.execute("SHOW DATABASES LIKE %s", (self.base_settings.db_name,))
                    self.assertIsNotNone(cur.fetchone(), "Cleanup must not drop base DB")
            finally:
                conn.close()

        # Verify subsequent pooled transactions still target the restored original database.
        with transaction() as conn, conn.cursor() as cur:
            cur.execute("SELECT DATABASE() AS db_name")
            self.assertEqual(cur.fetchone()["db_name"], orig_db)

    def test_ensure_schema_is_idempotent_under_strict_mysql8(self):
        from app.db import ensure_schema, transaction

        # Running ensure_schema() a second time on an initialized DB must be a clean no-op.
        ensure_schema()
        with transaction() as conn, conn.cursor() as cur:
            cur.execute("SELECT @@sql_mode AS sql_mode")
            mode = cur.fetchone()["sql_mode"]
            self.assertIn("STRICT_TRANS_TABLES", mode)
            self.assertIn("ONLY_FULL_GROUP_BY", mode)

            cur.execute("SHOW TABLES")
            tables = {next(iter(row.values())) for row in cur.fetchall()}
            for required in (
                "publishers",
                "books",
                "book_source_aliases",
                "catalog_book_merges",
                "catalog_changes",
                "users",
                "wishlist_items",
                "collection_items",
                "followed_series",
                "user_preferences",
                "app_migrations",
            ):
                self.assertIn(required, tables)

            cur.execute("SELECT COUNT(*) AS n FROM publishers")
            self.assertEqual(cur.fetchone()["n"], 6)

    def test_upsert_book_tongli_editions_and_planned_aliases(self):
        from app.db import transaction
        from app.models import BookRecord
        from app.repository import upsert_book

        planned = BookRecord(
            publisher_code="tongli",
            source_key="planned:ci-tongli-1",
            title="東立實測作品 (5)",
            series_title="東立實測作品",
            volume_label="5",
            edition_type="standard",
            media_type="manga",
            author="測試作者",
            release_date=date(2030, 6, 15),
            release_precision="day",
            release_status="scheduled",
            source_url="https://www.tongli.com.tw/Search1.aspx?ci=1",
        )
        first_print = BookRecord(
            publisher_code="tongli",
            source_key="IC9905A",
            title="東立實測作品 (5) 首刷限定版",
            series_title="東立實測作品",
            volume_label="5",
            edition_type="first_print",
            media_type="manga",
            author="測試作者",
            isbn="9786260000001",
            release_date=date(2030, 6, 15),
            release_precision="day",
            release_status="available",
            source_url="https://www.tongli.com.tw/BooksDetail.aspx?BD=IC9905A",
        )
        standard_sku = BookRecord(
            publisher_code="tongli",
            source_key="IC9905",
            title="東立實測作品 (5)",
            series_title="東立實測作品",
            volume_label="5",
            edition_type="standard",
            media_type="manga",
            author="測試作者",
            isbn="9786260000002",
            release_date=date(2030, 6, 15),
            release_precision="day",
            release_status="available",
            source_url="https://www.tongli.com.tw/BooksDetail.aspx?BD=IC9905",
        )

        self.assertEqual(upsert_book(planned), "inserted")
        self.assertEqual(upsert_book(first_print), "inserted")
        self.assertEqual(upsert_book(standard_sku), "updated")
        # Re-running the planned schedule must resolve via alias instead of inserting a ghost duplicate.
        self.assertEqual(upsert_book(planned), "unchanged")

        with transaction() as conn, conn.cursor() as cur:
            cur.execute("SELECT id, source_key, edition_type FROM books ORDER BY id")
            rows = cur.fetchall()
            self.assertEqual(len(rows), 2)
            self.assertEqual(
                [(r["source_key"], r["edition_type"]) for r in rows],
                [("IC9905", "standard"), ("IC9905A", "first_print")],
            )
            cur.execute(
                "SELECT alias_key, book_id FROM book_source_aliases WHERE alias_key = %s",
                ("planned:ci-tongli-1",),
            )
            alias = cur.fetchone()
            self.assertIsNotNone(alias)
            self.assertEqual(alias["book_id"], rows[0]["id"])

    def test_catalog_reconciliation_merge_pair_rollback_and_commit(self):
        from app.catalog_reconciliation import merge_pair, preview
        from app.collection import set_owned
        from app.db import transaction
        from app.models import BookRecord
        from app.repository import set_wishlist, upsert_book

        with transaction() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO users (provider, provider_subject, email, display_name, role, is_active) "
                "VALUES ('google', 'sub-merge-1', 'merge@example.test', 'Merge User', 'user', TRUE)"
            )
            user_id = cur.lastrowid

        schedule = BookRecord(
            publisher_code="chingwin",
            source_key="old-sched-01",
            title="整併測試作品(01)",
            series_title="整併測試作品",
            volume_label="1",
            media_type="manga",
            author="作者A",
            release_date=date(2030, 8, 1),
            release_precision="month",
            source_url="https://www.ching-win.com.tw/about-news-detail/999",
        )
        product = BookRecord(
            publisher_code="chingwin",
            source_key="10599901",
            title="整併測試作品(01)",
            series_title="整併測試作品",
            volume_label="1",
            media_type="manga",
            author="作者B",
            release_date=date(2030, 8, 12),
            release_precision="day",
            source_url="https://www.ching-win.com.tw/product-detail/10599901",
        )
        self.assertEqual(upsert_book(schedule), "inserted")
        self.assertEqual(upsert_book(product), "inserted")
        with transaction() as conn, conn.cursor() as cur:
            cur.execute("UPDATE books SET author=%s WHERE source_key=%s", ("作者A", "10599901"))
            cur.execute("SELECT id, source_key FROM books")
            ids = {row["source_key"]: row["id"] for row in cur.fetchall()}

        old_id = ids["old-sched-01"]
        canonical_id = ids["10599901"]
        set_owned(user_id, old_id, {"notes": "preserve-note", "paid_price": 150})
        set_wishlist(user_id, old_id, "wanted", "wish-note", None, priority=2)

        plan = preview()
        self.assertEqual(plan["total_pairs"], 1)
        pair = plan["pairs"][0]
        self.assertEqual((pair["old_id"], pair["canonical_id"]), (old_id, canonical_id))

        # Force an exception after DB writes inside merge_pair() and verify full atomic rollback.
        with patch("app.repository._record_catalog_change", side_effect=RuntimeError("force rollback")):
            with self.assertRaises(RuntimeError):
                merge_pair(old_id, canonical_id, pair["proof"])

        with transaction() as conn, conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS n FROM books")
            self.assertEqual(cur.fetchone()["n"], 2)
            cur.execute("SELECT COUNT(*) AS n FROM catalog_book_merges")
            self.assertEqual(cur.fetchone()["n"], 0)
            cur.execute("SELECT book_id FROM collection_items WHERE user_id=%s", (user_id,))
            self.assertEqual(cur.fetchone()["book_id"], old_id)
            cur.execute("SELECT book_id FROM wishlist_items WHERE user_id=%s", (user_id,))
            self.assertEqual(cur.fetchone()["book_id"], old_id)

        # Now run merge_pair() normally and verify atomic commit + reference migration.
        result = merge_pair(old_id, canonical_id, pair["proof"])
        self.assertTrue(result["merged"])
        with transaction() as conn, conn.cursor() as cur:
            cur.execute("SELECT id FROM books")
            self.assertEqual([r["id"] for r in cur.fetchall()], [canonical_id])
            cur.execute("SELECT book_id, notes FROM collection_items WHERE user_id=%s", (user_id,))
            owned_row = cur.fetchone()
            self.assertEqual((owned_row["book_id"], owned_row["notes"]), (canonical_id, "preserve-note"))
            cur.execute("SELECT book_id, notes FROM wishlist_items WHERE user_id=%s", (user_id,))
            wish_row = cur.fetchone()
            self.assertEqual((wish_row["book_id"], wish_row["notes"]), (canonical_id, "wish-note"))
            cur.execute("SELECT canonical_book_id, canonical_after_hash FROM catalog_book_merges WHERE old_book_id=%s", (old_id,))
            merge_row = cur.fetchone()
            self.assertEqual(merge_row["canonical_book_id"], canonical_id)
            self.assertEqual(len(merge_row["canonical_after_hash"]), 64)

    def test_guest_import_migrate_rollback_and_commit(self):
        from contextlib import contextmanager
        from app import guest_import
        from app.db import transaction
        from app.models import BookRecord
        from app.repository import upsert_book

        with transaction() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO users (provider, provider_subject, email, display_name, role, is_active) "
                "VALUES ('google', 'sub-guest-1', 'guest@example.test', 'Guest User', 'user', TRUE)"
            )
            user_id = cur.lastrowid

        book_a = BookRecord(
            publisher_code="spp",
            source_key="spp-ci-1",
            title="訪客匯入測試 (1)",
            series_title="訪客匯入測試",
            volume_label="1",
            media_type="novel",
            author="測試作者",
            release_date=date(2030, 9, 1),
            release_precision="day",
            source_url="https://www.spp.com.tw/SalePage/Index/9001",
        )
        book_b = BookRecord(
            publisher_code="spp",
            source_key="spp-ci-2",
            title="訪客匯入測試 (2)",
            series_title="訪客匯入測試",
            volume_label="2",
            media_type="novel",
            author="測試作者",
            release_date=date(2030, 10, 1),
            release_precision="day",
            source_url="https://www.spp.com.tw/SalePage/Index/9002",
        )
        upsert_book(book_a)
        upsert_book(book_b)
        with transaction() as conn, conn.cursor() as cur:
            cur.execute("SELECT id, source_key, series_key FROM books")
            books = {r["source_key"]: r for r in cur.fetchall()}
            canonical_id = books["spp-ci-1"]["id"]
            second_id = books["spp-ci-2"]["id"]
            series_key = books["spp-ci-1"]["series_key"]
            # Simulate a historical merged old_book_id -> canonical_id mapping.
            merged_old_id = canonical_id + 900000
            cur.execute(
                "INSERT INTO catalog_book_merges "
                "(old_book_id, canonical_book_id, old_book_json, canonical_before_json, references_json, aliases_json) "
                "VALUES (%s, %s, '{}', '{}', '{}', '[]')",
                (merged_old_id, canonical_id),
            )

        payload = {
            "version": 1,
            "wishlist": [{"book_id": merged_old_id, "state": "preordered", "priority": 2, "notes": "from-guest"}],
            "collection": [{"book_id": second_id, "paid_price": 240, "notes": "owned-guest"}],
            "custom": [{"title": "自建訪客書", "media_type": "manga", "notes": "manual-guest"}],
            "follows": [
                {
                    "publisher": "spp",
                    "series_key": series_key,
                    "series_title": "訪客匯入測試",
                    "media_type": "novel",
                    "scope": "future",
                }
            ],
        }

        preview = guest_import.migrate(user_id, payload, apply=False)
        self.assertFalse(preview["applied"])
        self.assertEqual(preview["summary"]["new"], 4)
        token = preview["token"]

        # Fail mid-transaction right before inserting followed_series to verify InnoDB rollback.
        class _FailingCursor:
            def __init__(self, inner):
                self._inner = inner

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return self._inner.__exit__(*exc)

            def executemany(self, sql, params):
                if "INTO followed_series" in sql:
                    raise RuntimeError("force guest_import rollback")
                return self._inner.executemany(sql, params)

            def __getattr__(self, name):
                return getattr(self._inner, name)

        class _FailingConnection:
            def __init__(self, inner):
                self._inner = inner

            def cursor(self):
                return _FailingCursor(self._inner.cursor())

            def __getattr__(self, name):
                return getattr(self._inner, name)

        @contextmanager
        def failing_transaction():
            with transaction() as conn:
                yield _FailingConnection(conn)

        with patch.object(guest_import, "transaction", failing_transaction):
            with self.assertRaises(RuntimeError):
                guest_import.migrate(user_id, payload, apply=True, token=token)

        with transaction() as conn, conn.cursor() as cur:
            for tbl in ("wishlist_items", "collection_items", "followed_series"):
                cur.execute(f"SELECT COUNT(*) AS n FROM {tbl} WHERE user_id=%s", (user_id,))
                self.assertEqual(cur.fetchone()["n"], 0, f"{tbl} must be rolled back")

        # Now apply normally and verify atomic commit + alias resolution + duplicate protection.
        applied = guest_import.migrate(user_id, payload, apply=True, token=token)
        self.assertTrue(applied["applied"])
        self.assertEqual(applied["summary"]["new"], 4)

        with transaction() as conn, conn.cursor() as cur:
            cur.execute("SELECT book_id, state, notes FROM wishlist_items WHERE user_id=%s", (user_id,))
            wish = cur.fetchone()
            self.assertEqual((wish["book_id"], wish["state"], wish["notes"]), (canonical_id, "preordered", "from-guest"))
            cur.execute("SELECT COUNT(*) AS n FROM collection_items WHERE user_id=%s", (user_id,))
            self.assertEqual(cur.fetchone()["n"], 2)
            cur.execute("SELECT normalized_series FROM followed_series WHERE user_id=%s", (user_id,))
            self.assertEqual(cur.fetchone()["normalized_series"], series_key)

        second_preview = guest_import.migrate(user_id, payload, apply=False)
        self.assertEqual(second_preview["summary"]["new"], 0)
        self.assertEqual(second_preview["summary"]["existing"], 4)

    def test_release_checked_at_advance_writes_catalog_change_and_unblocks_sync_peer(self):
        from dataclasses import replace
        from datetime import datetime
        from app.catalog_sync import ingest_catalog_books
        from app.db import transaction
        from app.models import BookRecord, SYNC_HASH_VERSION, catalog_sync_hash
        from app.release_display import release_display
        from app.repository import catalog_change_feed, catalog_manifest, upsert_book

        initial = BookRecord(
            publisher_code="kadokawa",
            source_key="sync-release-check-1",
            title="確認日期同步測試 (1)",
            series_title="確認日期同步測試",
            volume_label="1",
            media_type="novel",
            author="測試作者",
            release_date=date(2026, 12, 28),
            release_precision="day",
            release_status="available",
            release_date_source="product",
            release_checked_at=datetime(2026, 12, 20, 0, 0, 0),
            source_url="https://www.kadokawa.com.tw/products/sync-release-check-1",
        )
        self.assertEqual(upsert_book(initial), "inserted")
        before_manifest = catalog_manifest(0, 50)["items"]
        self.assertEqual(len(before_manifest), 1)
        self.assertEqual(before_manifest[0]["sync_hash_version"], SYNC_HASH_VERSION)
        before_sync_hash = before_manifest[0]["sync_hash"]
        before_source_hash = before_manifest[0]["source_hash"]
        before_feed = catalog_change_feed(0, 50)
        before_change_id = before_feed["next_after_change_id"]
        self.assertEqual(
            release_display(before_feed["items"][-1], now=datetime(2026, 12, 28, 12, 0))["release_display_status"],
            "pending_confirmation",
        )

        # Product page confirms the same release date on release day with a newer release_checked_at.
        confirmed = replace(initial, release_checked_at=datetime(2026, 12, 28, 2, 0, 0))
        self.assertEqual(upsert_book(confirmed), "unchanged")

        after_manifest = catalog_manifest(0, 50)["items"]
        self.assertEqual(after_manifest[0]["sync_hash_version"], 1)
        self.assertEqual(after_manifest[0]["sync_hash"], before_sync_hash)
        self.assertEqual(after_manifest[0]["source_hash"], before_source_hash)
        self.assertEqual(catalog_sync_hash(confirmed.prepared()), before_sync_hash)

        delta_feed = catalog_change_feed(before_change_id, 50)
        self.assertEqual(len(delta_feed["items"]), 1)
        delta_item = delta_feed["items"][0]
        self.assertEqual(delta_item["change_type"], "updated")
        self.assertEqual(delta_item["change_origin"], "crawler")
        self.assertEqual(delta_item["changed_fields"], "release_checked_at")
        self.assertEqual(delta_item["release_checked_at"], "2026-12-28T02:00:00")
        self.assertEqual(
            release_display(delta_item, now=datetime(2026, 12, 28, 12, 0))["release_display_status"],
            "date_confirmed",
        )

        # Re-applying the same timestamp via sync upload is a no-op with no extra change feed churn.
        ingest_result = ingest_catalog_books([delta_item])
        self.assertEqual(ingest_result["accepted"], 1)
        self.assertEqual(ingest_result["unchanged"], 1)
        self.assertEqual(catalog_change_feed(delta_feed["next_after_change_id"], 50)["items"], [])

        # Simulate a stale peer still at 2026-12-20 receiving delta_item via sync_upload.
        with transaction() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE books SET release_checked_at = %s WHERE source_key = %s",
                (datetime(2026, 12, 20, 0, 0, 0), "sync-release-check-1"),
            )
        peer_result = ingest_catalog_books([delta_item])
        self.assertEqual(peer_result["accepted"], 1)
        with transaction() as conn, conn.cursor() as cur:
            cur.execute("SELECT * FROM books WHERE source_key = %s", ("sync-release-check-1",))
            synced_row = cur.fetchone()
        self.assertEqual(synced_row["release_checked_at"], datetime(2026, 12, 28, 2, 0, 0))
        self.assertEqual(
            release_display(synced_row, now=datetime(2026, 12, 28, 12, 0))["release_display_status"],
            "date_confirmed",
        )

    def test_rebuild_book_metadata_atomic_rollback_and_followed_series_preservation(self):
        from contextlib import contextmanager
        from datetime import datetime
        from app import repository
        from app.db import transaction
        from app.models import BookRecord, SYNC_HASH_VERSION, book_content_hash, catalog_sync_hash
        from app.repository import catalog_manifest, list_series, rebuild_book_metadata, upsert_book

        with transaction() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO users (provider, provider_subject, email, display_name, role, is_active) "
                "VALUES ('google', 'sub-reindex-1', 'reindex@example.test', 'Reindex User', 'user', TRUE)"
            )
            user_id = cur.lastrowid
            cur.execute("SELECT code, id FROM publishers WHERE code IN ('tongli', 'kadokawa')")
            pub_ids = {row["code"]: int(row["id"]) for row in cur.fetchall()}

        tongli_book = BookRecord(
            publisher_code="tongli",
            source_key="IC8801",
            title="航海王 (108)",
            series_title="ONE PIECE～航海王～",
            volume_label="108",
            media_type="manga",
            author="尾田榮一郎",
            release_date=date(2026, 8, 1),
            release_precision="day",
            source_url="https://www.tongli.com.tw/BooksDetail.aspx?BD=IC8801",
        )
        kadokawa_book = BookRecord(
            publisher_code="kadokawa",
            source_key="KADO8801",
            title="奇幻舊名 (3) 特裝版",
            series_title="奇幻舊名",
            volume_label="3",
            edition_type="special",
            media_type="novel",
            author="作者甲",
            release_date=date(2026, 9, 1),
            release_precision="day",
            source_url="https://www.kadokawa.com.tw/products/KADO8801",
        )
        self.assertEqual(upsert_book(tongli_book), "inserted")
        self.assertEqual(upsert_book(kadokawa_book), "inserted")

        with transaction() as conn, conn.cursor() as cur:
            # Simulate pre-reindex legacy book metadata + stale source_hash + custom approved alias.
            cur.execute(
                "UPDATE books SET series_title = '航海王', series_key = '航海王', "
                "volume_label = NULL, edition_type = 'standard', source_hash = %s "
                "WHERE source_key = 'IC8801'",
                ("1" * 64,),
            )
            cur.execute(
                "INSERT INTO series_aliases "
                "(publisher_id, alias_key, canonical_title, canonical_key, match_method, confidence, approved) "
                "VALUES (%s, '奇幻舊名', '奇幻正式名', '奇幻正式名', 'manual', 100, TRUE)",
                (pub_ids["kadokawa"],),
            )
            cur.execute(
                "UPDATE books SET series_key = '奇幻舊名', volume_label = NULL, "
                "edition_type = 'standard', source_hash = %s WHERE source_key = 'KADO8801'",
                ("2" * 64,),
            )
            # Followed series rows:
            # 1) TongLi legacy key (scope='all', earlier created_at) colliding with canonical key (scope='future').
            # 2) Kadokawa alias key (scope='all').
            cur.execute(
                "INSERT INTO followed_series "
                "(user_id, publisher_id, series_title, normalized_series, follow_scope, media_type, created_at) "
                "VALUES "
                "(%s, %s, '航海王', '航海王', 'all', 'manga', '2026-01-01 00:00:00'), "
                "(%s, %s, 'ONE PIECE～航海王～', 'onepiece航海王', 'future', 'manga', '2026-06-01 00:00:00'), "
                "(%s, %s, '奇幻舊名', '奇幻舊名', 'all', 'novel', '2026-02-01 00:00:00')",
                (
                    user_id, pub_ids["tongli"],
                    user_id, pub_ids["tongli"],
                    user_id, pub_ids["kadokawa"],
                ),
            )
            cur.execute("SELECT COUNT(*) AS n FROM catalog_changes")
            changes_before = cur.fetchone()["n"]

        # Part 1: Force failure during followed_series migration and verify full atomic rollback.
        class _FailingFollowCursor:
            def __init__(self, inner):
                self._inner = inner

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return self._inner.__exit__(*exc)

            def execute(self, sql, params=None):
                if "DELETE FROM followed_series" in sql:
                    raise RuntimeError("force reindex rollback")
                return self._inner.execute(sql, params) if params is not None else self._inner.execute(sql)

            def __getattr__(self, name):
                return getattr(self._inner, name)

        class _FailingFollowConnection:
            def __init__(self, inner):
                self._inner = inner

            def cursor(self):
                return _FailingFollowCursor(self._inner.cursor())

            def __getattr__(self, name):
                return getattr(self._inner, name)

        @contextmanager
        def failing_tx():
            with transaction() as conn:
                yield _FailingFollowConnection(conn)

        with patch.object(repository, "transaction", failing_tx):
            with self.assertRaisesRegex(RuntimeError, "force reindex rollback"):
                rebuild_book_metadata()

        with transaction() as conn, conn.cursor() as cur:
            cur.execute("SELECT source_key, series_key, source_hash FROM books ORDER BY source_key")
            rolled_books = {r["source_key"]: (r["series_key"], r["source_hash"]) for r in cur.fetchall()}
            self.assertEqual(rolled_books["IC8801"], ("航海王", "1" * 64))
            self.assertEqual(rolled_books["KADO8801"], ("奇幻舊名", "2" * 64))
            cur.execute("SELECT COUNT(*) AS n FROM catalog_changes")
            self.assertEqual(cur.fetchone()["n"], changes_before)
            cur.execute(
                "SELECT normalized_series, follow_scope FROM followed_series "
                "WHERE user_id = %s ORDER BY publisher_id, normalized_series",
                (user_id,),
            )
            self.assertEqual(len(cur.fetchall()), 3)

        # Part 2: Run rebuild_book_metadata() normally and verify books, source_hash,
        # catalog_changes, sync hash v1, and followed_series all stay consistent.
        reindexed_count = rebuild_book_metadata()
        self.assertEqual(reindexed_count, 2)

        with transaction() as conn, conn.cursor() as cur:
            cur.execute("SELECT b.*, p.code AS publisher_code FROM books b JOIN publishers p ON p.id = b.publisher_id")
            books_by_key = {r["source_key"]: r for r in cur.fetchall()}

            ic = books_by_key["IC8801"]
            self.assertEqual(ic["series_title"], "ONE PIECE～航海王～")
            self.assertEqual(ic["series_key"], "onepiece航海王")
            self.assertEqual(ic["volume_label"], "108")
            self.assertEqual(ic["edition_type"], "standard")
            self.assertEqual(ic["source_hash"], tongli_book.prepared()["source_hash"])

            kd = books_by_key["KADO8801"]
            self.assertEqual(kd["series_title"], "奇幻舊名")
            self.assertEqual(kd["series_key"], "奇幻正式名")
            self.assertEqual(kd["volume_label"], "3")
            self.assertEqual(kd["edition_type"], "special")
            expected_kd_payload = dict(kadokawa_book.prepared(), series_key="奇幻正式名")
            self.assertEqual(kd["source_hash"], book_content_hash(expected_kd_payload))

            cur.execute("SELECT COUNT(*) AS n FROM catalog_changes")
            changes_after = cur.fetchone()["n"]
            self.assertEqual(changes_after, changes_before + 2)

            cur.execute(
                "SELECT p.code AS publisher_code, fs.series_title, fs.normalized_series, "
                "fs.follow_scope, fs.media_type, fs.created_at "
                "FROM followed_series fs JOIN publishers p ON p.id = fs.publisher_id "
                "WHERE fs.user_id = %s ORDER BY p.code",
                (user_id,),
            )
            follows = {r["publisher_code"]: r for r in cur.fetchall()}
            self.assertEqual(len(follows), 2)
            self.assertEqual(follows["tongli"]["normalized_series"], "onepiece航海王")
            self.assertEqual(follows["tongli"]["series_title"], "ONE PIECE～航海王～")
            self.assertEqual(follows["tongli"]["follow_scope"], "all")
            self.assertEqual(follows["tongli"]["created_at"], datetime(2026, 1, 1, 0, 0, 0))
            self.assertEqual(follows["kadokawa"]["normalized_series"], "奇幻正式名")
            self.assertEqual(follows["kadokawa"]["series_title"], "奇幻正式名")
            self.assertEqual(follows["kadokawa"]["follow_scope"], "all")

        # Followed series queries match both reindexed books immediately.
        followed_list = list_series({"followed": "1"}, user_id)
        self.assertEqual(followed_list["total"], 2)
        self.assertEqual(
            {(item["publisher_code"], item["series_key"], item["follow_scope"]) for item in followed_list["items"]},
            {
                ("tongli", "onepiece航海王", "all"),
                ("kadokawa", "奇幻正式名", "all"),
            },
        )

        # Manifest stays sync hash v1 compatible and subsequent upserts see zero hash drift.
        manifest = catalog_manifest(0, 50)["items"]
        manifest_by_key = {item["source_key"]: item for item in manifest}
        self.assertEqual(manifest_by_key["IC8801"]["sync_hash_version"], SYNC_HASH_VERSION)
        self.assertEqual(manifest_by_key["IC8801"]["sync_hash"], catalog_sync_hash(tongli_book.prepared()))
        self.assertEqual(manifest_by_key["KADO8801"]["sync_hash_version"], SYNC_HASH_VERSION)
        self.assertEqual(manifest_by_key["KADO8801"]["sync_hash"], catalog_sync_hash(kadokawa_book.prepared()))
        self.assertEqual(upsert_book(tongli_book), "unchanged")
        self.assertEqual(upsert_book(kadokawa_book), "unchanged")

        # Part 3: Re-running reindex is idempotent and emits no extra catalog_changes.
        self.assertEqual(rebuild_book_metadata(), 2)
        with transaction() as conn, conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS n FROM catalog_changes")
            self.assertEqual(cur.fetchone()["n"], changes_after)

    def test_rebuild_book_metadata_keeps_valid_stable_follow_and_ambiguous_split(self):
        from app.db import transaction
        from app.models import BookRecord
        from app.repository import list_series, rebuild_book_metadata, set_series_follow, upsert_book

        with transaction() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO users (provider, provider_subject, email, display_name, role, is_active) "
                "VALUES ('google', 'sub-reindex-2', 'reindex2@example.test', 'Reindex Stable User', 'user', TRUE)"
            )
            user_id = cur.lastrowid
            cur.execute("SELECT id FROM publishers WHERE code = 'kadokawa'")
            kadokawa_id = int(cur.fetchone()["id"])
            cur.execute(
                "INSERT INTO series_aliases "
                "(publisher_id, alias_key, canonical_title, canonical_key, match_method, confidence, approved) "
                "VALUES (%s, 'oldtitle', 'New Display Title', 'stable', 'manual', 100, TRUE)",
                (kadokawa_id,),
            )

        stable_book = BookRecord(
            publisher_code="kadokawa",
            source_key="KADO-STABLE-1",
            title="Old Title (1)",
            series_title="Old Title",
            volume_label="1",
            media_type="novel",
            author="測試作者",
            release_date=date(2026, 9, 10),
            release_precision="day",
            source_url="https://www.kadokawa.com.tw/products/KADO-STABLE-1",
        )
        split_book_a = BookRecord(
            publisher_code="kadokawa",
            source_key="KADO-SPLIT-A",
            title="分拆系列甲 (1)",
            series_title="分拆系列甲",
            volume_label="1",
            media_type="novel",
            author="作者A",
            release_date=date(2026, 9, 11),
            release_precision="day",
            source_url="https://www.kadokawa.com.tw/products/KADO-SPLIT-A",
        )
        split_book_b = BookRecord(
            publisher_code="kadokawa",
            source_key="KADO-SPLIT-B",
            title="分拆系列乙 (1)",
            series_title="分拆系列乙",
            volume_label="1",
            media_type="novel",
            author="作者B",
            release_date=date(2026, 9, 12),
            release_precision="day",
            source_url="https://www.kadokawa.com.tw/products/KADO-SPLIT-B",
        )
        self.assertEqual(upsert_book(stable_book), "inserted")
        self.assertEqual(upsert_book(split_book_a), "inserted")
        self.assertEqual(upsert_book(split_book_b), "inserted")

        # User legitimately follows stable key with a display title different from series_key().
        set_series_follow(
            user_id,
            "kadokawa",
            "New Display Title",
            "novel",
            True,
            scope="all",
            series_key_value="stable",
        )

        # Simulate two books sharing a legacy key that splits into two distinct keys on reindex,
        # plus an unmatched follow row whose display title must not be used to guess a key.
        with transaction() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE books SET series_key = 'shared_legacy' "
                "WHERE source_key IN ('KADO-SPLIT-A', 'KADO-SPLIT-B')"
            )
            cur.execute(
                "INSERT INTO followed_series "
                "(user_id, publisher_id, series_title, normalized_series, follow_scope, media_type) "
                "VALUES "
                "(%s, %s, '分拆系列甲', 'shared_legacy', 'all', 'novel'), "
                "(%s, %s, 'New Display Title', 'orphan_legacy', 'future', 'novel')",
                (user_id, kadokawa_id, user_id, kadokawa_id),
            )

        self.assertEqual(rebuild_book_metadata(), 3)

        with transaction() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT source_key, series_key FROM books ORDER BY source_key"
            )
            book_keys = {r["source_key"]: r["series_key"] for r in cur.fetchall()}
            self.assertEqual(book_keys["KADO-STABLE-1"], "stable")
            self.assertEqual(book_keys["KADO-SPLIT-A"], "分拆系列甲")
            self.assertEqual(book_keys["KADO-SPLIT-B"], "分拆系列乙")

            cur.execute(
                "SELECT normalized_series, series_title, follow_scope FROM followed_series "
                "WHERE user_id = %s ORDER BY normalized_series",
                (user_id,),
            )
            follows = {r["normalized_series"]: (r["series_title"], r["follow_scope"]) for r in cur.fetchall()}
            self.assertEqual(
                follows,
                {
                    "orphan_legacy": ("New Display Title", "future"),
                    "shared_legacy": ("分拆系列甲", "all"),
                    "stable": ("New Display Title", "all"),
                },
            )

        # The valid stable follow remains visible and matched in followed series list.
        followed = list_series({"followed": "1"}, user_id)
        self.assertEqual(followed["total"], 1)
        self.assertEqual(followed["items"][0]["series_key"], "stable")
        self.assertEqual(followed["items"][0]["series_title"], "New Display Title")
        self.assertEqual(followed["items"][0]["follow_scope"], "all")

    def test_rebuild_book_metadata_preserves_collation_equivalent_follow_key(self):
        from datetime import datetime
        from app.db import transaction
        from app.models import BookRecord
        from app.repository import (
            _migrate_followed_series_in_tx,
            list_series,
            rebuild_book_metadata,
            upsert_book,
        )

        with transaction() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO users (provider, provider_subject, email, display_name, role, is_active) "
                "VALUES ('google', 'sub-reindex-3', 'reindex3@example.test', 'Collation User', 'user', TRUE)"
            )
            user_id = cur.lastrowid
            cur.execute("SELECT id FROM publishers WHERE code = 'kadokawa'")
            kadokawa_id = int(cur.fetchone()["id"])
            cur.execute(
                "INSERT INTO series_aliases "
                "(publisher_id, alias_key, canonical_title, canonical_key, match_method, confidence, approved) "
                "VALUES (%s, 'café', 'Cafe', 'cafe', 'manual', 100, TRUE)",
                (kadokawa_id,),
            )

        cafe_book = BookRecord(
            publisher_code="kadokawa",
            source_key="KADO-CAFE-1",
            title="Café (1)",
            series_title="Café",
            volume_label="1",
            media_type="novel",
            author="測試作者",
            release_date=date(2026, 10, 1),
            release_precision="day",
            source_url="https://www.kadokawa.com.tw/products/KADO-CAFE-1",
        )
        split_e1 = BookRecord(
            publisher_code="kadokawa",
            source_key="KADO-ELAN-1",
            title="分拆一 (1)",
            series_title="分拆一",
            volume_label="1",
            media_type="novel",
            author="作者1",
            release_date=date(2026, 10, 2),
            release_precision="day",
            source_url="https://www.kadokawa.com.tw/products/KADO-ELAN-1",
        )
        split_e2 = BookRecord(
            publisher_code="kadokawa",
            source_key="KADO-ELAN-2",
            title="分拆二 (1)",
            series_title="分拆二",
            volume_label="1",
            media_type="novel",
            author="作者2",
            release_date=date(2026, 10, 3),
            release_precision="day",
            source_url="https://www.kadokawa.com.tw/products/KADO-ELAN-2",
        )
        self.assertEqual(upsert_book(cafe_book), "inserted")
        self.assertEqual(upsert_book(split_e1), "inserted")
        self.assertEqual(upsert_book(split_e2), "inserted")

        original_created = datetime(2026, 1, 15, 12, 30, 0)
        split_created = datetime(2026, 1, 16, 8, 0, 0)
        with transaction() as conn, conn.cursor() as cur:
            # Force pre-reindex book key to 'café' and create a follow row on 'café'.
            # Under utf8mb4_0900_ai_ci, MySQL treats 'café' and 'cafe' as the same PK.
            cur.execute("UPDATE books SET series_key = 'café' WHERE source_key = 'KADO-CAFE-1'")
            cur.execute("UPDATE books SET series_key = 'élan' WHERE source_key = 'KADO-ELAN-1'")
            cur.execute("UPDATE books SET series_key = 'elan' WHERE source_key = 'KADO-ELAN-2'")
            cur.execute(
                "INSERT INTO followed_series "
                "(user_id, publisher_id, series_title, normalized_series, follow_scope, media_type, created_at) "
                "VALUES "
                "(%s, %s, 'Café', 'café', 'all', 'novel', %s), "
                "(%s, %s, 'Élan', 'élan', 'future', 'novel', %s)",
                (user_id, kadokawa_id, original_created, user_id, kadokawa_id, split_created),
            )
            cur.execute(
                "SELECT (normalized_series = 'cafe') AS eq FROM followed_series "
                "WHERE user_id = %s AND publisher_id = %s AND normalized_series = 'café' AND media_type = 'novel'",
                (user_id, kadokawa_id),
            )
            self.assertEqual(cur.fetchone()["eq"], 1)

        self.assertEqual(rebuild_book_metadata(), 3)

        with transaction() as conn, conn.cursor() as cur:
            cur.execute("SELECT series_key FROM books WHERE source_key = 'KADO-CAFE-1'")
            self.assertEqual(cur.fetchone()["series_key"], "cafe")

            cur.execute(
                "SELECT normalized_series, series_title, follow_scope, created_at "
                "FROM followed_series WHERE user_id = %s ORDER BY normalized_series",
                (user_id,),
            )
            follows = cur.fetchall()
            self.assertEqual(len(follows), 2)
            by_key = {row["normalized_series"]: row for row in follows}
            self.assertIn("café", by_key)
            self.assertEqual(by_key["café"]["follow_scope"], "all")
            self.assertEqual(by_key["café"]["created_at"], original_created)
            # Split across collation-equivalent old keys ('élan' and 'elan') must not move.
            self.assertIn("élan", by_key)
            self.assertEqual(by_key["élan"]["follow_scope"], "future")
            self.assertEqual(by_key["élan"]["created_at"], split_created)

            # Direct migration helper call for 'café' -> 'cafe' must also never delete the row.
            migrated = _migrate_followed_series_in_tx(
                cur,
                {(kadokawa_id, "novel", "cafe")},
                {(kadokawa_id, "novel", "café"): {"cafe"}},
                {(kadokawa_id, "novel", "café"): {"Cafe"}},
                {(kadokawa_id, "cafe"): "Cafe"},
            )
            self.assertEqual(migrated, 0)
            cur.execute(
                "SELECT follow_scope, created_at FROM followed_series "
                "WHERE user_id = %s AND publisher_id = %s AND normalized_series = 'cafe' AND media_type = 'novel'",
                (user_id, kadokawa_id),
            )
            still_present = cur.fetchone()
            self.assertIsNotNone(still_present)
            self.assertEqual(still_present["follow_scope"], "all")
            self.assertEqual(still_present["created_at"], original_created)

        followed = list_series({"followed": "1"}, user_id)
        self.assertEqual(followed["total"], 1)
        self.assertEqual(followed["items"][0]["series_key"], "cafe")
        self.assertEqual(followed["items"][0]["follow_scope"], "all")
