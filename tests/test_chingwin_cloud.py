from contextlib import ExitStack
from datetime import date
from hashlib import sha1
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from urllib.error import HTTPError

from app.sources.chingwin_cloud import CloudChingWinSource, announcement_urls
from app.sources.chingwin_cloud_access import ChingwinCloudPaused, cloud_access, verify_response
from app.sources.common import fetch_html, parse_page


CHINGWIN = "https://www.ching-win.com.tw"


class ChingwinCloudTests(TestCase):
    def test_each_release_row_is_independent_even_without_ebook_field(self):
        url = CHINGWIN + "/about-news-detail/214"
        page = """
          <h1>青文出版社 2027年1月預定出書表</h1>
          <p>類別：漫畫 書名：測試書(01) 作者：作家甲 書系：BOY 定價：140 首刷附錄：無</p>
          <p>類別：輕小說 書名：測試小說(02) 作者：作家乙 書系：其他 定價：1,200 首刷附錄：無 電子書：有</p>
          <p>類別：周邊 書名：不收錄 作者：某某 書系：無 定價：200 首刷附錄：無</p>
        """
        first, second = CloudChingWinSource()._parse_article(url, page)
        self.assertEqual(first.source_key, sha1(f"{url}|漫畫|測試書(01)|作家甲".encode()).hexdigest())
        self.assertEqual((first.author, first.list_price, first.media_type), ("作家甲", 140, "manga"))
        self.assertEqual((second.author, second.list_price, second.media_type), ("作家乙", 1200, "novel"))
        self.assertEqual(first.release_date, date(2027, 1, 1))
        self.assertEqual(first.release_precision, "month")

    def test_announcement_links_are_official_and_deduplicated(self):
        page = parse_page("""
          <a href="/about-news-detail/214">青文出版社 1月預定出書表</a>
          <a href="/about-news-detail/214">青文出版社 1月預定出書表</a>
          <a href="https://example.test/about-news-detail/1">青文出版社 1月預定出書表</a>
        """)
        self.assertEqual(announcement_urls(CHINGWIN, page), [CHINGWIN + "/about-news-detail/214"])

    def test_block_stops_chingwin_immediately_without_affecting_other_publishers(self):
        for code in (403, 429):
            with self.subTest(code=code):
                error = HTTPError(CHINGWIN, code, "blocked", {}, None)
                with cloud_access() as access, patch("urllib.request.urlopen", side_effect=error) as opener:
                    for url in (CHINGWIN, CHINGWIN + "/product-detail/2"):
                        with self.assertRaises(ChingwinCloudPaused):
                            fetch_html(url)
                    opener.assert_called_once()
                    self.assertIn(str(code), access.reason)
                    with self.assertRaisesRegex(RuntimeError, "HTTP"):
                        fetch_html("https://example.test", attempts=1)
                    self.assertEqual(opener.call_count, 2)
                with patch("urllib.request.urlopen", side_effect=error):
                    with self.assertRaisesRegex(RuntimeError, "HTTP") as outside:
                        fetch_html(CHINGWIN, attempts=1)
                    self.assertNotIsInstance(outside.exception, ChingwinCloudPaused)

    def test_verification_markup_is_not_an_empty_catalog(self):
        for headers, body in (({"cf-mitigated": "challenge"}, b""),
                              ({}, b"<html><title>Just a moment...</title></html>")):
            with cloud_access() as access, self.assertRaises(ChingwinCloudPaused):
                verify_response(access, headers, body)

    def test_crawler_preserves_chingwin_cursor_and_runs_next_publisher(self):
        from app import crawler

        other = SimpleNamespace(name="Other", code="spp", collect=lambda **kw: [])
        with cloud_access() as access, ExitStack() as stack:
            def blocked(*args, **kwargs):
                access.pause("HTTP 403")

            collect = stack.enter_context(patch.object(
                CloudChingWinSource, "collect_batches", autospec=True, side_effect=blocked))
            stack.enter_context(patch.dict(crawler.SOURCES, {"spp": lambda: other}))
            mocks = {name: stack.enter_context(patch.object(crawler, name, return_value=value))
                     for name, value in {
                         "_start_job": None, "get_sync_state": {}, "known_source_keys": set(),
                         "_write_records": 0, "max_source_release_date": None, "save_sync_state": None,
                         "_mark_source": None, "_refresh_known_releases": None, "_finish_job": None,
                     }.items()}
            crawler._run_job(1, "scheduled", source_codes=("chingwin", "spp"))
            collect.assert_called_once()
            self.assertEqual([call.args[0] for call in mocks["save_sync_state"].call_args_list], ["spp"])
            self.assertIs(mocks["_refresh_known_releases"].call_args.args[0], other)
            self.assertEqual(mocks["_finish_job"].call_args.args[1:3], ("completed", {
                "discovered": 0, "inserted": 0, "updated": 0, "skipped": 0, "errors": 0,
            }))

    def test_rate_limit_does_not_mark_product_grade_unknown(self):
        from app import rating_enrichment
        row = {"id": 1, "publisher_code": "chingwin", "source_key": "101018X108",
               "source_url": CHINGWIN + "/product-detail/101018X108"}
        error = HTTPError(row["source_url"], 429, "limited", {}, None)
        with cloud_access(), patch("urllib.request.urlopen", side_effect=error), \
                patch.object(rating_enrichment, "save_result") as save:
            with self.assertRaises(ChingwinCloudPaused):
                rating_enrichment.check_book(row)
        save.assert_not_called()

    def test_recent_retry_defers_claim_without_starting_another_chingwin_fetch(self):
        from app import recent_recheck as recent

        row = {"publisher_code": "chingwin", "source_url": CHINGWIN + "/product-detail/101018X108"}
        with cloud_access() as access, ExitStack() as stack:
            def claim(code, now):
                return row if code == "chingwin" else None

            stack.enter_context(patch.object(recent, "claim_product", side_effect=claim))
            fetch = stack.enter_context(patch.object(recent, "fetch_product",
                                                      side_effect=lambda *a: access.pause("HTTP 429")))
            finish = stack.enter_context(patch.object(recent, "finish_product"))
            claim_scan = stack.enter_context(patch.object(recent, "claim_scan", return_value=False))
            stack.enter_context(patch.object(recent, "backlog", return_value={"pending": 1, "oldest_days": 0}))
            result = recent.run_recent_rechecks(sources=("chingwin", "spp"))
            fetch.assert_called_once()
            finish.assert_called_once_with(row, error="HTTP 429")
            self.assertEqual(claim_scan.call_args.args[0], "spp")
            self.assertEqual(result["chingwin"]["scan"], "access_paused")
            self.assertEqual(recent.recheck_failure_summary(result), "")
