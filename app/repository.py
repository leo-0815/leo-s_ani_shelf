from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

from .db import transaction
from .preferences import visible_book_sql, visible_publisher_sql, publisher_visible
from .models import (
    CONTENT_RATINGS,
    BookRecord,
    book_content_hash,
    SYNC_HASH_VERSION,
    catalog_sync_hash,
    detect_edition,
    extract_volume,
    infer_series_title,
    normalize_content_rating,
    normalize_text,
)
from .series import canonical_series_title, series_key


BOOK_FIELDS = (
    "title",
    "normalized_title",
    "series_title",
    "series_key",
    "volume_label",
    "edition_type",
    "media_type",
    "content_rating",
    "rating_raw",
    "rating_source",
    "rating_confidence",
    "rating_checked_at",
    "rating_parser_version",
    "bl_category",
    "author",
    "isbn",
    "cover_url",
    "list_price",
    "release_date",
    "release_precision",
    "release_status",
    "release_date_source",
    "release_checked_at",
    "source_url",
    "source_hash",
)
HISTORY_FIELDS = ("title", "release_date", "release_precision", "release_status")
RATING_FIELDS = ("content_rating", "rating_raw", "rating_source", "rating_confidence")
CHANGE_ORIGINS = {"crawler", "cloud_pull", "sync_upload", "manual"}


