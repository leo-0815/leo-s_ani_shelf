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
