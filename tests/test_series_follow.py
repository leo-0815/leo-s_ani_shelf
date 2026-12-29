import re
import unittest
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.parse import urlparse
from app.home import home_snapshot
from app.preferences import visibility_scope
from app.repository import list_series, set_series_follow
from app.series_follow import set_follow, add_discovered_book, validate_scope
from app.notifications import collect_email_events, collect_events
from app.server import Handler


class SeriesFollowTests(unittest.TestCase):
    def test_large_series_set_insert_has_no_twenty_book_cap(self):
        # Execute the production SELECT against synthetic rows; only MySQL's
        # upsert/ignore spelling is adapted for this dependency-free SQL test.
        for size in (100, 300, 1000):
            with self.subTest(size=size), sqlite3.connect(":memory:") as db:
                db.executescript("""
                    CREATE TABLE books(id INTEGER PRIMARY KEY,publisher_id,series_key,media_type,release_status);
                    CREATE TABLE followed_series(user_id,publisher_id,normalized_series,media_type,series_title,follow_scope,
                        PRIMARY KEY(user_id,publisher_id,normalized_series,media_type));
                    CREATE TABLE wishlist_items(user_id,book_id,state,follow_series,notes,priority,
                        PRIMARY KEY(user_id,book_id));
                    CREATE TABLE collection_items(user_id,book_id);
                    INSERT INTO collection_items VALUES(42,1);
                    INSERT INTO wishlist_items VALUES(42,2,'preordered',0,'KEEP',3);
                """)
                db.executemany("INSERT INTO books VALUES(?,2,'work','novel','available')", [(i,) for i in range(1,size+1)])
                db.execute("INSERT INTO books VALUES(?,2,'work','manga','available')", (size+1,))
                class Cursor:
                    rowcount = 0
                    def execute(self, sql, values):
                        if "ON DUPLICATE KEY" in sql:
                            sql = sql.split(" ON DUPLICATE KEY")[0].replace("INSERT INTO", "INSERT OR REPLACE INTO", 1)
                        sql = sql.replace("INSERT IGNORE", "INSERT OR IGNORE").replace("%s", "?")
                        self.rowcount = db.execute(sql, values).rowcount
                cursor = Cursor()
                self.assertEqual(set_follow(cursor,42,2,"work","novel","作品",True,"all"), size-2)
                self.assertEqual(set_follow(cursor,42,2,"work","novel","作品",True,"all"), 0)
                self.assertEqual(db.execute("SELECT count(*) FROM wishlist_items WHERE user_id=42").fetchone()[0],size-1)
                self.assertEqual(db.execute("SELECT state,notes,priority FROM wishlist_items WHERE book_id=2").fetchone(),("preordered","KEEP",3))
                self.assertEqual(db.execute("SELECT count(*) FROM wishlist_items WHERE user_id<>42 OR book_id=?",(size+1,)).fetchone()[0],0)

    def test_scope_validation(self):
        self.assertEqual(validate_scope("all"), "all")
        with self.assertRaises(ValueError):
            validate_scope("bad")

    def test_all_series_keeps_type_and_account_isolation_and_preserves_wishes(self):
        cursor=MagicMock()
        cursor.rowcount=3
        self.assertEqual(set_follow(cursor,42,2,"work","novel","作品",True,"all"),3)
        sql,values=cursor.execute.call_args.args
        self.assertIn("INSERT IGNORE",sql)
        self.assertIn("b.media_type=%s",sql)
        self.assertIn("collection_items",sql)
        self.assertNotIn("release_status='scheduled'",sql)
        self.assertEqual(values,[42,2,"work","novel",42])

    def test_future_scope_only_adds_scheduled_books(self):
        cursor=MagicMock()
        set_follow(cursor,42,2,"work","manga","作品",True)
        self.assertIn("release_status='scheduled'",cursor.execute.call_args.args[0])

    def test_stop_following_never_removes_owned_or_existing_wishlist(self):
        cursor=MagicMock()
        set_follow(cursor,42,2,"work","manga","作品",False)
        self.assertEqual(cursor.execute.call_count,1)
        self.assertIn("DELETE FROM followed_series",cursor.execute.call_args.args[0])

    def test_new_discovery_respects_scope_and_media_type(self):
        cursor=MagicMock()
        add_discovered_book(cursor,9,2,"work","novel","available")
        sql,values=cursor.execute.call_args.args
        self.assertIn("fs.follow_scope='all' OR %s='scheduled'",sql)
        self.assertIn("fs.media_type=%s",sql)
        self.assertEqual(values,(9,2,"work","novel","available",9))

    @patch("app.notifications.transaction")
    def test_email_notification_query_suppresses_old_backfill_and_owned_books(self,transaction):
        cursor=transaction.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
        cursor.fetchall.return_value=[]
        collect_email_events(datetime(2026,10,1),today=date(2026,10,3))
        sql,values=cursor.execute.call_args.args
        self.assertIn("b.series_key = fs.normalized_series",sql)
        self.assertIn("b.media_type = fs.media_type",sql)
        self.assertIn("b.first_seen_at >= fs.created_at",sql)
        self.assertIn("b.release_date >= %s",sql)
        self.assertIn("collection_items",sql)
        self.assertEqual(values[0],date(2026,9,3))


