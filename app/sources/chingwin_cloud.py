"""Cloud-only Ching Win schedule parser and a no-database live check."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict
from datetime import date
from urllib.parse import urljoin, urlsplit

from ..models import BookRecord, detect_edition, extract_volume, infer_series_title
from .chingwin import ChingWinSource
from .chingwin_cloud_access import CHINGWIN_HOSTS, ChingwinCloudPaused, cloud_access, paused_reason
from .common import fetch_html, one_year_cutoff, parse_page, polite_pause, unique


_START = re.compile(r"類別\s*[:：]")
_FIELDS = re.compile(r"(書名|作者|書系|定價|首刷附錄|電子書)\s*[:：]")
_MONTH = re.compile(r"(20\d{2})年\s*(\d{1,2})月")


class CloudChingWinSource(ChingWinSource):
    def _collect_schedule(self, known_keys, cursor_value):
        listing = parse_page(fetch_html(self.list_url))
        urls = announcement_urls(self.list_url, listing)
        if not urls:
            raise ValueError("青文公告列表找不到可用的預定出書表")
        self.latest_cursor = urls[0]
        limit = urls.index(cursor_value) + 2 if cursor_value in urls else self.max_articles
        records = []
        for url in urls[:limit]:
            polite_pause()
            records.extend(self._parse_article(url, fetch_html(url)))
        return records

    def _parse_article(self, url: str, markup: str) -> list[BookRecord]:
        page = parse_page(markup)
        month = _MONTH.search(page.meta.get("og:title", "")) or _MONTH.search(page.flat_text)
        if not month:
            raise ValueError("青文預定表缺少年月")
        release = date(int(month[1]), int(month[2]), 1)
        records = []
        # Start a new record at each category label. Never backtrack across
        # the entire announcement when a field (e.g. e-book) is missing.
        for row in _START.split(page.flat_text)[1:]:
            category, *parts = _FIELDS.split(row)
            category = category.strip()
            if category not in ("漫畫", "小說", "輕小說"):
                continue
            fields = dict(zip(parts[::2], parts[1::2]))
            title = fields.get("書名", "").strip()
            author = fields.get("作者", "").strip()
            amount = re.match(r"\s*([0-9][0-9,]*)", fields.get("定價", ""))
            if not title or title == "書名":
                continue
            # Match the existing announcement identity so the two paths
            # reconcile the same record instead of manufacturing duplicates.
            source_key = hashlib.sha1(f"{url}|{category}|{title}|{author}".encode("utf-8")).hexdigest()
            records.append(BookRecord(
                publisher_code=self.code,
                source_key=source_key,
                title=title,
                media_type="manga" if category == "漫畫" else "novel",
                author=author or None,
                list_price=int(amount[1].replace(",", "")) if amount else None,
                release_date=release,
                release_precision="month",
                release_date_source="schedule",
                edition_type="digital" if "電子" in title else detect_edition(title),
                volume_label=extract_volume(title),
                series_title=infer_series_title(title),
                source_url=url,
            ))
        if not records:
            raise ValueError("青文預定表無法解析出任何漫畫或小說書目")
        return records

    def _with_product_rating(self, record: BookRecord) -> BookRecord:
        errors_before = len(self.errors)
        result = super()._with_product_rating(record)
        reason = paused_reason(self.code)
        if reason:
            del self.errors[errors_before:]
            raise ChingwinCloudPaused(reason)
        return result


def announcement_urls(list_url, listing) -> list[str]:
    urls = [urljoin(list_url, href) for href, text in listing.links
            if "/about-news-detail/" in href and "青文出版社" in text and "預定出書表" in text]
    return unique([url for url in urls if urlsplit(url).hostname in CHINGWIN_HOSTS])


def probe_public_cloud() -> dict:
    """Five ordinary public GETs: no DB, writes, notification or login."""
    from ..release_dates import parse_product
    source = CloudChingWinSource()
    with cloud_access():
        def get(url):
            return fetch_html(url, timeout=15, attempts=1)

        urls = announcement_urls(source.list_url, parse_page(get(source.list_url)))
        if not urls:
            raise ValueError("青文公告列表沒有可用的預定出書表")
        polite_pause()
        schedule = source._parse_article(urls[0], get(urls[0]))
        catalogs = {}
        sample = None
        for kind, base, media in source.category_urls:
            polite_pause()
            url = f"{base}?page=1"
            records, _pages = source._parse_catalog_page(url, get(url), media, one_year_cutoff())
            if not records:
                raise ValueError(f"青文 {kind} 第一頁無法解析書目")
            catalogs[kind] = {"books": len(records), "covers": sum(bool(record.cover_url) for record in records)}
            sample = sample or records[0]
        polite_pause()
        product = parse_product(source, asdict(sample), get(sample.source_url))
        if not all((product.title, product.author, product.isbn, product.cover_url, product.release_date)):
            raise ValueError("青文商品頁抽驗缺少必要欄位")
        return {"announcement": urls[0], "schedule_books": len(schedule), "catalogs": catalogs,
                "product": {"url": product.source_url, "author": bool(product.author),
                            "isbn": bool(product.isbn), "cover": bool(product.cover_url),
                            "release_date": product.release_date}}


def main() -> None:
    try:
        print(json.dumps(probe_public_cloud(), ensure_ascii=False, default=str))
    except ChingwinCloudPaused as exc:
        raise SystemExit(str(exc)) from None


if __name__ == "__main__":
    main()