def serialize_row(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    result: dict[str, Any] = {}
    for key, value in row.items():
        if isinstance(value, (date, datetime)):
            result[key] = value.isoformat()
        else:
            result[key] = value
    if "series_follow_scope" in result:
        result["series_following"] = bool(result["series_follow_scope"])
    if "release_status" in result:
        from .release_display import release_display
        result.update(release_display(result))
    return result


def get_publisher_id(connection: Any, code: str) -> int:
    with connection.cursor() as cursor:
        cursor.execute("SELECT id FROM publishers WHERE code = %s", (code,))
        row = cursor.fetchone()
    if not row:
        raise ValueError(f"未知出版社：{code}")
    return int(row["id"])


def upsert_book(record: BookRecord, *, change_origin: str = "crawler") -> str:
    if change_origin not in CHANGE_ORIGINS:
        raise ValueError("無效的書目異動來源")
    data = record.prepared()
    with transaction() as connection:
        publisher_id = get_publisher_id(connection, record.publisher_code)
        with connection.cursor() as cursor:
            if record.publisher_code in {"chingwin", "tongli"}:
                # Serialize this publisher's identity lookup + insert, including
                # concurrent crawler and catalog-sync uploads with different keys.
                cursor.execute("SELECT id FROM publishers WHERE id = %s FOR UPDATE", (publisher_id,))
                cursor.fetchone()
            _apply_series_alias_to_data(cursor, publisher_id, data)
            cursor.execute(
                "SELECT * FROM books WHERE publisher_id = %s AND source_key = %s FOR UPDATE",
                (publisher_id, record.source_key),
            )
            existing = cursor.fetchone()
            migrate_source_key = False
            identity_method = "exact_key"
            if existing is None and record.publisher_code == "chingwin":
                from .book_identity import (resolve_alias, find_chingwin_match, chingwin_source_kind,
                                            chingwin_product_id, compatible)
                existing = resolve_alias(cursor, publisher_id, record.source_key)
                identity_method = "source_alias"
                if existing is not None and not compatible(existing, data):
                    raise ValueError("書目來源對應的卷次或版本不符，需人工確認")
                if existing is None:
                    existing = find_chingwin_match(cursor, publisher_id, data)
                    identity_method = "unique_identity"
                migrate_source_key = (existing is not None
                                      and chingwin_source_kind(data) == "product"
                                      and data["source_key"] == chingwin_product_id(data)
                                      and existing["source_key"] != data["source_key"]
                                      and (chingwin_source_kind(existing) != "product"
                                           or chingwin_product_id(existing) == chingwin_product_id(data)))
            if existing is None and record.publisher_code == "tongli":
                from .book_identity import compatible, remember_alias, resolve_alias

                schedule = _is_tongli_schedule(data)
                if schedule:
                    existing = resolve_alias(cursor, publisher_id, record.source_key)
                    if existing is not None and not compatible(existing, data):
                        raise ValueError("東立排程對應的卷次、版本或書號不符，需人工確認")
                if existing is None:
                    existing = _find_tongli_matching_row(cursor, publisher_id, data)
                    if existing is not None:
                        # Keep the plan key even after the BD key becomes canonical.
                        remember_alias(cursor, publisher_id, int(existing["id"]),
                                       data if schedule else existing, "unique_identity",
                                       source_kind="schedule")
                if existing is not None and schedule:
                    cursor.execute(
                        "UPDATE books SET last_seen_at = CURRENT_TIMESTAMP WHERE id = %s",
                        (existing["id"],),
                    )
                    return "unchanged"
                migrate_source_key = existing is not None
            if existing is None:
                columns = ", ".join(("publisher_id", "source_key", *BOOK_FIELDS))
                placeholders = ", ".join(["%s"] * (2 + len(BOOK_FIELDS)))
                values = [publisher_id, record.source_key, *[data[field] for field in BOOK_FIELDS]]
                cursor.execute(
                    f"INSERT INTO books ({columns}) VALUES ({placeholders})",
                    values,
                )
                book_id = int(cursor.lastrowid)
                if record.publisher_code == "chingwin":
                    from .book_identity import remember_alias
                    remember_alias(cursor, publisher_id, book_id, data, "inserted")
                from .series_follow import add_discovered_book
                add_discovered_book(cursor, book_id, publisher_id, data.get("series_key") or "",
                                    data["media_type"], data["release_status"], cloud=True)
                _record_catalog_change(
                    cursor,
                    book_id,
                    "inserted",
                    data["source_hash"],
                    change_origin,
                    ("*",),
                )
                return "inserted"

            if record.publisher_code == "chingwin":
                from .book_identity import remember_alias, chingwin_product_id
                old_product_id, new_product_id = chingwin_product_id(existing), chingwin_product_id(data)
                if old_product_id and new_product_id and old_product_id != new_product_id:
                    raise ValueError("書目來源對應的商品碼不符，需人工確認")
                remember_alias(cursor, publisher_id, int(existing["id"]), existing, "canonical")
                remember_alias(cursor, publisher_id, int(existing["id"]), data, identity_method)
            write_data = (
                _sync_write_data(existing, data)
                if change_origin in {"cloud_pull", "sync_upload"}
                else _crawler_write_data(existing, data, listing_only=_tohan_listing_record(record),
                                         preserve_tohan_type=record.publisher_code == 'tohan')
            )
            if record.publisher_code == "chingwin" and not migrate_source_key:
                write_data["source_key"] = existing["source_key"]
            write_data["source_hash"] = book_content_hash(write_data)
            if existing["source_hash"] == write_data["source_hash"]:
                from .release_dates import parse_checked_at

                cursor.execute(
                    "UPDATE books SET last_seen_at = CURRENT_TIMESTAMP, release_checked_at = %s, "
                    "rating_checked_at = %s, rating_parser_version = %s, bl_category = %s WHERE id = %s",
                    (write_data.get("release_checked_at"), write_data.get("rating_checked_at"),
                     write_data.get("rating_parser_version"), write_data.get("bl_category"), existing["id"]),
                )
                rating_confirmation_changed = any(
                    existing.get(field) != write_data.get(field)
                    for field in ("rating_checked_at", "rating_parser_version", "bl_category")
                )
                release_confirmation_changed = (
                    parse_checked_at(existing.get("release_checked_at"))
                    != parse_checked_at(write_data.get("release_checked_at"))
                )
                if rating_confirmation_changed or release_confirmation_changed:
                    confirmation_fields: list[str] = []
                    if rating_confirmation_changed:
                        confirmation_fields.append("rating_confirmation")
                    if release_confirmation_changed:
                        confirmation_fields.append("release_checked_at")
                    change_type = (
                        "rating"
                        if rating_confirmation_changed and not release_confirmation_changed
                        else "updated"
                    )
                    _record_catalog_change(
                        cursor,
                        int(existing["id"]),
                        change_type,
                        write_data["source_hash"],
                        change_origin,
                        confirmation_fields,
                    )
                return "unchanged"

            for field in HISTORY_FIELDS:
                old = existing.get(field)
                new = write_data.get(field)
                if old != new:
                    cursor.execute(
                        "INSERT INTO release_history (book_id, field_name, old_value, new_value) "
                        "VALUES (%s, %s, %s, %s)",
                        (existing["id"], field, _as_text(old), _as_text(new)),
                    )
            assignments = ", ".join(f"{field} = %s" for field in BOOK_FIELDS)
            if migrate_source_key:
                assignments = f"source_key = %s, {assignments}"
                values = [
                    record.source_key,
                    *[write_data[field] for field in BOOK_FIELDS],
                    existing["id"],
                ]
            else:
                values = [*[write_data[field] for field in BOOK_FIELDS], existing["id"]]
            cursor.execute(
                f"UPDATE books SET {assignments}, last_seen_at = CURRENT_TIMESTAMP WHERE id = %s",
                values,
            )
            changed_fields = [
                field for field in BOOK_FIELDS if existing.get(field) != write_data.get(field)
            ]
            if migrate_source_key:
                changed_fields.insert(0, "source_key")
            _record_catalog_change(
                cursor,
                int(existing["id"]),
                "updated",
                write_data["source_hash"],
                change_origin,
                changed_fields,
            )
            return "updated"


def _apply_series_alias_to_data(
    cursor: Any,
    publisher_id: int,
    data: dict[str, Any],
) -> None:
    if not data.get("series_key"):
        return
    cursor.execute(
        "SELECT canonical_key FROM series_aliases WHERE publisher_id = %s "
        "AND alias_key = %s AND approved = TRUE",
        (publisher_id, data["series_key"]),
    )
    alias = cursor.fetchone()
    if alias:
        data["series_key"] = alias["canonical_key"]


def _tohan_listing_record(record: BookRecord) -> bool:
    from .sources.tohan_public import ListingRecord
    return isinstance(record, ListingRecord)


def _crawler_write_data(existing: dict[str, Any], data: dict[str, Any], *, listing_only: bool = False,
                        preserve_tohan_type: bool = False) -> dict[str, Any]:
    """Keep an administrator's rating while still accepting fresh publisher metadata."""
    result = dict(data)
    # Tohan public cards contain no authoritative type/author/ISBN/date/rating.
    # Fill a missing cover/type only; a later detail upgrades the same source ID.
    sparse_tohan = (data.get('media_type') == 'unknown' and not data.get('isbn')
                    and not data.get('author') and not data.get('release_checked_at')
                    and not data.get('rating_checked_at'))
    if data.get("publisher_code") == "tohan" and (listing_only or sparse_tohan):
        for field in BOOK_FIELDS:
            if (field == 'media_type' and listing_only and existing.get(field) == 'unknown'
                    and data.get(field) in {'manga','novel'}):
                continue
            if field != "cover_url" or existing.get(field):
                result[field] = existing.get(field)
        result['normalized_title'] = normalize_text(result.get('title') or '').casefold()
    elif data.get('publisher_code') == 'tohan':
        # A real, readable product can enrich a typed listing seed even when its
        # own monthly category does not distinguish manga from light novels.
        if result.get('media_type') == 'unknown' and existing.get('media_type') in {'manga','novel'}:
            result['media_type'] = existing['media_type']
        for field in ('author','isbn','cover_url','list_price'):
            if result.get(field) in {None, ''} and existing.get(field) not in {None, ''}:
                result[field] = existing[field]
    if (preserve_tohan_type and data.get('publisher_code') == 'tohan'
            and existing.get('media_type') in {'manga','novel'}
            and result.get('media_type') in {'manga','novel'}):
        # Legacy misclassification needs a reviewed migration of series follows,
        # not a silent category move during an unrelated date/detail refresh.
        result['media_type'] = existing['media_type']
    if data.get("publisher_code") == "chingwin":
        from .book_identity import merge_chingwin_metadata
        result = merge_chingwin_metadata(existing, result)
    from .release_dates import merge_release_fields
    result = merge_release_fields(existing, result)
    from .rating_merge import merge_rating_fields
    result = merge_rating_fields(existing, result)
    # Missing tags / older clients cannot clear an explicit official BL category.
    if not result.get("bl_category") and existing.get("bl_category"):
        result["bl_category"] = existing.get("bl_category")
    from urllib.parse import urlsplit
    schedule_url = urlsplit(str(data.get("source_url") or ""))
    spp_schedule = (data.get("publisher_code") == "spp" and
                    schedule_url.hostname == "event.spp.com.tw" and
                    schedule_url.path == "/event/publish.aspx")
    if spp_schedule or "docs.google.com/spreadsheets/" in str(data.get("source_url") or ""):
        for field in ("author", "isbn", "cover_url", "list_price", *RATING_FIELDS):
            if result.get(field) in {None, "", "unknown", 0}:
                result[field] = existing.get(field)
    if existing.get("rating_locked"):
        for field in RATING_FIELDS:
            result[field] = existing.get(field)
    return result


def _sync_write_data(existing: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
    """Merge a peer catalog without letting sparse rows erase richer metadata."""
    result = _crawler_write_data(existing, data)
    nullable_fields = {
        "series_title",
        "series_key",
        "volume_label",
        "author",
        "isbn",
        "cover_url",
        "list_price",
        "release_date",
    }
    unknown_fields = {
        "media_type",
        "release_precision",
        "release_status",
    }
    for field in nullable_fields:
        if result.get(field) in {None, ""} and existing.get(field) not in {None, ""}:
            result[field] = existing.get(field)
    for field in unknown_fields:
        if result.get(field) == "unknown" and existing.get(field) not in {None, "", "unknown"}:
            result[field] = existing.get(field)
    if result.get("content_rating") == existing.get("content_rating"):
        result["rating_confidence"] = max(
            int(result.get("rating_confidence") or 0),
            int(existing.get("rating_confidence") or 0),
        )
    return result


def _record_catalog_change(
    cursor: Any,
    book_id: int,
    change_type: str,
    source_hash: str,
    change_origin: str,
    changed_fields: list[str] | tuple[str, ...],
) -> None:
    cursor.execute(
        "INSERT INTO catalog_changes "
        "(book_id, change_type, change_origin, source_hash, changed_fields) "
        "VALUES (%s, %s, %s, %s, %s)",
        (
            book_id,
            change_type,
            change_origin,
            source_hash,
            ",".join(changed_fields)[:500] or "*",
        ),
    )


def set_book_rating(
    book_id: int,
    content_rating: str,
    *,
    raw_label: str = "",
    locked: bool = True,
) -> bool:
    """Set an administrator rating and emit the same change feed used by sync."""
    normalized = normalize_content_rating(content_rating)
    if content_rating not in CONTENT_RATINGS or normalized != content_rating:
        raise ValueError("無效的內容分級")
    raw_value = normalize_text(raw_label)[:100] or None
    confidence = 0 if normalized == "unknown" else 100
    with transaction() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT id, source_hash, content_rating, rating_raw, rating_source, "
                "rating_confidence, rating_locked FROM books WHERE id = %s FOR UPDATE",
                (book_id,),
            )
            existing = cursor.fetchone()
            if not existing:
                raise KeyError("找不到書籍")
            desired = {
                "content_rating": normalized,
                "rating_raw": raw_value,
                "rating_source": "manual",
                "rating_confidence": confidence,
                "rating_locked": bool(locked),
            }
            changed_fields = [
                field for field, value in desired.items() if existing.get(field) != value
            ]
            if not changed_fields:
                return False
            cursor.execute(
                "UPDATE books SET content_rating = %s, rating_raw = %s, "
                "rating_source = 'manual', rating_confidence = %s, rating_locked = %s "
                "WHERE id = %s",
                (normalized, raw_value, confidence, bool(locked), book_id),
            )
            _record_catalog_change(
                cursor,
                book_id,
                "rating",
                str(existing["source_hash"]),
                "manual",
                changed_fields,
            )
    return True


def _as_text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return str(value)


def _is_tongli_schedule(data: dict[str, Any]) -> bool:
    return "tongli.com.tw/Search1.aspx" in str(data.get("source_url") or "")


def _find_tongli_matching_row(
    cursor: Any,
    publisher_id: int,
    data: dict[str, Any],
) -> dict[str, Any] | None:
    """Join undated official plans to the eventual stable BD product record."""
    cursor.execute(
        "SELECT * FROM books WHERE publisher_id = %s AND media_type = %s "
        "AND edition_type = %s AND (normalized_title = %s OR "
        "(series_key = %s AND volume_label <> '' AND volume_label = %s)) "
        "FOR UPDATE",
        (
            publisher_id,
            data["media_type"],
            data["edition_type"],
            data["normalized_title"],
            data.get("series_key"),
            data.get("volume_label"),
        ),
    )
    from .book_identity import compatible
    candidates = cursor.fetchall()
    stable = [row for row in candidates if not str(row.get("source_key") or "").startswith("planned:")]
    if _is_tongli_schedule(data):
        matches = [row for row in stable if compatible(row, data)]
        return matches[0] if len(matches) == 1 else None
    planned = [
        row
        for row in candidates
        if str(row.get("source_key") or "").startswith("planned:") and compatible(row, data)
    ]
    if len(planned) != 1:
        return None
    # A leftover plan might already belong to a known SKU. Compare the known
    # product against the plan, not the incoming SKU: the two SKUs themselves
    # can have different ISBNs while an ISBN-less plan could describe either.
    return None if any(compatible(row, planned[0]) for row in stable) else planned[0]


def list_books(
    filters: dict[str, str], user_id: int, limit: int = 100, offset: int = 0
) -> dict[str, Any]:
    if filters.get("collection") == "1":
        from .collection import list_collection
        return list_collection(user_id, filters, limit, offset, cloud=True)
    where: list[str] = []
    values: list[Any] = []
    for term in search_terms(filters.get("q", "")):
        like = f"%{term}%"
        isbn_term = term.replace("-", "") if term.replace("-", "").isalnum() else term
        where.append("(b.title LIKE %s OR b.author LIKE %s OR b.isbn LIKE %s OR b.series_title LIKE %s)")
        values.extend([like, like, f"%{isbn_term}%", like])
    if filters.get("status") == "scheduled_undated":
        where.append("b.release_status = 'scheduled' AND b.release_date IS NULL")
    from .filters import add_publisher_filter
    add_publisher_filter(filters, where, values)
    for key, column in (
        ("media_type", "b.media_type"),
        ("edition", "b.edition_type"),
        ("wishlist_state", "w.state"),
    ):
        if filters.get(key):
            where.append(f"{column} = %s")
            values.append(filters[key])
    if filters.get("status") and filters["status"] != "scheduled_undated":
        where.append("b.release_status = %s")
        values.append(filters["status"])
    if filters.get("wishlist") == "1":
        where.append("w.book_id IS NOT NULL")
    if filters.get("collection") == "1":
        where.append("w.state = 'purchased'")
    if filters.get("owned_format"):
        if filters["owned_format"] not in {"paper", "digital", "both"}:
            raise ValueError("無效的收藏格式")
        where.append("w.owned_format = %s")
        values.append(filters["owned_format"])
    if filters.get("date_from"):
        where.append("b.release_date >= %s")
        values.append(date.fromisoformat(filters["date_from"]))
    if filters.get("date_to"):
        where.append("b.release_date <= %s")
        values.append(date.fromisoformat(filters["date_to"]))
    missing = filters.get("missing")
    if missing == "author":
        where.append("(b.author IS NULL OR b.author = '')")
    elif missing == "isbn":
        where.append("(b.isbn IS NULL OR b.isbn = '')")
    elif missing == "date":
        where.append("b.release_date IS NULL")
    elif missing == "type":
        where.append("b.media_type = 'unknown'")
    elif missing == "suspicious_date":
        where.append("b.release_date < '2010-01-01'")
    clause = " WHERE " + " AND ".join(where) if where else ""
    base = (
        " FROM books b JOIN publishers p ON p.id = b.publisher_id "
        "LEFT JOIN wishlist_items w ON w.book_id = b.id AND w.user_id = %s"
    )
    with transaction() as connection:
        with connection.cursor() as cursor:
            cursor.execute("SELECT COUNT(*) AS total" + base + clause, [user_id, *values])
            total = int(cursor.fetchone()["total"])
            order_by = {
                "release_asc": "(b.release_date IS NULL), b.release_date ASC, b.title ASC",
                "title_asc": "b.normalized_title ASC, b.release_date DESC",
                "added_desc": "b.first_seen_at DESC, b.release_date DESC",
                "updated_desc": "b.updated_at DESC, b.release_date DESC",
                "purchased_desc": "(w.purchased_at IS NULL), w.purchased_at DESC, w.updated_at DESC",
            }.get(
                filters.get("sort"),
                "(b.release_date IS NULL), b.release_date DESC, b.updated_at DESC",
            )
            order_values: list[Any] = []
            if filters.get("q") and not filters.get("sort"):
                normalized_query = normalize_text(filters["q"]).casefold()
                order_by = (
                    "(b.normalized_title = %s) DESC, "
                    "(b.normalized_title LIKE %s) DESC, "
                    "(b.series_title = %s) DESC, "
                    "(b.release_date IS NULL), b.release_date DESC"
                )
                order_values = [normalized_query, f"{normalized_query}%", filters["q"]]
            cursor.execute(
                "SELECT b.*, p.code AS publisher_code, p.name AS publisher_name, "
                "w.state AS wishlist_state, w.notes AS wishlist_notes, w.follow_series, "
                "w.priority AS wishlist_priority, w.store_name AS wishlist_store, "
                "w.order_number AS wishlist_order_number, w.paid_price AS wishlist_paid_price, "
                "w.owned_format AS wishlist_format, w.purchased_at AS wishlist_purchased_at, "
                "COALESCE((SELECT fs.follow_scope FROM followed_series fs WHERE fs.user_id = %s "
                "AND fs.publisher_id = b.publisher_id "
                "AND fs.normalized_series = b.series_key "
                "AND fs.media_type = b.media_type LIMIT 1), '') AS series_follow_scope "
                + base
                + clause
                + f" ORDER BY {order_by} "
                "LIMIT %s OFFSET %s",
                [user_id, user_id, *values, *order_values, min(max(limit, 1), 200), max(offset, 0)],
            )
            items = [serialize_row(row) for row in cursor.fetchall()]
    from .collection import decorate_owned
    decorate_owned(items, user_id)
    return {"items": items, "total": total, "limit": limit, "offset": offset}


def search_terms(query: str) -> list[str]:
    """Normalize and cap independent partial-match terms for a small local catalog."""
    return normalize_text(query).casefold().split()[:8]


def get_book(book_id: int, user_id: int) -> dict[str, Any] | None:
    with transaction() as connection:
        with connection.cursor() as cursor:
            from .catalog_reconciliation import resolve_book_id
            book_id = resolve_book_id(cursor, book_id)
            cursor.execute(
                "SELECT b.*, p.code AS publisher_code, p.name AS publisher_name, "
                "w.state AS wishlist_state, w.notes AS wishlist_notes, w.follow_series, "
                "w.priority AS wishlist_priority, w.store_name AS wishlist_store, "
                "w.order_number AS wishlist_order_number, w.paid_price AS wishlist_paid_price, "
                "w.owned_format AS wishlist_format, w.purchased_at AS wishlist_purchased_at, "
                "COALESCE((SELECT fs.follow_scope FROM followed_series fs WHERE fs.user_id = %s "
                "AND fs.publisher_id = b.publisher_id "
                "AND fs.normalized_series = b.series_key "
                "AND fs.media_type = b.media_type LIMIT 1), '') AS series_follow_scope "
                "FROM books b JOIN publishers p ON p.id = b.publisher_id "
                "LEFT JOIN wishlist_items w ON w.book_id = b.id AND w.user_id = %s WHERE b.id = %s" + f" AND {visible_publisher_sql()}",
                (user_id, user_id, book_id),
            )
            book = serialize_row(cursor.fetchone())
            if book:
                cursor.execute(
                    "SELECT * FROM release_history WHERE book_id = %s ORDER BY observed_at DESC LIMIT 50",
                    (book_id,),
                )
                book["history"] = [serialize_row(row) for row in cursor.fetchall()]
    if book:
        from .collection import decorate_owned
        decorate_owned([book], user_id)
    return book


def set_wishlist(
    user_id: int,
    book_id: int,
    state: str,
    notes: str,
    follow_series: bool | None,
    priority: int = 0,
    store_name: str = "",
    order_number: str = "",
    paid_price: int | None = None,
    owned_format: str = "paper",
    purchased_at: str | None = None,
    follow_scope: str = "future",
) -> None:
    allowed = {"wanted", "preordered", "purchased", "paused"}
    if state not in allowed:
        raise ValueError("無效的訂選狀態")
    if owned_format not in {"paper", "digital", "both"}:
        raise ValueError("無效的收藏格式")
    priority = min(max(int(priority), 0), 3)
    if paid_price is not None:
        paid_price = max(int(paid_price), 0)
    requested_purchased_date = date.fromisoformat(purchased_at) if purchased_at else None
    with transaction() as connection:
        with connection.cursor() as cursor:
            from .catalog_reconciliation import resolve_book_id
            book_id = resolve_book_id(cursor, book_id)
            cursor.execute(
                "SELECT b.id, w.purchased_at AS existing_purchased_at FROM books b "
                "LEFT JOIN wishlist_items w ON w.book_id = b.id AND w.user_id = %s "
                "WHERE b.id = %s",
                (user_id, book_id),
            )
            existing = cursor.fetchone()
            if not existing:
                raise KeyError("找不到書籍")
            purchased_date = resolve_purchased_date(
                state, requested_purchased_date, existing.get("existing_purchased_at")
            )
            if state == "purchased":
                from .collection import save_owned
                save_owned(cursor, user_id, book_id, dict(owned_format=owned_format,
                    purchased_at=str(purchased_date), store_name=store_name,
                    order_number=order_number, paid_price=paid_price, notes=notes))
                state = "wanted"
            cursor.execute(
                "INSERT INTO wishlist_items "
                "(user_id, book_id, state, notes, follow_series, priority, store_name, order_number, "
                "paid_price, owned_format, purchased_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
                "ON DUPLICATE KEY UPDATE "
                "state = VALUES(state), notes = VALUES(notes), "
                "follow_series = VALUES(follow_series), priority = VALUES(priority), "
                "store_name = VALUES(store_name), order_number = VALUES(order_number), "
                "paid_price = VALUES(paid_price), owned_format = VALUES(owned_format), "
                "purchased_at = VALUES(purchased_at)",
                (
                    user_id,
                    book_id,
                    state,
                    notes[:5000],
                    bool(follow_series),
                    priority,
                    store_name[:200] or None,
                    order_number[:200] or None,
                    paid_price,
                    owned_format,
                    purchased_date,
                ),
            )
            if follow_series is not None:
                _set_followed_series_for_book(cursor, user_id, book_id, follow_series, follow_scope)


def resolve_purchased_date(
    state: str,
    requested: date | None,
    existing: date | None,
    today: date | None = None,
) -> date | None:
    if state != "purchased":
        return None
    return requested or existing or today or date.today()


def delete_wishlist(user_id: int, book_id: int) -> None:
    with transaction() as connection:
        with connection.cursor() as cursor:
            from .catalog_reconciliation import resolve_book_id
            book_id = resolve_book_id(cursor, book_id)
            cursor.execute(
                "SELECT follow_series FROM wishlist_items WHERE user_id = %s AND book_id = %s",
                (user_id, book_id),
            )
            item = cursor.fetchone()
            cursor.execute(
                "DELETE FROM wishlist_items WHERE user_id = %s AND book_id = %s",
                (user_id, book_id),
            )


def list_recommendations(user_id: int, limit: int = 60) -> dict[str, Any]:
    """Recommend unseen books from purchased books and followed series."""
    limit = min(max(int(limit), 1), 100)
    query_limit = min(limit * 6, 400)
    candidate_columns = (
        "c.*, p.code AS publisher_code, p.name AS publisher_name, "
        "seed.id AS seed_book_id, seed.title AS seed_title, "
        "seed.volume_label AS seed_volume_label, sw.updated_at AS seed_updated_at"
    )
    with transaction() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT COUNT(*) AS purchased_count FROM collection_items "
                "WHERE user_id = %s",
                (user_id,),
            )
            purchased_count = int(cursor.fetchone()["purchased_count"])
            cursor.execute(
                f"SELECT {candidate_columns}, 'same_series' AS recommendation_type "
                "FROM collection_items sw "
                "JOIN books seed ON seed.id = sw.book_id "
                "JOIN books c ON c.publisher_id = seed.publisher_id "
                "AND c.series_key = seed.series_key AND c.media_type = seed.media_type "
                "AND c.id <> seed.id "
                "JOIN publishers p ON p.id = c.publisher_id "
                "LEFT JOIN wishlist_items cw ON cw.book_id = c.id AND cw.user_id = sw.user_id "
                "LEFT JOIN recommendation_dismissals rd ON rd.book_id = c.id AND rd.user_id = sw.user_id "
                "WHERE sw.user_id = %s "
                "AND seed.series_key IS NOT NULL AND seed.series_key <> '' "
                "AND cw.book_id IS NULL AND rd.book_id IS NULL AND NOT EXISTS (SELECT 1 FROM collection_items oc WHERE oc.book_id=c.id AND oc.user_id=sw.user_id) "
                f"AND {visible_publisher_sql(book_alias='c')} AND {visible_book_sql('seed')} "
                "ORDER BY sw.updated_at DESC, "
                "(c.release_status = 'scheduled') DESC, c.release_date DESC "
                "LIMIT %s",
                (user_id, query_limit),
            )
            series_rows = cursor.fetchall()
            cursor.execute(
                f"SELECT {candidate_columns}, 'same_author' AS recommendation_type "
                "FROM collection_items sw "
                "JOIN books seed ON seed.id = sw.book_id "
                "JOIN books c ON c.author = seed.author AND c.id <> seed.id "
                "JOIN publishers p ON p.id = c.publisher_id "
                "LEFT JOIN wishlist_items cw ON cw.book_id = c.id AND cw.user_id = sw.user_id "
                "LEFT JOIN recommendation_dismissals rd ON rd.book_id = c.id AND rd.user_id = sw.user_id "
                "WHERE sw.user_id = %s "
                "AND seed.author IS NOT NULL AND seed.author <> '' "
                "AND NOT (COALESCE(c.series_key, '') = COALESCE(seed.series_key, '') "
                "AND c.media_type = seed.media_type) "
                "AND c.normalized_title <> seed.normalized_title "
                "AND cw.book_id IS NULL AND rd.book_id IS NULL AND NOT EXISTS (SELECT 1 FROM collection_items oc WHERE oc.book_id=c.id AND oc.user_id=sw.user_id) "
                f"AND {visible_publisher_sql(book_alias='c')} AND {visible_book_sql('seed')} "
                "ORDER BY sw.updated_at DESC, "
                "(c.release_status = 'scheduled') DESC, c.release_date DESC "
                "LIMIT %s",
                (user_id, query_limit),
            )
            author_rows = cursor.fetchall()
            cursor.execute(
                "SELECT c.*, p.code AS publisher_code, p.name AS publisher_name, "
                "NULL AS seed_book_id, fs.series_title AS seed_title, "
                "NULL AS seed_volume_label, fs.created_at AS seed_updated_at, "
                "'followed_series' AS recommendation_type "
                "FROM followed_series fs "
                "JOIN books c ON c.publisher_id = fs.publisher_id "
                "AND c.series_key = fs.normalized_series AND c.media_type = fs.media_type "
                "JOIN publishers p ON p.id = c.publisher_id "
                "LEFT JOIN wishlist_items cw ON cw.book_id = c.id AND cw.user_id = fs.user_id "
                "LEFT JOIN recommendation_dismissals rd ON rd.book_id = c.id AND rd.user_id = fs.user_id "
                "WHERE fs.user_id = %s AND cw.book_id IS NULL AND rd.book_id IS NULL AND NOT EXISTS (SELECT 1 FROM collection_items oc WHERE oc.book_id=c.id AND oc.user_id=fs.user_id) "
                f"AND {visible_publisher_sql(book_alias='c')} "
                "ORDER BY fs.created_at DESC, "
                "(c.release_status = 'scheduled') DESC, c.release_date DESC "
                "LIMIT %s",
                (user_id, query_limit),
            )
            followed_rows = cursor.fetchall()
            cursor.execute(
                "SELECT COUNT(*) AS followed_count FROM followed_series WHERE user_id = %s",
                (user_id,),
            )
            followed_count = int(cursor.fetchone()["followed_count"])
            cursor.execute(
                "SELECT p.code AS publisher_code, p.name AS publisher_name, "
                "MIN(seed.series_title) AS series_title, seed.media_type, "
                "COUNT(DISTINCT seed.id) AS purchased_count, "
                "(SELECT COUNT(*) FROM books all_books "
                " WHERE all_books.publisher_id = seed.publisher_id "
                " AND all_books.series_key = seed.series_key "
                f" AND all_books.media_type = seed.media_type AND {visible_book_sql('all_books')}) AS book_count, "
                "(SELECT COUNT(*) FROM books scheduled_books "
                " WHERE scheduled_books.publisher_id = seed.publisher_id "
                " AND scheduled_books.series_key = seed.series_key "
                " AND scheduled_books.media_type = seed.media_type "
                f" AND scheduled_books.release_status = 'scheduled' AND {visible_book_sql('scheduled_books')}) AS scheduled_count "
                "FROM collection_items sw "
                "JOIN books seed ON seed.id = sw.book_id "
                "JOIN publishers p ON p.id = seed.publisher_id "
                "LEFT JOIN followed_series fs ON fs.user_id = sw.user_id "
                "AND fs.publisher_id = seed.publisher_id "
                "AND fs.normalized_series = seed.series_key AND fs.media_type = seed.media_type "
                "WHERE sw.user_id = %s "
                "AND seed.series_key IS NOT NULL AND seed.series_key <> '' "
                "AND fs.publisher_id IS NULL "
                f"AND {visible_publisher_sql(book_alias='seed')} "
                "GROUP BY seed.publisher_id, p.code, p.name, "
                "seed.series_key, seed.media_type "
                "ORDER BY MAX(sw.updated_at) DESC LIMIT 20",
                (user_id,),
            )
            series_prompts = [serialize_row(row) for row in cursor.fetchall()]
    return {
        "items": merge_recommendation_rows(series_rows, author_rows, limit, followed_rows),
        "series_prompts": series_prompts,
        "purchased_count": purchased_count,
        "followed_count": followed_count,
    }