class _SQLiteSeriesCursor:
    """Executes production repository/home SQL against an in-memory SQLite DB."""

    def __init__(self, db: sqlite3.Connection):
        self.db = db
        self.cursor = db.cursor()
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.cursor.close()

    def execute(self, sql: str, params=()):
        adapted = sql
        adapted = re.sub(
            r"SUBSTRING_INDEX\(GROUP_CONCAT\(b\.cover_url ORDER BY b\.release_date DESC SEPARATOR '\\n'\), '\\n', 1\)",
            "MAX(b.cover_url)",
            adapted,
        )
        if "ON DUPLICATE KEY" in adapted:
            adapted = adapted.split(" ON DUPLICATE KEY")[0].replace("INSERT INTO", "INSERT OR REPLACE INTO", 1)
        adapted = adapted.replace("INSERT IGNORE", "INSERT OR IGNORE").replace("%s", "?")
        self.cursor.execute(adapted, params)
        self.rowcount = self.cursor.rowcount
        return self.cursor

    def fetchone(self):
        row = self.cursor.fetchone()
        return dict(row) if row is not None else None

    def fetchall(self):
        return [dict(row) for row in self.cursor.fetchall()]


class FollowedSeriesListTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE publishers(id INTEGER PRIMARY KEY, code TEXT UNIQUE, name TEXT);
            CREATE TABLE books(
                id INTEGER PRIMARY KEY, publisher_id INTEGER, title TEXT, author TEXT,
                series_title TEXT, series_key TEXT, volume_label TEXT, media_type TEXT,
                edition_type TEXT, cover_url TEXT, release_date TEXT, release_precision TEXT,
                release_status TEXT, content_rating TEXT, bl_category TEXT
            );
            CREATE TABLE series_aliases(
                publisher_id INTEGER, alias_key TEXT, canonical_key TEXT, canonical_title TEXT, approved BOOLEAN
            );
            CREATE TABLE followed_series(
                user_id INTEGER, publisher_id INTEGER, normalized_series TEXT,
                media_type TEXT, series_title TEXT, follow_scope TEXT,
                PRIMARY KEY(user_id, publisher_id, normalized_series, media_type)
            );
            CREATE TABLE wishlist_items(
                user_id INTEGER, book_id INTEGER, state TEXT, follow_series BOOLEAN,
                PRIMARY KEY(user_id, book_id)
            );
            CREATE TABLE collection_items(user_id INTEGER, book_id INTEGER);
            INSERT INTO publishers VALUES(1, 'kadokawa', '台灣角川'), (2, 'tongli', '東立出版社');
        """)

        @contextmanager
        def tx():
            yield SimpleNamespace(cursor=lambda: _SQLiteSeriesCursor(self.db))
            self.db.commit()

        for target in ("app.repository.transaction", "app.home.transaction"):
            patcher = patch(target, tx)
            patcher.start()
            self.addCleanup(patcher.stop)

    def add_book(
        self,
        book_id: int,
        *,
        publisher_id: int = 1,
        series_title: str = "測試作品",
        series_key: str = "測試作品",
        media_type: str = "manga",
        volume: str = "1",
        release_date: str = "2026-10-10",
        status: str = "scheduled",
        rating: str = "general",
        bl: str = "",
        author: str = "作者甲",
    ):
        self.db.execute(
            "INSERT INTO books VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                book_id,
                publisher_id,
                f"{series_title} {volume}",
                author,
                series_title,
                series_key,
                volume,
                media_type,
                "standard",
                f"https://example.invalid/{book_id}.jpg",
                release_date,
                "day",
                status,
                rating,
                bl,
            ),
        )

    def test_empty_followed_list_and_invalid_filter_rejected(self):
        self.add_book(1, series_title="作品一", series_key="作品一")
        empty = list_series({"followed": "1"}, 42, limit=60, offset=0)
        self.assertEqual(empty["total"], 0)
        self.assertEqual(empty["items"], [])
        all_rows = list_series({}, 42, limit=60, offset=0)
        self.assertEqual(all_rows["total"], 1)
        self.assertEqual(all_rows["items"][0]["follow_scope"], "")
        with self.assertRaises(ValueError):
            list_series({"followed": "yes"}, 42)

    def test_followed_filter_runs_before_count_and_pagination(self):
        # 12 total series; user 42 follows 7 of them including the oldest ones
        # that would sit past page 1 of "all series" when limit=5.
        for i in range(1, 13):
            self.add_book(
                i,
                series_title=f"系列{i:02d}",
                series_key=f"s{i:02d}",
                release_date=f"2026-01-{i:02d}",
            )
        followed_ids = [1, 2, 3, 4, 5, 6, 7]
        for i in followed_ids:
            scope = "all" if i % 2 == 0 else "future"
            self.db.execute(
                "INSERT INTO followed_series VALUES(42, 1, ?, 'manga', ?, ?)",
                (f"s{i:02d}", f"系列{i:02d}", scope),
            )
        page1 = list_series({"followed": "1"}, 42, limit=5, offset=0)
        page2 = list_series({"followed": "1"}, 42, limit=5, offset=5)
        self.assertEqual(page1["total"], 7)
        self.assertEqual(page2["total"], 7)
        self.assertEqual(len(page1["items"]), 5)
        self.assertEqual(len(page2["items"]), 2)
        keys1 = [row["series_key"] for row in page1["items"]]
        keys2 = [row["series_key"] for row in page2["items"]]
        self.assertEqual(keys1, ["s07", "s06", "s05", "s04", "s03"])
        self.assertEqual(keys2, ["s02", "s01"])
        self.assertEqual(page1["items"][0]["follow_scope"], "future")
        self.assertEqual(page1["items"][1]["follow_scope"], "all")

    def test_same_title_distinguishes_publisher_and_media_type(self):
        self.add_book(1, publisher_id=1, series_title="同名作", series_key="同名作", media_type="manga")
        self.add_book(2, publisher_id=1, series_title="同名作", series_key="同名作", media_type="novel")
        self.add_book(3, publisher_id=2, series_title="同名作", series_key="同名作", media_type="manga")
        self.db.execute("INSERT INTO followed_series VALUES(42, 1, '同名作', 'manga', '同名作', 'future')")
        self.db.execute("INSERT INTO followed_series VALUES(42, 2, '同名作', 'manga', '同名作', 'all')")

        followed = list_series({"followed": "1"}, 42, limit=60, offset=0)
        self.assertEqual(followed["total"], 2)
        identities = {(row["publisher_code"], row["media_type"], row["follow_scope"]) for row in followed["items"]}
        self.assertEqual(identities, {("kadokawa", "manga", "future"), ("tongli", "manga", "all")})

        # Unfollow only kadokawa/manga; tongli/manga stays intact.
        set_series_follow(42, "kadokawa", "同名作", "manga", False)
        after = list_series({"followed": "1"}, 42, limit=60, offset=0)
        self.assertEqual(after["total"], 1)
        self.assertEqual((after["items"][0]["publisher_code"], after["items"][0]["media_type"], after["items"][0]["follow_scope"]),
                         ("tongli", "manga", "all"))

    def test_account_isolation_and_null_user_returns_zero(self):
        self.add_book(1, series_title="帳號甲系列", series_key="a")
        self.add_book(2, series_title="帳號乙系列", series_key="b")
        self.db.execute("INSERT INTO followed_series VALUES(42, 1, 'a', 'manga', '帳號甲系列', 'future')")
        self.db.execute("INSERT INTO followed_series VALUES(99, 1, 'b', 'manga', '帳號乙系列', 'all')")

        u42 = list_series({"followed": "1"}, 42)
        u99 = list_series({"followed": "1"}, 99)
        anon = list_series({"followed": "1"}, None)
        self.assertEqual([r["series_key"] for r in u42["items"]], ["a"])
        self.assertEqual([r["series_key"] for r in u99["items"]], ["b"])
        self.assertEqual(anon["total"], 0)
        self.assertEqual(anon["items"], [])

        all_u42 = {r["series_key"]: r for r in list_series({}, 42)["items"]}
        self.assertEqual(all_u42["a"]["follow_scope"], "future")
        self.assertEqual(all_u42["b"]["follow_scope"], "")
        self.assertFalse(all_u42["b"]["is_following"])

    def test_content_preferences_hide_without_unfollowing(self):
        self.add_book(1, series_title="一般向作", series_key="gen", rating="general", bl="")
        self.add_book(2, series_title="限制級作", series_key="r18", rating="restricted_18", bl="")
        self.add_book(3, series_title="BL作", series_key="bl", rating="general", bl="BL")
        for key, title in (("gen", "一般向作"), ("r18", "限制級作"), ("bl", "BL作")):
            self.db.execute("INSERT INTO followed_series VALUES(42, 1, ?, 'manga', ?, 'future')", (key, title))

        with visibility_scope("general"):
            general_list = list_series({"followed": "1"}, 42)
            general_home = home_snapshot(42, today=date(2026, 10, 10))
        self.assertEqual(general_list["total"], 1)
        self.assertEqual([r["series_key"] for r in general_list["items"]], ["gen"])
        self.assertEqual(general_home["counts"]["followed_series"], 1)
        # Hidden rows are NOT deleted from followed_series.
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM followed_series WHERE user_id=42").fetchone()[0], 3)

        with visibility_scope("r18"):
            r18_list = list_series({"followed": "1"}, 42)
            r18_home = home_snapshot(42, today=date(2026, 10, 10))
        self.assertEqual(r18_list["total"], 2)
        self.assertEqual(r18_home["counts"]["followed_series"], 2)

        with visibility_scope("all"):
            all_list = list_series({"followed": "1"}, 42)
            all_home = home_snapshot(42, today=date(2026, 10, 10))
        self.assertEqual(all_list["total"], 3)
        self.assertEqual(all_home["counts"]["followed_series"], 3)

    def test_stop_following_updates_list_and_home_without_deleting_wishlist_or_collection(self):
        self.add_book(1, series_title="可取消作", series_key="可取消作", status="scheduled")
        self.add_book(2, series_title="可取消作", series_key="可取消作", volume="2", status="available")
        self.db.execute("INSERT INTO wishlist_items VALUES(42, 1, 'preordered', 0)")
        self.db.execute("INSERT INTO collection_items VALUES(42, 2)")
        set_series_follow(42, "kadokawa", "可取消作", "manga", True, "all")

        self.assertEqual(list_series({"followed": "1"}, 42)["total"], 1)
        self.assertEqual(home_snapshot(42, today=date(2026, 10, 10))["counts"]["followed_series"], 1)

        set_series_follow(42, "kadokawa", "可取消作", "manga", False)
        self.assertEqual(list_series({"followed": "1"}, 42)["total"], 0)
        self.assertEqual(home_snapshot(42, today=date(2026, 10, 10))["counts"]["followed_series"], 0)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM wishlist_items WHERE user_id=42 AND book_id=1").fetchone()[0], 1)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM collection_items WHERE user_id=42 AND book_id=2").fetchone()[0], 1)

    @patch("app.server.list_series", return_value={"items": [], "total": 0})
    def test_series_route_uses_authenticated_session_user(self, mock_list):
        handler = object.__new__(Handler)
        handler._json = MagicMock()
        handler._authenticated_get(urlparse("/api/series?followed=1&user_id=99&limit=60&offset=0"),
                                   {"id": 42, "general_audience": True})
        self.assertEqual(mock_list.call_args.args[1], 42)
        self.assertEqual(mock_list.call_args.args[0].get("followed"), "1")

    def test_route_stop_follow_with_approved_alias_and_same_display_title(self):
        # Approved alias: stored series_key='stable', display title='New display title'
        # whose recomputed series_key('New display title') != 'stable'.
        # Also include another followed series 'other_key' with the exact same display title,
        # another account (user 99) following 'stable', and wishlist/collection rows to preserve.
        self.add_book(10, publisher_id=1, series_title="Old Title", series_key="stable", media_type="manga")
        self.add_book(11, publisher_id=1, series_title="New display title", series_key="other_key", media_type="manga")
        self.db.execute(
            "INSERT INTO series_aliases VALUES(1, 'oldalias', 'stable', 'New display title', 1)"
        )
        self.db.execute("INSERT INTO followed_series VALUES(42, 1, 'stable', 'manga', 'Old Title', 'future')")
        self.db.execute("INSERT INTO followed_series VALUES(42, 1, 'other_key', 'manga', 'New display title', 'all')")
        self.db.execute("INSERT INTO followed_series VALUES(99, 1, 'stable', 'manga', 'Old Title', 'future')")
        self.db.execute("INSERT INTO wishlist_items VALUES(42, 10, 'preordered', 0)")
        self.db.execute("INSERT INTO collection_items VALUES(42, 10)")

        def make_handler(user_id=42):
            h = object.__new__(Handler)
            h.headers = {"X-CSRF-Token": "csrf"}
            h.responses = []
            h._json = lambda payload, status=200, cookies=None: h.responses.append((payload, int(status)))
            h._guard_request = lambda parsed, method, user=None: True
            h._require_user = lambda *_: {"id": user_id, "role": "user", "csrf_token": "csrf", "general_audience": True}
            h._require_csrf = lambda user: True
            return h

        # Before stop: GET /api/series?followed=1 shows both series, with 'New display title' + 'stable'.
        get_before = make_handler(42)
        get_before._authenticated_get(urlparse("/api/series?followed=1&limit=60&offset=0"), {"id": 42, "general_audience": True})
        before_series = get_before.responses[-1][0]
        self.assertEqual(before_series["total"], 2)
        by_key = {row["series_key"]: row for row in before_series["items"]}
        self.assertEqual(by_key["stable"]["series_title"], "New display title")
        self.assertEqual(by_key["other_key"]["series_title"], "New display title")

        home_before = make_handler(42)
        home_before._authenticated_get(urlparse("/api/home"), {"id": 42, "general_audience": True})
        self.assertEqual(home_before.responses[-1][0]["counts"]["followed_series"], 2)

        # POST /api/series/follow with series_key='stable' stops ONLY 'stable' for user 42.
        post_stop = make_handler(42)
        post_stop.path = "/api/series/follow"
        post_stop._body = lambda: {
            "publisher": "kadokawa",
            "series_title": "New display title",
            "series_key": "stable",
            "media_type": "manga",
            "following": False,
        }
        post_stop.do_POST()
        self.assertEqual(post_stop.responses[-1], ({"ok": True}, 200))

        # After stop: list_series and home count both update; 'other_key', user 99, wishlist, collection remain.
        get_after = make_handler(42)
        get_after._authenticated_get(urlparse("/api/series?followed=1&limit=60&offset=0"), {"id": 42, "general_audience": True})
        after_series = get_after.responses[-1][0]
        self.assertEqual(after_series["total"], 1)
        self.assertEqual([row["series_key"] for row in after_series["items"]], ["other_key"])

        home_after = make_handler(42)
        home_after._authenticated_get(urlparse("/api/home"), {"id": 42, "general_audience": True})
        self.assertEqual(home_after.responses[-1][0]["counts"]["followed_series"], 1)

        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM followed_series WHERE user_id=99 AND normalized_series='stable'").fetchone()[0], 1)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM wishlist_items WHERE user_id=42 AND book_id=10").fetchone()[0], 1)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM collection_items WHERE user_id=42 AND book_id=10").fetchone()[0], 1)

    def test_legacy_stop_follow_without_series_key_resolves_unique_alias_and_normal_series(self):
        self.add_book(20, publisher_id=1, series_title="Old Title", series_key="stable", media_type="novel")
        self.add_book(21, publisher_id=2, series_title="一般系列", series_key="一般系列", media_type="manga")
        self.db.execute(
            "INSERT INTO series_aliases VALUES(1, 'oldalias', 'stable', 'New display title', 1)"
        )
        self.db.execute("INSERT INTO followed_series VALUES(42, 1, 'stable', 'novel', 'Old Title', 'future')")
        self.db.execute("INSERT INTO followed_series VALUES(42, 2, '一般系列', 'manga', '一般系列', 'future')")

        # Legacy client omits series_key: resolves unique approved alias by canonical_title.
        set_series_follow(42, "kadokawa", "New display title", "novel", False)
        # Legacy client omits series_key on normal series: stops cleanly.
        set_series_follow(42, "tongli", "一般系列", "manga", False)

        self.assertEqual(list_series({"followed": "1"}, 42)["total"], 0)
        self.assertEqual(home_snapshot(42, today=date(2026, 10, 10))["counts"]["followed_series"], 0)

    def test_follow_verifies_existing_books_supports_scope_change_and_stops_orphan(self):
        self.add_book(30, publisher_id=1, series_title="既有作品", series_key="existing", media_type="manga", volume="1", status="scheduled")
        self.add_book(31, publisher_id=1, series_title="既有作品", series_key="existing", media_type="manga", volume="2", status="available")
        self.add_book(32, publisher_id=1, series_title="Old Alias Title", series_key="alias_stable", media_type="manga", volume="1", status="scheduled")
        self.db.execute("INSERT INTO series_aliases VALUES(1, 'oldkey', 'alias_stable', 'Alias Display', 1)")
        # Orphaned follow rows with no matching books left in catalog.
        self.db.execute("INSERT INTO followed_series VALUES(42, 1, 'orphan_key', 'novel', '舊孤立系列', 'future')")
        self.db.execute("INSERT INTO followed_series VALUES(99, 1, 'orphan_key', 'novel', '舊孤立系列', 'future')")
        self.db.execute("INSERT INTO collection_items VALUES(42, 31)")

        def post_follow(body, user_id=42):
            h = object.__new__(Handler)
            h.headers = {"X-CSRF-Token": "csrf"}
            h.responses = []
            h._json = lambda payload, status=200, cookies=None: h.responses.append((payload, int(status)))
            h._guard_request = lambda parsed, method, user=None: True
            h._require_user = lambda *_: {"id": user_id, "role": "user", "csrf_token": "csrf", "general_audience": True}
            h._require_csrf = lambda user: True
            h.path = "/api/series/follow"
            h._body = lambda: body
            h.do_POST()
            return h.responses[-1]

        # 1. Media mismatch (novel when only manga exists) -> rejected with 400, no follow or wishlist written.
        payload, status = post_follow({
            "publisher": "kadokawa", "series_title": "既有作品", "series_key": "existing",
            "media_type": "novel", "following": True, "scope": "future",
        })
        self.assertEqual(status, 400)
        self.assertIn("找不到", payload["error"])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM followed_series WHERE user_id=42 AND normalized_series='existing'").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM wishlist_items WHERE user_id=42").fetchone()[0], 0)

        # 2. Unknown series_key and unknown legacy title -> rejected with 400.
        payload, status = post_follow({
            "publisher": "kadokawa", "series_title": "不存在", "series_key": "unknown_key",
            "media_type": "manga", "following": True, "scope": "all",
        })
        self.assertEqual(status, 400)
        self.assertIn("找不到", payload["error"])
        payload, status = post_follow({
            "publisher": "kadokawa", "series_title": "不存在系列",
            "media_type": "manga", "following": True, "scope": "future",
        })
        self.assertEqual(status, 400)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM followed_series WHERE user_id=42 AND normalized_series IN ('unknown_key', '不存在系列')").fetchone()[0], 0)

        # 3. Valid follow with stable series_key succeeds and updates scope from future -> all.
        self.assertEqual(post_follow({
            "publisher": "kadokawa", "series_title": "既有作品", "series_key": "existing",
            "media_type": "manga", "following": True, "scope": "future",
        }), ({"ok": True}, 200))
        self.assertEqual(
            self.db.execute("SELECT follow_scope FROM followed_series WHERE user_id=42 AND normalized_series='existing' AND media_type='manga'").fetchone()[0],
            "future",
        )
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM wishlist_items WHERE user_id=42 AND book_id=30").fetchone()[0], 1)

        self.assertEqual(post_follow({
            "publisher": "kadokawa", "series_title": "既有作品", "series_key": "existing",
            "media_type": "manga", "following": True, "scope": "all",
        }), ({"ok": True}, 200))
        self.assertEqual(
            self.db.execute("SELECT follow_scope FROM followed_series WHERE user_id=42 AND normalized_series='existing' AND media_type='manga'").fetchone()[0],
            "all",
        )
        # Already-owned book 31 stays skipped by set_follow; book 30 remains in wishlist.
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM wishlist_items WHERE user_id=42 AND book_id=31").fetchone()[0], 0)

        # 4. Legacy client without series_key still resolves unique approved alias on follow, and rejects wrong media.
        self.assertEqual(post_follow({
            "publisher": "kadokawa", "series_title": "Alias Display",
            "media_type": "manga", "following": True, "scope": "future",
        }), ({"ok": True}, 200))
        self.assertEqual(
            self.db.execute("SELECT COUNT(*) FROM followed_series WHERE user_id=42 AND normalized_series='alias_stable' AND media_type='manga'").fetchone()[0],
            1,
        )
        _, alias_bad_media_status = post_follow({
            "publisher": "kadokawa", "series_title": "Alias Display",
            "media_type": "novel", "following": True, "scope": "future",
        })
        self.assertEqual(alias_bad_media_status, 400)

        # 5. Stopping an orphaned follow succeeds without requiring books to exist,
        # and does not touch user 99, other follows, wishlist, or collection.
        self.assertEqual(post_follow({
            "publisher": "kadokawa", "series_title": "舊孤立系列", "series_key": "orphan_key",
            "media_type": "novel", "following": False,
        }), ({"ok": True}, 200))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM followed_series WHERE user_id=42 AND normalized_series='orphan_key'").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM followed_series WHERE user_id=99 AND normalized_series='orphan_key'").fetchone()[0], 1)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM followed_series WHERE user_id=42 AND normalized_series='existing'").fetchone()[0], 1)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM wishlist_items WHERE user_id=42 AND book_id=30").fetchone()[0], 1)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM collection_items WHERE user_id=42 AND book_id=31").fetchone()[0], 1)