def merge_recommendation_rows(
    series_rows: list[dict[str, Any]],
    author_rows: list[dict[str, Any]],
    limit: int,
    followed_rows: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Deduplicate recommendation evidence and keep the strongest reason."""
    merged: dict[int, dict[str, Any]] = {}
    for row in [*series_rows, *(followed_rows or []), *author_rows]:
        item = serialize_row(row) or {}
        book_id = int(item["id"])
        recommendation_type = str(item.pop("recommendation_type"))
        score = {
            "same_series": 110,
            "followed_series": 95,
            "book_series": 105,
            "same_author": 70,
            "book_author": 65,
        }.get(recommendation_type, 50)
        if item.get("release_status") == "scheduled":
            score += 12
        if (
            recommendation_type in {"same_series", "book_series"}
            and item.get("volume_label")
            and item.get("volume_label") != item.get("seed_volume_label")
        ):
            score += 10
        reason = {
            "same_series": f"因為你買了《{item.get('seed_title')}》，這是同系列的其他集數或版本",
            "followed_series": f"因為你追蹤了「{item.get('seed_title')}」，推薦這個系列的其他書目",
            "book_series": f"和《{item.get('seed_title')}》同系列的其他集數或版本",
            "same_author": f"因為你買了《{item.get('seed_title')}》，推薦同作者 {item.get('author')} 的作品",
            "book_author": f"同樣出自 {item.get('author')}，你可能也會喜歡",
        }.get(recommendation_type, "依照你的收藏偏好推薦")
        existing = merged.get(book_id)
        if existing:
            types = set(existing["recommendation_types"])
            types.add(recommendation_type)
            existing["recommendation_types"] = sorted(types)
            existing["recommendation_score"] += 2
            if score > existing["_reason_score"]:
                existing["recommendation_reason"] = reason
                existing["_reason_score"] = score
            continue
        item["recommendation_types"] = [recommendation_type]
        item["recommendation_reason"] = reason
        item["recommendation_score"] = score
        item["_reason_score"] = score
        merged[book_id] = item
    items = sorted(
        merged.values(),
        key=lambda item: (
            -int(item["recommendation_score"]),
            str(item.get("release_date") or ""),
            str(item.get("title") or ""),
        ),
        reverse=False,
    )
    for item in items:
        item.pop("_reason_score", None)
    return items[: min(max(int(limit), 1), 100)]


def list_book_recommendations(
    user_id: int, book_id: int, limit: int = 8
) -> list[dict[str, Any]]:
    """Related, unselected books shown at the bottom of a book detail."""
    limit = min(max(int(limit), 1), 20)
    query_limit = min(limit * 4, 80)
    with transaction() as connection:
        with connection.cursor() as cursor:
            from .catalog_reconciliation import resolve_book_id
            book_id = resolve_book_id(cursor, book_id)
            cursor.execute(
                "SELECT id, publisher_id, title, series_title, series_key, media_type, "
                "volume_label, author "
                "FROM books WHERE id = %s" + f" AND {visible_book_sql('')}",
                (book_id,),
            )
            seed = cursor.fetchone()
            if not seed:
                raise KeyError("找不到指定書目")
            series_rows: list[dict[str, Any]] = []
            author_rows: list[dict[str, Any]] = []
            if seed["series_key"]:
                cursor.execute(
                    "SELECT c.*, p.code AS publisher_code, p.name AS publisher_name "
                    "FROM books c JOIN publishers p ON p.id = c.publisher_id "
                    "LEFT JOIN wishlist_items w ON w.book_id = c.id AND w.user_id = %s "
                    "LEFT JOIN recommendation_dismissals rd ON rd.book_id = c.id AND rd.user_id = %s "
                    "WHERE c.publisher_id = %s AND c.series_key = %s "
                    "AND c.media_type = %s AND c.id <> %s "
                    "AND w.book_id IS NULL AND rd.book_id IS NULL "
                    f"AND {visible_publisher_sql(book_alias='c')} "
                    "ORDER BY (c.release_status = 'scheduled') DESC, "
                    "c.release_date DESC LIMIT %s",
                    (
                        user_id, user_id, seed["publisher_id"], seed["series_key"], seed["media_type"],
                        book_id, query_limit,
                    ),
                )
                series_rows = cursor.fetchall()
                for row in series_rows:
                    row.update(
                        {
                            "recommendation_type": "book_series",
                            "seed_title": seed["title"],
                            "seed_volume_label": seed["volume_label"],
                        }
                    )
            if seed["author"]:
                cursor.execute(
                    "SELECT c.*, p.code AS publisher_code, p.name AS publisher_name "
                    "FROM books c JOIN publishers p ON p.id = c.publisher_id "
                    "LEFT JOIN wishlist_items w ON w.book_id = c.id AND w.user_id = %s "
                    "LEFT JOIN recommendation_dismissals rd ON rd.book_id = c.id AND rd.user_id = %s "
                    "WHERE c.author = %s AND c.id <> %s "
                    "AND NOT (COALESCE(c.series_key, '') = COALESCE(%s, '') "
                    "AND c.media_type = %s) "
                    "AND w.book_id IS NULL AND rd.book_id IS NULL "
                    f"AND {visible_publisher_sql(book_alias='c')} "
                    "ORDER BY (c.release_status = 'scheduled') DESC, "
                    "c.release_date DESC LIMIT %s",
                    (
                        user_id, user_id, seed["author"], book_id,
                        seed["series_key"], seed["media_type"], query_limit,
                    ),
                )
                author_rows = cursor.fetchall()
                for row in author_rows:
                    row.update(
                        {
                            "recommendation_type": "book_author",
                            "seed_title": seed["title"],
                            "seed_volume_label": seed["volume_label"],
                        }
                    )
    return merge_recommendation_rows(series_rows, author_rows, limit)


def dismiss_recommendation(user_id: int, book_id: int) -> None:
    with transaction() as connection:
        with connection.cursor() as cursor:
            from .catalog_reconciliation import resolve_book_id
            book_id = resolve_book_id(cursor, book_id)
            cursor.execute("SELECT id FROM books WHERE id = %s", (book_id,))
            if not cursor.fetchone():
                raise KeyError("找不到指定書目")
            cursor.execute(
                "INSERT INTO recommendation_dismissals (user_id, book_id, reason_type) "
                "VALUES (%s, %s, 'all') ON DUPLICATE KEY UPDATE created_at = CURRENT_TIMESTAMP",
                (user_id, book_id),
            )


def clear_recommendation_dismissals(user_id: int) -> None:
    with transaction() as connection:
        with connection.cursor() as cursor:
            cursor.execute("DELETE FROM recommendation_dismissals WHERE user_id = %s", (user_id,))


def _set_followed_series_for_book(cursor: Any, user_id: int, book_id: int, following: bool, scope: str = "future") -> None:
    from .series_follow import follow_for_book
    follow_for_book(cursor, user_id, book_id, following, scope, cloud=True)


def list_publishers() -> list[dict[str, Any]]:
    with transaction() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT p.*, s.cursor_date, s.cursor_value, s.last_mode, "
                "s.backfill_completed, s.last_success_at AS sync_success_at, "
                f"(SELECT COUNT(*) FROM books b WHERE b.publisher_id = p.id AND {visible_book_sql()}) AS book_count "
                "FROM publishers p LEFT JOIN source_sync_state s ON s.source_code = p.code "
                "ORDER BY p.enabled DESC, p.name"
            )
            return [serialize_row(row) for row in cursor.fetchall()]


def catalog_sync_status() -> dict[str, Any]:
    """Return a small catalog-only summary for sync clients."""
    with transaction() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT COUNT(*) AS total_books, COALESCE(MAX(id), 0) AS latest_book_id "
                "FROM books"
            )
            result = dict(cursor.fetchone())
            cursor.execute(
                "SELECT COALESCE(MAX(id), 0) AS latest_change_id FROM catalog_changes"
            )
            result.update(cursor.fetchone())
            cursor.execute(
                "SELECT p.code, COUNT(*) AS book_count FROM books b "
                "JOIN publishers p ON p.id = b.publisher_id GROUP BY p.id, p.code "
                "ORDER BY p.code"
            )
            result["publishers"] = {
                str(row["code"]): int(row["book_count"] or 0)
                for row in cursor.fetchall()
            }
    for key in ("total_books", "latest_book_id", "latest_change_id"):
        result[key] = int(result.get(key) or 0)
    return result


def catalog_manifest(after_id: int = 0, limit: int = 500) -> dict[str, Any]:
    """Return lightweight identities and hashes used for an exact peer diff."""
    page_limit = min(max(int(limit), 1), 1000)
    with transaction() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT b.*, p.code AS publisher_code "
                "FROM books b JOIN publishers p ON p.id = b.publisher_id "
                "WHERE b.id > %s ORDER BY b.id LIMIT %s",
                (max(int(after_id), 0), page_limit + 1),
            )
            rows = cursor.fetchall()
    has_more = len(rows) > page_limit
    items = []
    for row in rows[:page_limit]:
        item = serialize_row(row)
        items.append(
            {
                "id": item["id"],
                "publisher_code": item["publisher_code"],
                "source_key": item["source_key"],
                "source_hash": item["source_hash"],
                "sync_hash": catalog_sync_hash(item),
                "sync_hash_version": SYNC_HASH_VERSION,
                "is_bl": bool(item.get("bl_category")),
                "updated_at": item["updated_at"],
            }
        )
    return {
        "items": items,
        "next_after_id": int(items[-1]["id"]) if items else max(int(after_id), 0),
        "has_more": has_more,
    }


def catalog_books(after_id: int = 0, limit: int = 500) -> dict[str, Any]:
    """Return full catalog rows while excluding every account-owned table."""
    page_limit = min(max(int(limit), 1), 500)
    with transaction() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT b.*, p.code AS publisher_code, p.name AS publisher_name "
                "FROM books b JOIN publishers p ON p.id = b.publisher_id "
                "WHERE b.id > %s ORDER BY b.id LIMIT %s",
                (max(int(after_id), 0), page_limit + 1),
            )
            rows = cursor.fetchall()
    has_more = len(rows) > page_limit
    items = [serialize_row(row) for row in rows[:page_limit]]
    for item in items:
        item.pop("publisher_id", None)
    return {
        "items": items,
        "next_after_id": int(items[-1]["id"]) if items else max(int(after_id), 0),
        "has_more": has_more,
    }


def catalog_change_feed(after_change_id: int = 0, limit: int = 500) -> dict[str, Any]:
    """Page catalog mutations by a stable, monotonically increasing cursor."""
    page_limit = min(max(int(limit), 1), 500)
    with transaction() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT c.id AS change_id, c.change_type, c.change_origin, "
                "c.source_hash AS change_source_hash, c.changed_fields, c.changed_at, "
                "b.*, p.code AS publisher_code, p.name AS publisher_name "
                "FROM catalog_changes c JOIN books b ON b.id = c.book_id "
                "JOIN publishers p ON p.id = b.publisher_id "
                "WHERE c.id > %s ORDER BY c.id LIMIT %s",
                (max(int(after_change_id), 0), page_limit + 1),
            )
            rows = cursor.fetchall()
    has_more = len(rows) > page_limit
    items = [serialize_row(row) for row in rows[:page_limit]]
    for item in items:
        item.pop("publisher_id", None)
    return {
        "items": items,
        "next_after_change_id": (
            int(items[-1]["change_id"]) if items else max(int(after_change_id), 0)
        ),
        "has_more": has_more,
    }


def stats(user_id: int) -> dict[str, int]:
    with transaction() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT COUNT(*) AS total, "
                "SUM(release_status = 'scheduled') AS scheduled, "
                "SUM(release_status = 'available') AS available, "
                "SUM(release_status = 'unknown') AS unknown, "
                "SUM(release_status = 'scheduled' AND release_date IS NULL) "
                "AS scheduled_undated FROM books " + f"WHERE {visible_book_sql('')}"
            )
            result = cursor.fetchone()
            cursor.execute(
                "SELECT COUNT(*) AS wishlist FROM wishlist_items w JOIN books b ON b.id=w.book_id "
                f"WHERE w.user_id = %s AND {visible_book_sql()}",
                (user_id,),
            )
            result.update(cursor.fetchone())
            cursor.execute(
                "SELECT COUNT(*) AS followed_series FROM followed_series fs "
                "WHERE fs.user_id = %s AND EXISTS (SELECT 1 FROM books b "
                "WHERE b.publisher_id=fs.publisher_id AND b.series_key=fs.normalized_series "
                f"AND b.media_type=fs.media_type AND {visible_book_sql()})",
                (user_id,),
            )
            result.update(cursor.fetchone())
            cursor.execute(
                "SELECT COUNT(*) AS purchased, "
                "SUM(w.owned_format IN ('paper', 'both')) AS purchased_paper, "
                "SUM(w.owned_format IN ('digital', 'both')) AS purchased_digital, "
                "COUNT(DISTINCT CASE WHEN b.series_key IS NOT NULL AND b.series_key <> '' "
                "THEN CONCAT(b.publisher_id, ':', b.series_key, ':', b.media_type) END) AS purchased_series, "
                "COALESCE(SUM(w.paid_price), 0) AS purchased_spend "
                "FROM wishlist_items w JOIN books b ON b.id = w.book_id "
                "WHERE w.user_id = %s AND w.state = 'purchased'",
                (user_id,),
            )
            result.update(cursor.fetchone())
    from .collection import collection_stats
    result.update(collection_stats(user_id))
    return {key: int(value or 0) for key, value in result.items()}


def list_series(
    filters: dict[str, str],
    user_id: int,
    limit: int = 100,
    offset: int = 0,
) -> dict[str, Any]:
    raw_followed = filters.get("followed", "")
    if raw_followed not in {"", "0", "1"}:
        raise ValueError("無效的追蹤篩選")
    followed_only = raw_followed == "1"
    where = ["b.series_key IS NOT NULL", "b.series_key <> ''"]
    values: list[Any] = []
    if filters.get("q"):
        for term in search_terms(filters["q"]):
            where.append("(b.series_title LIKE %s OR b.author LIKE %s)")
            values.extend([f"%{term}%", f"%{term}%"])
    from .filters import add_publisher_filter
    add_publisher_filter(filters, where, values)
    clause = " AND ".join(where)
    follow_join = (
        "JOIN followed_series fs ON fs.user_id = %s AND fs.publisher_id = b.publisher_id "
        "AND fs.normalized_series = b.series_key AND fs.media_type = b.media_type "
    )
    with transaction() as connection:
        with connection.cursor() as cursor:
            count_values = [user_id, *values] if followed_only else values
            cursor.execute(
                "SELECT COUNT(*) AS total FROM ("
                "SELECT b.publisher_id, b.series_key, b.media_type "
                "FROM books b JOIN publishers p ON p.id = b.publisher_id "
                f"{follow_join if followed_only else ''}"
                f"WHERE {clause} GROUP BY b.publisher_id, b.series_key, b.media_type"
                ") grouped_series",
                count_values,
            )
            total = int(cursor.fetchone()["total"])
            cursor.execute(
                "SELECT p.code AS publisher_code, p.name AS publisher_name, "
                "COALESCE((SELECT MIN(sa.canonical_title) FROM series_aliases sa "
                "WHERE sa.publisher_id = b.publisher_id AND sa.canonical_key = b.series_key "
                "AND sa.approved = TRUE), MIN(b.series_title)) AS series_title, b.series_key, "
                "b.media_type, "
                "COUNT(*) AS book_count, "
                "COUNT(DISTINCT b.volume_label) AS volume_count, "
                "MIN(b.release_date) AS first_date, MAX(b.release_date) AS last_date, "
                "SUM(b.release_status = 'scheduled') AS scheduled_count, "
                "SUM(c.book_id IS NOT NULL) AS owned_count, "
                "MAX(fs.normalized_series IS NOT NULL) AS is_following, "
                "COALESCE(MAX(fs.follow_scope), '') AS follow_scope, "
                "SUBSTRING_INDEX(GROUP_CONCAT(b.cover_url ORDER BY b.release_date DESC "
                "SEPARATOR '\\n'), '\\n', 1) AS cover_url "
                "FROM books b JOIN publishers p ON p.id = b.publisher_id "
                "LEFT JOIN collection_items c ON c.book_id = b.id AND c.user_id = %s "
                f"{follow_join if followed_only else 'LEFT ' + follow_join}"
                f"WHERE {clause} GROUP BY b.publisher_id, p.id, p.code, p.name, "
                "b.series_key, b.media_type "
                "ORDER BY MAX(b.release_date) DESC, MIN(b.series_title), p.code, b.media_type "
                "LIMIT %s OFFSET %s",
                [user_id, user_id, *values, min(max(limit, 1), 200), max(offset, 0)],
            )
            items = [serialize_row(row) for row in cursor.fetchall()]
    return {"items": items, "total": total, "limit": limit, "offset": offset}


def _normalize_supplied_series_key(series_key_value: str | None) -> str:
    if series_key_value is None:
        return ""
    if not isinstance(series_key_value, str):
        raise ValueError("無效的系列識別")
    cleaned = series_key_value.strip()
    if len(cleaned) > 190:
        raise ValueError("無效的系列識別")
    return cleaned


def get_series(
    user_id: int,
    publisher_code: str,
    series_title: str,
    media_type: str = "",
    series_key_value: str | None = None,
) -> dict[str, Any] | None:
    requested_key = _normalize_supplied_series_key(series_key_value) or series_key(series_title, publisher_code)
    with transaction() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT b.*, p.code AS publisher_code, p.name AS publisher_name, "
                "w.state AS wishlist_state, w.notes AS wishlist_notes, w.follow_series, "
                "w.priority AS wishlist_priority, w.store_name AS wishlist_store, "
                "w.order_number AS wishlist_order_number, w.paid_price AS wishlist_paid_price, "
                "w.owned_format AS wishlist_format, w.purchased_at AS wishlist_purchased_at, "
                "COALESCE((SELECT fs.follow_scope FROM followed_series fs WHERE fs.user_id = %s "
                "AND fs.publisher_id = b.publisher_id "
                "AND fs.normalized_series = b.series_key "
                "AND fs.media_type = b.media_type LIMIT 1), '') AS series_follow_scope "
                "FROM books b JOIN publishers p ON p.id = b.publisher_id "
                "LEFT JOIN wishlist_items w ON w.book_id = b.id AND w.user_id = %s "
                "WHERE p.code = %s AND b.series_key = %s AND (%s = '' OR b.media_type = %s) "
                f"AND {visible_publisher_sql()} "
                "ORDER BY (b.release_date IS NULL), b.release_date, b.title",
                (user_id, user_id, publisher_code, requested_key, media_type, media_type),
            )
            exact = [serialize_row(item) for item in cursor.fetchall()]
    if not exact:
        return None
    numeric_volumes = sorted(
        {
            int(item["volume_label"])
            for item in exact
            if str(item.get("volume_label") or "").isdigit()
        }
    )
    missing_volumes = (
        [volume for volume in range(1, numeric_volumes[-1] + 1) if volume not in numeric_volumes]
        if numeric_volumes
        else []
    )
    from .collection import decorate_owned
    return {
        "publisher_code": publisher_code,
        "publisher_name": exact[0]["publisher_name"],
        "series_title": canonical_series_title(series_title, publisher_code) or exact[0]["series_title"] or "",
        "series_key": requested_key,
        "media_type": exact[0]["media_type"],
        "numeric_volumes": numeric_volumes,
        "missing_volumes": missing_volumes,
        "items": decorate_owned(exact, user_id),
    }


def set_series_follow(user_id: int, publisher_code: str, series_title: str,
                      media_type: str, following: bool, scope: str = "future",
                      series_key_value: str | None = None) -> int:
    from .series_follow import set_follow, validate_scope
    validate_scope(scope)
    if media_type not in {"novel", "manga", "unknown", "mixed"}:
        raise ValueError("請指定漫畫或輕小說類型")
    supplied_key = _normalize_supplied_series_key(series_key_value)
    normalized = supplied_key or series_key(series_title, publisher_code)
    if not normalized:
        raise ValueError("系列名稱不可為空")
    display_title = canonical_series_title(series_title, publisher_code)
    with transaction() as connection:
        publisher_id = get_publisher_id(connection, publisher_code)
        with connection.cursor() as cursor:
            if not supplied_key:
                cursor.execute(
                    "SELECT DISTINCT canonical_key FROM series_aliases "
                    "WHERE publisher_id = %s AND approved = TRUE "
                    "AND (alias_key = %s OR canonical_title = %s) LIMIT 2",
                    (publisher_id, normalized, series_title.strip()),
                )
                alias_rows = cursor.fetchall()
                if len(alias_rows) == 1:
                    normalized = str(alias_rows[0]["canonical_key"])
            if following:
                cursor.execute(
                    "SELECT series_title FROM books WHERE publisher_id = %s "
                    "AND series_key = %s AND media_type = %s LIMIT 1",
                    (publisher_id, normalized, media_type),
                )
                matched = cursor.fetchone()
                if not matched:
                    raise KeyError("找不到對應的系列書目")
                display_title = display_title or str(matched.get("series_title") or "") or normalized
            else:
                display_title = display_title or normalized
            return set_follow(cursor, user_id, publisher_id, normalized, media_type,
                              display_title, following, scope, cloud=True)


def quality_report(limit: int = 50) -> dict[str, Any]:
    conditions = {
        "missing_author": "(b.author IS NULL OR b.author = '')",
        "missing_isbn": "(b.isbn IS NULL OR b.isbn = '')",
        "missing_date": "b.release_date IS NULL",
        "unknown_type": "b.media_type = 'unknown'",
        "suspicious_date": "b.release_date < '2010-01-01'",
    }
    with transaction() as connection:
        with connection.cursor() as cursor:
            counts: dict[str, int] = {}
            for key, condition in conditions.items():
                cursor.execute(f"SELECT COUNT(*) AS count FROM books b WHERE ({condition}) AND {visible_book_sql()}")
                counts[key] = int(cursor.fetchone()["count"])
            combined = " OR ".join(conditions.values())
            cursor.execute(
                "SELECT b.id, b.title, b.author, b.isbn, b.release_date, b.media_type, "
                "b.series_title, p.name AS publisher_name, "
                "CONCAT_WS(',', "
                "IF(b.author IS NULL OR b.author = '', 'missing_author', NULL), "
                "IF(b.isbn IS NULL OR b.isbn = '', 'missing_isbn', NULL), "
                "IF(b.release_date IS NULL, 'missing_date', NULL), "
                "IF(b.media_type = 'unknown', 'unknown_type', NULL), "
                "IF(b.release_date < '2010-01-01', 'suspicious_date', NULL)) AS issues "
                "FROM books b JOIN publishers p ON p.id = b.publisher_id "
                f"WHERE ({combined}) AND {visible_publisher_sql()} ORDER BY b.updated_at DESC LIMIT %s",
                (min(max(limit, 1), 200),),
            )
            items = [serialize_row(row) for row in cursor.fetchall()]
    return {"counts": counts, "items": items, "total_issues": sum(counts.values()),
            "rating_coverage": rating_coverage()}


def rating_coverage() -> list[dict[str, Any]]:
    """Administrator aggregate of the entire catalog, not just visible books."""
    from .preferences import _trusted_general_sql, _general_audience_sql
    trusted = _trusted_general_sql("b.")
    visible = _general_audience_sql("b.")
    with transaction() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT p.code, p.name, COUNT(b.id) AS total, "
                f"SUM(CASE WHEN {trusted} THEN 1 ELSE 0 END) AS confirmed_general, "
                "SUM(CASE WHEN b.content_rating = 'restricted_18' THEN 1 ELSE 0 END) AS restricted, "
                "SUM(CASE WHEN b.content_rating = 'unknown' THEN 1 ELSE 0 END) AS unknown, "
                "SUM(CASE WHEN b.bl_category IS NOT NULL THEN 1 ELSE 0 END) AS bl, "
                f"SUM(CASE WHEN b.id IS NOT NULL AND {visible} THEN 1 ELSE 0 END) AS general_audience_visible, "
                f"SUM(CASE WHEN b.content_rating = 'general' AND NOT {trusted} THEN 1 ELSE 0 END) AS needs_confirmation "
                "FROM publishers p LEFT JOIN books b ON b.publisher_id = p.id "
                "GROUP BY p.id, p.code, p.name ORDER BY p.id"
            )
            numeric = {"total", "confirmed_general", "restricted", "unknown", "needs_confirmation", "bl", "general_audience_visible"}
            return [{key: int(value or 0) if key in numeric else value
                     for key, value in row.items()} for row in cursor.fetchall()]


def upcoming_books(user_id: int, days: int = 31) -> list[dict[str, Any]]:
    today = date.today()
    return list_books(
        {
            "date_from": today.isoformat(),
            "date_to": (today + timedelta(days=min(max(days, 1), 366))).isoformat(),
            "sort": "release_asc",
        }, user_id,
        limit=200,
    )["items"]


def export_catalog(
    user_id: int,
    wishlist_only: bool = False,
    collection_only: bool = False,
) -> dict[str, Any]:
    if wishlist_only and collection_only:
        raise ValueError("匯出範圍不可重複")
    filters = {"wishlist": "1"} if wishlist_only else {"collection": "1"} if collection_only else {}
    books = list_books(filters, user_id, limit=200, offset=0)
    items = books["items"]
    # Export all rows without raising the public page-size cap.
    if collection_only:
        while len(items) < books["total"]:
            page = list_books(filters, user_id, limit=200, offset=len(items))
            if not page["items"]:
                break
            items.extend(page["items"])
    elif books["total"] > len(items):
        with transaction() as connection:
            with connection.cursor() as cursor:
                where = (
                    "WHERE w.state = 'purchased'"
                    if collection_only
                    else "WHERE w.book_id IS NOT NULL"
                    if wishlist_only
                    else ""
                )
                cursor.execute(
                    "SELECT b.*, p.code AS publisher_code, p.name AS publisher_name, "
                    "w.state AS wishlist_state, w.notes AS wishlist_notes, w.follow_series, "
                    "w.priority AS wishlist_priority, w.store_name AS wishlist_store, "
                    "w.order_number AS wishlist_order_number, w.paid_price AS wishlist_paid_price, "
                    "w.owned_format AS wishlist_format, w.purchased_at AS wishlist_purchased_at, "
                    "COALESCE((SELECT fs.follow_scope FROM followed_series fs WHERE fs.user_id = %s "
                    "AND fs.publisher_id = b.publisher_id "
                    "AND fs.normalized_series = b.series_key "
                    "AND fs.media_type = b.media_type LIMIT 1), '') AS series_follow_scope "
                    "FROM books b JOIN publishers p ON p.id = b.publisher_id "
                    f"LEFT JOIN wishlist_items w ON w.book_id = b.id AND w.user_id = %s {where} "
                    "ORDER BY b.release_date DESC",
                    (user_id, user_id),
                )
                items = [serialize_row(row) for row in cursor.fetchall()]
    if not collection_only:
        from .collection import decorate_owned
        decorate_owned(items, user_id)
    return {
        "exported_at": datetime.now().isoformat(timespec="seconds"),
        "wishlist_only": wishlist_only,
        "collection_only": collection_only,
        "count": len(items),
        "items": items,
    }


def _follow_row_matching_keys(
    cursor: Any,
    user_id: Any,
    publisher_id: int,
    media_type: str,
    row_key: str,
    candidates: list[str],
    *,
    chunk_size: int = 200,
) -> list[str]:
    """Return candidates equal to the locked followed_series row key under its DB collation."""
    if not candidates:
        return []
    matched: list[str] = []
    for start in range(0, len(candidates), chunk_size):
        chunk = candidates[start : start + chunk_size]
        union_sql = " UNION ALL ".join("SELECT %s AS val" for _ in chunk)
        cursor.execute(
            "SELECT c.val AS matched_key FROM followed_series fs "
            f"JOIN ({union_sql}) c ON fs.normalized_series = c.val "
            "WHERE fs.user_id = %s AND fs.publisher_id = %s "
            "AND fs.normalized_series = %s AND fs.media_type = %s",
            (*chunk, user_id, publisher_id, row_key, media_type),
        )
        matched.extend(str(item["matched_key"]) for item in cursor.fetchall())
    return matched


def _follow_column_all_equal(
    cursor: Any,
    user_id: Any,
    publisher_id: int,
    media_type: str,
    row_key: str,
    keys: list[str],
) -> bool:
    """Check whether all keys collapse to one key under followed_series collation."""
    if len(keys) <= 1:
        return True
    first = keys[0]
    comparisons = " AND ".join(
        "CASE WHEN 0 THEN fs.normalized_series ELSE %s END = "
        "CASE WHEN 0 THEN fs.normalized_series ELSE %s END"
        for _ in keys[1:]
    )
    params: list[Any] = []
    for other in keys[1:]:
        params.extend((first, other))
    params.extend((user_id, publisher_id, row_key, media_type))
    cursor.execute(
        f"SELECT ({comparisons}) AS all_equal FROM followed_series fs "
        "WHERE fs.user_id = %s AND fs.publisher_id = %s "
        "AND fs.normalized_series = %s AND fs.media_type = %s LIMIT 1",
        params,
    )
    result = cursor.fetchone()
    return bool(result and result.get("all_equal"))


def _migrate_followed_series_in_tx(
    cursor: Any,
    active_book_keys: set[tuple[int, str, str]],
    book_key_remaps: dict[tuple[int, str, str], set[str]],
    remapped_book_titles: dict[tuple[int, str, str], set[str]],
    canonical_titles_by_key: dict[tuple[int, str], str],
) -> int:
    cursor.execute(
        "SELECT fs.user_id, fs.publisher_id, fs.series_title, fs.normalized_series, "
        "fs.follow_scope, fs.media_type, fs.created_at "
        "FROM followed_series fs "
        "FOR UPDATE"
    )
    active_by_group: dict[tuple[int, str], list[str]] = {}
    for pub_id, media, key in active_book_keys:
        active_by_group.setdefault((pub_id, media), []).append(key)
    for keys in active_by_group.values():
        keys.sort()

    remap_keys_by_group: dict[tuple[int, str], list[str]] = {}
    for pub_id, media, key in book_key_remaps:
        remap_keys_by_group.setdefault((pub_id, media), []).append(key)
    for keys in remap_keys_by_group.values():
        keys.sort()

    migrated = 0
    for row in cursor.fetchall():
        user_id = row["user_id"]
        publisher_id = int(row["publisher_id"])
        media_type = str(row["media_type"])
        old_key = str(row["normalized_series"])
        old_title = str(row["series_title"] or "")

        # Keep any follow whose key still matches actual reindexed books under
        # exact Python equality or the database's followed_series PK collation.
        if (publisher_id, media_type, old_key) in active_book_keys:
            continue
        group_active_keys = active_by_group.get((publisher_id, media_type), [])
        if _follow_row_matching_keys(
            cursor, user_id, publisher_id, media_type, old_key, group_active_keys
        ):
            continue

        # Only migrate when actual reindexed books of the same publisher and
        # media type prove a single non-empty destination key under DB collation.
        group_remap_keys = remap_keys_by_group.get((publisher_id, media_type), [])
        matched_old_keys = set(
            _follow_row_matching_keys(
                cursor, user_id, publisher_id, media_type, old_key, group_remap_keys
            )
        )
        if (publisher_id, media_type, old_key) in book_key_remaps:
            matched_old_keys.add(old_key)
        if not matched_old_keys:
            continue

        targets: set[str] = set()
        candidate_titles_set: set[str] = set()
        for matched_old in matched_old_keys:
            targets.update(book_key_remaps.get((publisher_id, media_type, matched_old), set()))
            candidate_titles_set.update(
                remapped_book_titles.get((publisher_id, media_type, matched_old), set())
            )
        if not targets or "" in targets:
            continue
        sorted_targets = sorted(targets)
        if len(sorted_targets) > 1 and not _follow_column_all_equal(
            cursor, user_id, publisher_id, media_type, old_key, sorted_targets
        ):
            continue
        target_key = sorted_targets[0][:190]
        if not target_key or target_key == old_key:
            continue
        if (publisher_id, media_type, sorted_targets[0]) not in active_book_keys:
            continue

        # Never INSERT+DELETE when the database treats old_key and target_key as the same PK.
        if _follow_row_matching_keys(
            cursor, user_id, publisher_id, media_type, old_key, [target_key]
        ):
            continue

        candidate_titles = sorted(title for title in candidate_titles_set if title)
        target_title = (
            canonical_titles_by_key.get((publisher_id, target_key))
            or (candidate_titles[0] if candidate_titles else old_title)
        )[:500]
        created_at = row.get("created_at") or datetime.utcnow().replace(microsecond=0)
        cursor.execute(
            "INSERT INTO followed_series "
            "(user_id, publisher_id, series_title, normalized_series, follow_scope, media_type, created_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s) "
            "ON DUPLICATE KEY UPDATE "
            "series_title = COALESCE(NULLIF(series_title, ''), VALUES(series_title)), "
            "follow_scope = IF(follow_scope = 'all' OR VALUES(follow_scope) = 'all', 'all', 'future'), "
            "created_at = LEAST(created_at, VALUES(created_at))",
            (
                user_id,
                publisher_id,
                target_title,
                target_key,
                row.get("follow_scope") or "future",
                media_type,
                created_at,
            ),
        )
        cursor.execute(
            "DELETE FROM followed_series WHERE user_id = %s AND publisher_id = %s "
            "AND normalized_series = %s AND media_type = %s "
            "AND NOT (normalized_series = %s)",
            (user_id, publisher_id, old_key, media_type, target_key),
        )
        migrated += 1
    return migrated


def rebuild_book_metadata() -> int:
    """Recalculate lightweight title-derived fields, hashes, and followed series atomically."""
    with transaction() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT publisher_id, alias_key, canonical_title, canonical_key "
                "FROM series_aliases WHERE approved = TRUE"
            )
            approved_aliases: dict[tuple[int, str], str] = {}
            canonical_titles_by_key: dict[tuple[int, str], str] = {}
            for alias in cursor.fetchall():
                pub_id = int(alias["publisher_id"])
                canon_key = str(alias["canonical_key"])
                canon_title = str(alias.get("canonical_title") or "")
                approved_aliases[(pub_id, str(alias["alias_key"]))] = canon_key
                if canon_title:
                    existing_title = canonical_titles_by_key.get((pub_id, canon_key))
                    if existing_title is None or canon_title < existing_title:
                        canonical_titles_by_key[(pub_id, canon_key)] = canon_title

            cursor.execute(
                "SELECT b.*, p.code AS publisher_code FROM books b "
                "JOIN publishers p ON p.id = b.publisher_id ORDER BY b.id FOR UPDATE"
            )
            rows = cursor.fetchall()
            book_updates: list[tuple[Any, ...]] = []
            change_records: list[tuple[int, str, list[str]]] = []
            active_book_keys: set[tuple[int, str, str]] = set()
            book_key_remaps: dict[tuple[int, str, str], set[str]] = {}
            remapped_book_titles: dict[tuple[int, str, str], set[str]] = {}

            for row in rows:
                publisher_id = int(row["publisher_id"])
                publisher_code = str(row["publisher_code"])
                media_type = str(row["media_type"])
                raw_series = row["series_title"] or infer_series_title(row["title"])
                new_series_title = canonical_series_title(raw_series, publisher_code) or None
                new_series_key = series_key(raw_series, publisher_code) or None
                if new_series_key:
                    new_series_key = approved_aliases.get(
                        (publisher_id, new_series_key),
                        new_series_key,
                    )
                new_volume = extract_volume(row["title"])
                new_edition = detect_edition(row["title"])

                payload = {field: row.get(field) for field in BOOK_FIELDS}
                payload["publisher_code"] = publisher_code
                payload["source_key"] = row["source_key"]
                payload["series_title"] = new_series_title
                payload["series_key"] = new_series_key
                payload["volume_label"] = new_volume
                payload["edition_type"] = new_edition
                new_source_hash = book_content_hash(payload)

                if new_series_key:
                    active_book_keys.add((publisher_id, media_type, new_series_key))

                old_series_key = str(row.get("series_key") or "")
                if old_series_key:
                    group_key = (publisher_id, media_type, old_series_key)
                    book_key_remaps.setdefault(group_key, set()).add(str(new_series_key or ""))
                    if new_series_title:
                        remapped_book_titles.setdefault(group_key, set()).add(new_series_title)

                updated_fields = {
                    "series_title": new_series_title,
                    "series_key": new_series_key,
                    "volume_label": new_volume,
                    "edition_type": new_edition,
                    "source_hash": new_source_hash,
                }
                changed_fields = [
                    field for field, value in updated_fields.items() if row.get(field) != value
                ]
                if changed_fields:
                    book_updates.append(
                        (
                            new_series_title,
                            new_series_key,
                            new_volume,
                            new_edition,
                            new_source_hash,
                            row["id"],
                        )
                    )
                    change_records.append((int(row["id"]), new_source_hash, changed_fields))

            if book_updates:
                cursor.executemany(
                    "UPDATE books SET series_title = %s, series_key = %s, "
                    "volume_label = %s, edition_type = %s, source_hash = %s WHERE id = %s",
                    book_updates,
                )
                for book_id, new_source_hash, changed_fields in change_records:
                    _record_catalog_change(
                        cursor,
                        book_id,
                        "updated",
                        new_source_hash,
                        "manual",
                        changed_fields,
                    )
            _migrate_followed_series_in_tx(
                cursor,
                active_book_keys,
                book_key_remaps,
                remapped_book_titles,
                canonical_titles_by_key,
            )
    return len(rows)


def known_source_keys(source_code: str) -> set[str]:
    """Return stable publisher product keys so details are never downloaded twice."""
    with transaction() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT b.source_key FROM books b JOIN publishers p ON p.id = b.publisher_id "
                "WHERE p.code = %s",
                (source_code,),
            )
            return {str(row["source_key"]) for row in cursor.fetchall()}


def max_source_release_date(source_code: str) -> date | None:
    with transaction() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT MAX(b.release_date) AS latest FROM books b "
                "JOIN publishers p ON p.id = b.publisher_id WHERE p.code = %s",
                (source_code,),
            )
            return cursor.fetchone()["latest"]


def get_sync_state(source_code: str) -> dict[str, Any]:
    with transaction() as connection:
        with connection.cursor() as cursor:
            cursor.execute("SELECT * FROM source_sync_state WHERE source_code = %s", (source_code,))
            row = cursor.fetchone()
    return row or {
        "source_code": source_code,
        "cursor_value": None,
        "cursor_date": None,
        "backfill_completed": False,
    }


def save_sync_state(
    source_code: str,
    cursor_value: str | None,
    cursor_date: date | None,
    mode: str,
) -> None:
    with transaction() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO source_sync_state "
                "(source_code, cursor_value, cursor_date, last_mode, backfill_completed, last_success_at) "
                "VALUES (%s, %s, %s, %s, %s, CURRENT_TIMESTAMP) "
                "ON DUPLICATE KEY UPDATE "
                "cursor_value = COALESCE(VALUES(cursor_value), cursor_value), "
                "cursor_date = CASE "
                "WHEN cursor_date IS NULL THEN VALUES(cursor_date) "
                "WHEN VALUES(cursor_date) IS NULL THEN cursor_date "
                "ELSE GREATEST(cursor_date, VALUES(cursor_date)) END, "
                "last_mode = VALUES(last_mode), "
                "backfill_completed = backfill_completed OR VALUES(backfill_completed), "
                "last_success_at = CURRENT_TIMESTAMP",
                (source_code, cursor_value, cursor_date, mode, mode == "backfill"),
            )


def get_backfill_progress(source_code: str) -> dict[str, dict[str, Any]]:
    with transaction() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT segment, next_page, completed, updated_at "
                "FROM source_backfill_progress WHERE source_code = %s",
                (source_code,),
            )
            return {
                str(row["segment"]): {
                    "next_page": int(row["next_page"]),
                    "completed": bool(row["completed"]),
                    "updated_at": row["updated_at"],
                }
                for row in cursor.fetchall()
            }


def save_backfill_progress(
    source_code: str,
    segment: str,
    next_page: int,
    completed: bool,
) -> None:
    with transaction() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO source_backfill_progress "
                "(source_code, segment, next_page, completed) VALUES (%s, %s, %s, %s) "
                "ON DUPLICATE KEY UPDATE next_page = VALUES(next_page), "
                "completed = VALUES(completed)",
                (source_code, segment[:100], max(int(next_page), 1), completed),
            )
