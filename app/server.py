from __future__ import annotations

import json
import csv
import io
import mimetypes
import re
import secrets
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock
from time import monotonic
from typing import Any
from urllib.parse import parse_qs, urlparse

from .abuse import (
    AUTH_CONFIG_LIMITER, AUTH_LOOKUPS, EMAIL_TEST_QUOTA, GUEST_ISSUE_LIMITER, GUEST_LIMITER,
    LIMITER, LOGIN_LIMITER, PRE_AUTH_LIMITER,
    READ_SESSION_HINTS, UNVERIFIED_LOOKUPS, VERIFIED_LOOKUPS, RequestError,
    category, csv_cell, session_identity, validate_query,
)
from . import guest
from .resource_guards import RESOURCES, ReadDenied, protected_read

from .auth import (
    AuthenticationError,
    OAUTH_STATE_COOKIE,
    SESSION_COOKIE,
    begin_google_login,
    clear_cookie,
    cookie_value,
    current_user,
    finish_google_login,
    logout,
    oauth_state_cookie,
    session_cookie,
)
from .collection import set_owned, remove_owned, save_custom, get_custom
from .home import home_snapshot
from .preferences import get_preferences, set_preferences, visibility_scope, publisher_visible, content_mode, preference_values
from .config import ROOT, get_settings, read_allowlist_user_ids
from .catalog_sync import PROTOCOL_VERSION, ingest_catalog_books
from .models import SYNC_HASH_VERSION
from .crawler import create_job, get_job
from .db import DatabaseUnavailable, close_connection_pools, ensure_schema, ping
from .notifications import (
    NotificationError,
    dispatch_test_email_workflow,
    get_notification_preferences,
    send_test_discord,
    send_test_email,
    set_notification_preferences,
)
from .repository import (
    clear_recommendation_dismissals,
    delete_wishlist,
    dismiss_recommendation,
    export_catalog,
    get_book,
    get_series,
    list_book_recommendations,
    list_books,
    list_publishers,
    list_recommendations,
    list_series,
    quality_report,
    catalog_books,
    catalog_change_feed,
    catalog_manifest,
    catalog_sync_status,
    set_series_follow,
    set_wishlist,
    stats,
    upcoming_books,
)


WEB_ROOT = ROOT / "web"
_INSTANCE_LOCK: Any = None
_HEALTH_CACHE: tuple[tuple[Any, ...], float, bool, dict[str, Any]] | None = None
_HEALTH_CACHE_LOCK = Lock()


def _database_health(settings: Any) -> tuple[bool, dict[str, Any]]:
    """Cache Render's frequent readiness probe without creating repeated TLS sessions."""
    global _HEALTH_CACHE
    key = (settings.db_host, settings.db_port, settings.db_name, settings.db_user)
    now = monotonic()
    with _HEALTH_CACHE_LOCK:
        if _HEALTH_CACHE:
            cached_key, expires_at, ok, payload = _HEALTH_CACHE
            if cached_key == key and now < expires_at:
                return ok, dict(payload)
        try:
            payload = ping()
            ok = True
            ttl = settings.health_cache_seconds
        except Exception as exc:
            payload = {"message": str(exc)}
            ok = False
            ttl = min(settings.health_cache_seconds, 2)
        _HEALTH_CACHE = (key, now + ttl, ok, dict(payload))
        return ok, payload


def _clear_health_cache() -> None:
    global _HEALTH_CACHE
    with _HEALTH_CACHE_LOCK:
        _HEALTH_CACHE = None


def _instance_lock_path(port: int) -> Path:
    return ROOT / f".anishelf.{port}.lock"


def _acquire_instance_lock(port: int) -> bool:
    global _INSTANCE_LOCK
    # Local, staging and production can share a checkout during diagnostics.
    # A per-port lock prevents one environment from blocking another.
    path = _instance_lock_path(port)
    handle = path.open("a+b")
    handle.seek(0)
    if handle.tell() == 0:
        handle.write(b"0")
        handle.flush()
    handle.seek(0)
    try:
        if __import__("os").name == "nt":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return False
    _INSTANCE_LOCK = handle
    return True


def _release_instance_lock() -> None:
    global _INSTANCE_LOCK
    if not _INSTANCE_LOCK:
        return
    try:
        _INSTANCE_LOCK.seek(0)
        if __import__("os").name == "nt":
            import msvcrt

            msvcrt.locking(_INSTANCE_LOCK.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(_INSTANCE_LOCK.fileno(), fcntl.LOCK_UN)
    finally:
        _INSTANCE_LOCK.close()
        _INSTANCE_LOCK = None


class Handler(BaseHTTPRequestHandler):
    server_version = "AniShelf/0.1"

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(15)

    def version_string(self) -> str:
        return self.server_version

    def end_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; "
                         "style-src 'self'; img-src 'self' https: http: data:; "
                         "connect-src 'self'; object-src 'none'; base-uri 'none'; "
                         "frame-ancestors 'none'; form-action 'self'")
        if getattr(self, "_retry_after", 0):
            self.send_header("Retry-After", str(self._retry_after))
        super().end_headers()

    def _rate_check(self, key: str, bucket: str, limit: int = 20, seconds: int = 60, *, limiter=None) -> bool:
        retry = (LIMITER if limiter is None else limiter).check(key, limit, seconds)
        if not retry:
            return True
        self._rate_limited(bucket, retry)
        return False

    def _rate_limited(
        self,
        bucket: str,
        retry: int,
        *,
        message: str | None = None,
        quota_scope: str | None = None,
    ) -> None:
        self._retry_after = retry
        self.close_connection = True
        payload: dict[str, Any] = {
            "error": message or f"操作較頻繁，請等待 {retry} 秒後再試",
            "retry_after": retry,
            "rate_limit_bucket": bucket,
        }
        if quota_scope:
            payload["quota_scope"] = quota_scope
        self._json(payload, HTTPStatus.TOO_MANY_REQUESTS)

    @staticmethod
    def _email_test_limit_message(scope: str, retry: int) -> str:
        if scope == "user_daily":
            return "今日測試信已達上限"
        if scope == "global_hourly":
            return "全站本小時測試信已達上限"
        if scope == "global_daily":
            return "全站今日測試信已達上限"
        if scope == "user_capacity":
            return "測試信請求較頻繁，請稍後再試"
        return f"操作較頻繁，請等待 {retry} 秒後再試"

    def _guard_request(self, parsed: Any, method: str, user: dict | None = None) -> bool:
        bucket = category(parsed.path, method)
        if user is not None:
            return self._rate_check(f"user:{user['id']}:{bucket}", bucket)
        validate_query(parsed)
        peer = str(getattr(self, "client_address", ("unknown",))[0])
        if parsed.path == "/api/auth/config" and method == "GET":
            # Public configuration has no DB work and does not consume OAuth quota.
            return self._rate_check("public-auth-config", bucket, 400, limiter=AUTH_CONFIG_LIMITER)
        if parsed.path.startswith("/auth/"):
            # Login initiation creates DB state before an account exists; do not
            # let an attacker reset this quota by inventing session cookies.
            return self._rate_check(f"oauth:{peer}", bucket, limiter=LOGIN_LIMITER)
        token = cookie_value(self.headers.get("Cookie"), SESSION_COOKIE) or ""
        identity = session_identity(token, peer)
        limiter = LIMITER if token and READ_SESSION_HINTS.known(identity) else PRE_AUTH_LIMITER
        return self._rate_check(f"pre:{identity}:{bucket}", bucket, limiter=limiter)

    def _allowlist_read_user(self, parsed: Any, token: str, allowlist: frozenset[int]) -> dict[str, Any] | None:
        validate_query(parsed)
        session_hash = session_identity(token, "")
        bucket = category(parsed.path, "GET")
        pre_key = f"pre:{session_hash}:{bucket}"
        known = READ_SESSION_HINTS.known(session_hash, allowlist)
        limiter = LIMITER if READ_SESSION_HINTS.known(session_hash) else PRE_AUTH_LIMITER
        ticket = None
        if not known:
            retry, ticket = limiter.reserve(pre_key)
            if retry:
                self._rate_limited(bucket, retry)
                return None  # Never look up an unknown session after its precheck is exhausted.
        allowed, user = self._lookup_user()
        if not allowed:
            return None
        if not user:
            self._json({"error": "Authentication required"}, HTTPStatus.UNAUTHORIZED)
            return None
        if user["id"] in allowlist:
            if ticket is not None:
                limiter.release(pre_key, ticket)
        elif known:
            if not self._rate_check(pre_key, bucket):
                return None
        elif limiter is PRE_AUTH_LIMITER:
            if not self._rate_check(pre_key, bucket):
                return None
        return user

    def _server_failure(self, status: HTTPStatus = HTTPStatus.INTERNAL_SERVER_ERROR) -> None:
        # Never return SQL, credentials, SMTP replies or upstream response bodies.
        import sys
        kind = sys.exc_info()[0]
        print(f"Request failed: {self.path.partition('?')[0][:512]} {kind.__name__ if kind else 'Unavailable'}")
        self._json({"error": "服務暫時無法完成請求，請稍後再試"}, status)

    def do_GET(self) -> None:  # noqa: N802
        try:
            parsed = urlparse(self.path)
            verified_user = None
            allowlist = frozenset()
            if parsed.path == "/api/health":
                self._health()
                return
            if parsed.path.startswith("/api/guest/"):
                self._guest_get(parsed)
                return
            if (parsed.path.startswith("/api/") and not parsed.path.startswith("/api/catalog-sync/")) or parsed.path.startswith("/auth/"):
                if re.fullmatch(
                    r"/api/(?:books(?:/[0-9]+(?:/recommendations)?)?|series(?:/detail)?|"
                    r"upcoming|recommendations|home|stats|publishers)", parsed.path,
                ):
                    allowlist = read_allowlist_user_ids()
                session = cookie_value(self.headers.get("Cookie"), SESSION_COOKIE) if allowlist else ""
                if session:
                    verified_user = self._allowlist_read_user(parsed, session, allowlist)
                    if not verified_user:
                        return
                elif not self._guard_request(parsed, "GET"):
                    return
            if parsed.path == "/api/auth/config":
                self._json({"google_enabled": get_settings().auth_configured})
                return
            if parsed.path == "/api/auth/me":
                allowed, user = self._lookup_user()
                if not allowed:
                    return
                if not self._seed_verified_precheck(parsed, "GET", user):
                    return
                if user and not self._guard_request(parsed, "GET", user):
                    return
                self._json({"authenticated": bool(user), "user": user})
                return
            if parsed.path.startswith("/api/catalog-sync/"):
                if self._require_catalog_sync():
                    self._catalog_sync_get(parsed)
                return
            if parsed.path == "/auth/google":
                self._start_google_login()
                return
            if parsed.path == "/auth/google/callback":
                self._finish_google_login(parsed)
                return
            if not parsed.path.startswith("/api/"):
                self._static(parsed.path)
                return
            user = verified_user or self._require_user(parsed, "GET")
            exempt = bool(user and user["id"] in allowlist)
            if user and (exempt or self._guard_request(parsed, "GET", user)):
                if protected_read(parsed.path):
                    query = {key: values[0] for key, values in parse_qs(parsed.query).items()}
                    admin_only = parsed.path in {"/api/quality", "/api/release-checks"} or (
                        parsed.path.startswith("/api/export.") and query.get("wishlist") != "1" and query.get("collection") != "1")
                    if admin_only and not self._require_admin(user):
                        return
                    with RESOURCES.read(f"user:{user['id']}", parsed.path, query,
                                        exempt_personal_budget=exempt):
                        self._authenticated_get(parsed, user)
                else:
                    self._authenticated_get(parsed, user)
        except ReadDenied as exc:
            self._read_denied(exc)
        except RequestError as exc:
            self.close_connection = True
            self._json({"error": str(exc)}, exc.status)
        except AuthenticationError as exc:
            self._json({"error": "登入驗證失敗，請重新登入"}, HTTPStatus.UNAUTHORIZED)
        except (DatabaseUnavailable, OSError) as exc:
            self._server_failure(HTTPStatus.SERVICE_UNAVAILABLE)
        except (ValueError, KeyError) as exc:
            self._json({"error": str(exc).strip("'")}, HTTPStatus.BAD_REQUEST)
        except Exception as exc:
            self._server_failure()

    def _authenticated_get(self, parsed: Any, user: dict[str, Any]) -> None:
        # Backups retain hidden records; browsing uses the account preference.
        mode = "all" if parsed.path.startswith("/api/export.") else content_mode(user.get("content_mode"), bool(user.get("general_audience")))
        with visibility_scope(mode):
            self._visible_authenticated_get(parsed, user)

    def _visible_authenticated_get(self, parsed: Any, user: dict[str, Any]) -> None:
        user_id = int(user["id"])
        if parsed.path == "/api/resource-guards":
            if self._require_admin(user):
                self._json(RESOURCES.snapshot())
        elif parsed.path == "/api/preferences":
            self._json(preference_values(content_mode(user.get("content_mode"), bool(user.get("general_audience")))))
        elif parsed.path == "/api/books":
            query = {key: values[0] for key, values in parse_qs(parsed.query).items()}
            self._json(list_books(query, user_id, int(query.get("limit", "100")), int(query.get("offset", "0"))))
        elif match := re.fullmatch(r"/api/collection/custom/(\d+)", parsed.path):
            self._json(get_custom(user_id, int(match.group(1))))
        elif match := re.fullmatch(r"/api/books/(\d+)", parsed.path):
            book = get_book(int(match.group(1)), user_id)
            self._json(book or {"error": "Book not found"}, HTTPStatus.OK if book else HTTPStatus.NOT_FOUND)
        elif match := re.fullmatch(r"/api/books/(\d+)/recommendations", parsed.path):
            query = parse_qs(parsed.query)
            self._json({"items": list_book_recommendations(user_id, int(match.group(1)), int(query.get("limit", ["8"])[0]))})
        elif parsed.path == "/api/publishers":
            items = [item for item in list_publishers() if publisher_visible(item["code"])]
            if not user.get("is_admin"):
                public_fields = {"code", "name", "enabled", "book_count"}
                items = [{key: value for key, value in item.items() if key in public_fields} for item in items]
            self._json({"items": items})
        elif parsed.path == "/api/series":
            query = {key: values[0] for key, values in parse_qs(parsed.query).items()}
            self._json(list_series(query, user_id, int(query.get("limit", "100")), int(query.get("offset", "0"))))
        elif parsed.path == "/api/series/detail":
            query = {key: values[0] for key, values in parse_qs(parsed.query).items()}
            series = get_series(
                user_id,
                query.get("publisher", ""),
                query.get("title", ""),
                query.get("media_type", ""),
                series_key_value=query.get("series_key"),
            )
            self._json(series or {"error": "Series not found"}, HTTPStatus.OK if series else HTTPStatus.NOT_FOUND)
        elif parsed.path == "/api/quality":
            if self._require_admin(user):
                self._json(quality_report())
        elif parsed.path == "/api/release-checks":
            if self._require_admin(user):
                from .release_dates import revalidation_summary
                self._json(revalidation_summary())
        elif parsed.path == "/api/upcoming":
            query = parse_qs(parsed.query)
            self._json({"items": upcoming_books(user_id, int(query.get("days", ["31"])[0]))})
        elif parsed.path == "/api/recommendations":
            query = parse_qs(parsed.query)
            self._json(list_recommendations(user_id, int(query.get("limit", ["60"])[0])))
        elif parsed.path in {"/api/export.json", "/api/export.csv"}:
            query = parse_qs(parsed.query)
            wishlist_only = query.get("wishlist", ["0"])[0] == "1"
            collection_only = query.get("collection", ["0"])[0] == "1"
            if not wishlist_only and not collection_only and not self._require_admin(user):
                return
            if parsed.path.endswith(".json"):
                content = json.dumps(
                    export_catalog(user_id, wishlist_only, collection_only),
                    ensure_ascii=False,
                    indent=2,
                    default=str,
                ).encode("utf-8")
                self._download(
                    content,
                    "application/json; charset=utf-8",
                    "anishelf-collection.json" if collection_only else "anishelf-export.json",
                )
            else:
                self._export_csv(user_id, wishlist_only, collection_only)
        elif parsed.path == "/api/calendar.ics":
            query = parse_qs(parsed.query)
            self._export_calendar(user_id, int(query.get("days", ["90"])[0]))
        elif parsed.path == "/api/home":
            self._json(home_snapshot(user_id))
        elif parsed.path == "/api/stats":
            self._json(stats(user_id))
        elif parsed.path == "/api/notification-preferences":
            preferences = get_notification_preferences(user_id)
            settings = get_settings()
            preferences.update(
                {
                    "email_configured": (
                        settings.github_email_test_configured
                        if settings.email_test_mode == "github_actions"
                        else settings.email_configured
                    ),
                    "email_test_mode": settings.email_test_mode,
                    "discord_configured": bool(settings.discord_webhook_url)
                    if user.get("is_admin")
                    else False,
                    "discord_lead_days": list(settings.notification_lead_days)
                    if user.get("is_admin")
                    else [],
                }
            )
            self._json(preferences)
        elif parsed.path == "/api/jobs/latest":
            if self._require_admin(user):
                self._json(get_job() or {})
        elif match := re.fullmatch(r"/api/jobs/(\d+)", parsed.path):
            if not self._require_admin(user):
                return
            job = get_job(int(match.group(1)))
            self._json(job or {"error": "Job not found"}, HTTPStatus.OK if job else HTTPStatus.NOT_FOUND)
        else:
            self._json({"error": "API not found"}, HTTPStatus.NOT_FOUND)

    def _legacy_do_GET(self) -> None:
        parsed = urlparse(self.path)
        try:
            if parsed.path == "/api/health":
                self._health()
            elif parsed.path == "/api/books":
                query = {key: values[0] for key, values in parse_qs(parsed.query).items()}
                self._json(
                    list_books(
                        query,
                        int(query.get("limit", "100")),
                        int(query.get("offset", "0")),
                    )
                )
            elif match := re.fullmatch(r"/api/books/(\d+)", parsed.path):
                book = get_book(int(match.group(1)))
                self._json(book or {"error": "找不到書籍"}, HTTPStatus.OK if book else HTTPStatus.NOT_FOUND)
            elif match := re.fullmatch(r"/api/books/(\d+)/recommendations", parsed.path):
                query = parse_qs(parsed.query)
                self._json(
                    {
                        "items": list_book_recommendations(
                            int(match.group(1)),
                            int(query.get("limit", ["8"])[0]),
                        )
                    }
                )
            elif parsed.path == "/api/publishers":
                self._json({"items": list_publishers()})
            elif parsed.path == "/api/series":
                query = {key: values[0] for key, values in parse_qs(parsed.query).items()}
                self._json(
                    list_series(
                        query,
                        int(query.get("limit", "100")),
                        int(query.get("offset", "0")),
                    )
                )
            elif parsed.path == "/api/series/detail":
                query = {key: values[0] for key, values in parse_qs(parsed.query).items()}
                series = get_series(
                    query.get("publisher", ""),
                    query.get("title", ""),
                    query.get("media_type", ""),
                )
                self._json(
                    series or {"error": "找不到系列"},
                    HTTPStatus.OK if series else HTTPStatus.NOT_FOUND,
                )
            elif parsed.path == "/api/quality":
                self._json(quality_report())
            elif parsed.path == "/api/upcoming":
                query = parse_qs(parsed.query)
                self._json({"items": upcoming_books(int(query.get("days", ["31"])[0]))})
            elif parsed.path == "/api/recommendations":
                query = parse_qs(parsed.query)
                self._json(list_recommendations(int(query.get("limit", ["60"])[0])))
            elif parsed.path == "/api/export.json":
                query = parse_qs(parsed.query)
                self._download(
                    json.dumps(
                        export_catalog(query.get("wishlist", ["0"])[0] == "1"),
                        ensure_ascii=False,
                        indent=2,
                        default=str,
                    ).encode("utf-8"),
                    "application/json; charset=utf-8",
                    "anishelf-export.json",
                )
            elif parsed.path == "/api/export.csv":
                query = parse_qs(parsed.query)
                self._export_csv(query.get("wishlist", ["0"])[0] == "1")
            elif parsed.path == "/api/calendar.ics":
                query = parse_qs(parsed.query)
                self._export_calendar(int(query.get("days", ["90"])[0]))
            elif parsed.path == "/api/stats":
                self._json(stats())
            elif parsed.path == "/api/jobs/latest":
                self._json(get_job() or {})
            elif match := re.fullmatch(r"/api/jobs/(\d+)", parsed.path):
                job = get_job(int(match.group(1)))
                self._json(job or {"error": "找不到更新工作"}, HTTPStatus.OK if job else HTTPStatus.NOT_FOUND)
            else:
                self._static(parsed.path)
        except (DatabaseUnavailable, OSError) as exc:
            self._json({"error": str(exc), "setup_required": True}, HTTPStatus.SERVICE_UNAVAILABLE)
        except (ValueError, KeyError) as exc:
            self._json({"error": str(exc).strip("'")}, HTTPStatus.BAD_REQUEST)
        except Exception as exc:
            self._json({"error": f"系統錯誤：{exc}"}, HTTPStatus.INTERNAL_SERVER_ERROR)

    def do_POST(self) -> None:  # noqa: N802
        try:
            parsed = urlparse(self.path)
            if parsed.path in {"/api/guest/start", "/api/guest/end"}:
                self._guest_session(parsed.path)
                return
            if parsed.path == "/api/guest/resolve":
                expected = urlparse(get_settings().public_url)
                if self.headers.get("Origin", "") != f"{expected.scheme}://{expected.netloc}":
                    raise RequestError("訪客操作必須來自本站", 403)
                visitor = guest.identity(cookie_value(self.headers.get("Cookie"), guest.COOKIE))
                if not visitor:
                    self._json({"error": "訪客識別已過期", "guest_expired": True}, HTTPStatus.UNAUTHORIZED)
                elif self._rate_check(f"guest:{visitor}:browse", "browse", limiter=GUEST_LIMITER):
                    payload = self._body()
                    with RESOURCES.read(f"guest:{visitor}", parsed.path, {}, payload, guest=True):
                        self._json(guest.resolve_series(payload))
                return
            if parsed.path.startswith("/api/guest/"):
                self._json({"error": "訪客私人資料只能保存在瀏覽器"}, HTTPStatus.FORBIDDEN)
                return
            if parsed.path == "/api/catalog-sync/reconcile":
                if not self._require_catalog_sync():
                    return
                from .catalog_reconciliation import preview, apply_pairs
                payload = self._body()
                if payload.get("action") == "preview":
                    result = preview(after_id=payload.get("after_id", 0))
                elif payload.get("action") == "apply":
                    result = apply_pairs(payload.get("pairs"))
                    RESOURCES.invalidate()
                else:
                    raise ValueError("無效的整併操作")
                self._json({"protocol_version": PROTOCOL_VERSION, **result})
                return
            if parsed.path == "/api/catalog-sync/books":
                if not self._require_catalog_sync():
                    return
                payload = self._body()
                result = ingest_catalog_books(payload.get("items"))
                RESOURCES.invalidate()
                self._json(
                    {
                        "protocol_version": PROTOCOL_VERSION,
                        **result,
                    },
                    HTTPStatus.ACCEPTED,
                )
                return
            if not self._guard_request(parsed, "POST"):
                return
            user = self._require_user(parsed, "POST")
            if not user or not self._require_csrf(user):
                return
            if not self._guard_request(parsed, "POST", user):
                return
            if parsed.path == "/api/auth/logout":
                logout(self.headers.get("Cookie"))
                token = cookie_value(self.headers.get("Cookie"), SESSION_COOKIE)
                READ_SESSION_HINTS.forget(session_identity(token, ""))
                self._json({"ok": True}, cookies=[clear_cookie(SESSION_COOKIE)])
                return
            payload = self._body()
            user_id = int(user["id"])
            if parsed.path in {"/api/guest-import/preview", "/api/guest-import/apply"}:
                from .guest_import import migrate
                if parsed.path.endswith("/apply") and not self._rate_check(f"guest-import:{user_id}", "write", 1):
                    return
                self._json(migrate(user_id, payload.get("data"), apply=parsed.path.endswith("/apply"), token=payload.get("token", "")))
            elif parsed.path == "/api/preferences":
                self._json(set_preferences(user_id, payload))
            elif parsed.path == "/api/update":
                if not self._require_admin(user):
                    return
                job_id = create_job(str(payload.get("source", "all")), force=bool(payload.get("force", True)))
                if job_id is None:
                    self._json({"job_id": None, "status": "skipped", "reason": "cooldown"})
                else:
                    self._json({"job_id": job_id, "status": "queued"}, HTTPStatus.ACCEPTED)
            elif parsed.path == "/api/series/follow":
                raw_series_key = payload.get("series_key")
                if raw_series_key is not None and not isinstance(raw_series_key, str):
                    raise ValueError("無效的系列識別")
                set_series_follow(
                    user_id,
                    str(payload.get("publisher") or ""),
                    str(payload.get("series_title") or ""),
                    str(payload.get("media_type") or "unknown"),
                    bool(payload.get("following", True)),
                    str(payload.get("scope") or "future"),
                    series_key_value=raw_series_key,
                )
                self._json({"ok": True})
            elif parsed.path == "/api/recommendations/dismiss":
                dismiss_recommendation(user_id, int(payload.get("book_id", 0)))
                self._json({"ok": True})
            elif parsed.path == "/api/notification-preferences":
                self._json(set_notification_preferences(user_id, payload))
            elif parsed.path == "/api/notifications/test-email":
                retry, scope = EMAIL_TEST_QUOTA.check(user_id)
                if retry:
                    self._rate_limited(
                        "notification-test",
                        retry,
                        message=self._email_test_limit_message(scope, retry),
                        quota_scope=scope,
                    )
                    return
                settings = get_settings()
                if settings.email_test_mode == "github_actions":
                    result = dispatch_test_email_workflow(
                        settings=settings,
                        user_id=user_id,
                    )
                    message = "測試信已排入寄送，通常會在 1 分鐘內送達"
                else:
                    result = send_test_email(
                        settings=settings,
                        recipient=str(user.get("email") or ""),
                    )
                    message = "測試信已寄出，請查看收件匣"
                self._json({**result, "message": message})
            elif parsed.path == "/api/notifications/test-discord":
                if not self._require_admin(user):
                    return
                if not self._rate_check("discord-test-global", "notification-test", 1):
                    return
                settings = get_settings()
                result = send_test_discord(
                    webhook_url=settings.discord_webhook_url,
                    public_url=settings.public_url,
                )
                self._json({**result, "message": "Discord 測試訊息已送出"})
            elif parsed.path == "/api/collection/custom":
                self._json({"ok": True, "collection_id": save_custom(user_id, payload)})
            elif match := re.fullmatch(r"/api/collection/custom/(\d+)", parsed.path):
                self._json({"ok": True, "collection_id": save_custom(user_id, payload, int(match.group(1)))})
            elif match := re.fullmatch(r"/api/collection/book/(\d+)", parsed.path):
                set_owned(user_id, int(match.group(1)), payload)
                self._json({"ok": True})
            elif match := re.fullmatch(r"/api/wishlist/(\d+)", parsed.path):
                set_wishlist(
                    user_id,
                    int(match.group(1)),
                    str(payload.get("state", "wanted")),
                    str(payload.get("notes", "")),
                    bool(payload["follow_series"]) if "follow_series" in payload else None,
                    int(payload.get("priority", 0)),
                    str(payload.get("store_name", "")),
                    str(payload.get("order_number", "")),
                    int(payload["paid_price"]) if str(payload.get("paid_price", "")).isdigit() else None,
                    str(payload.get("owned_format", "paper")),
                    str(payload.get("purchased_at", "")) or None,
                    str(payload.get("follow_scope", "future")),
                )
                self._json({"ok": True})
            else:
                self._json({"error": "API not found"}, HTTPStatus.NOT_FOUND)
        except ReadDenied as exc:
            self._read_denied(exc)
        except RequestError as exc:
            self.close_connection = True
            self._json({"error": str(exc)}, exc.status)
        except (DatabaseUnavailable, OSError) as exc:
            self._server_failure(HTTPStatus.SERVICE_UNAVAILABLE)
        except (ValueError, KeyError) as exc:
            self._json({"error": str(exc).strip("'")}, HTTPStatus.BAD_REQUEST)
        except NotificationError as exc:
            self._json({"error": "通知暫時無法寄送，請稍後再試"}, HTTPStatus.BAD_GATEWAY)
        except Exception as exc:
            self._server_failure()

    def _legacy_do_POST(self) -> None:
        parsed = urlparse(self.path)
        try:
            payload = self._body()
            if parsed.path == "/api/update":
                job_id = create_job(
                    str(payload.get("source", "all")),
                    force=bool(payload.get("force", True)),
                )
                if job_id is None:
                    self._json(
                        {"job_id": None, "status": "skipped", "reason": "cooldown"},
                        HTTPStatus.OK,
                    )
                else:
                    self._json({"job_id": job_id, "status": "queued"}, HTTPStatus.ACCEPTED)
            elif parsed.path == "/api/series/follow":
                set_series_follow(
                    str(payload.get("publisher", "")),
                    str(payload.get("series_title", "")),
                    str(payload.get("media_type", "unknown")),
                    bool(payload.get("following", True)),
                )
                self._json({"ok": True})
            elif parsed.path == "/api/recommendations/dismiss":
                dismiss_recommendation(int(payload.get("book_id", 0)))
                self._json({"ok": True})
            elif match := re.fullmatch(r"/api/wishlist/(\d+)", parsed.path):
                set_wishlist(
                    int(match.group(1)),
                    str(payload.get("state", "wanted")),
                    str(payload.get("notes", "")),
                    bool(payload.get("follow_series", False)),
                    int(payload.get("priority", 0)),
                    str(payload.get("store_name", "")),
                    str(payload.get("order_number", "")),
                    int(payload["paid_price"]) if str(payload.get("paid_price", "")).isdigit() else None,
                    str(payload.get("owned_format", "paper")),
                )
                self._json({"ok": True})
            else:
                self._json({"error": "找不到 API"}, HTTPStatus.NOT_FOUND)
        except (DatabaseUnavailable, OSError) as exc:
            self._json({"error": str(exc), "setup_required": True}, HTTPStatus.SERVICE_UNAVAILABLE)
        except (ValueError, KeyError) as exc:
            self._json({"error": str(exc).strip("'")}, HTTPStatus.BAD_REQUEST)
        except Exception as exc:
            self._json({"error": f"系統錯誤：{exc}"}, HTTPStatus.INTERNAL_SERVER_ERROR)

    def do_DELETE(self) -> None:  # noqa: N802
        try:
            parsed = urlparse(self.path)
            if not self._guard_request(parsed, "DELETE"):
                return
            user = self._require_user(parsed, "DELETE")
            if not user or not self._require_csrf(user):
                return
            if not self._guard_request(parsed, "DELETE", user):
                return
            user_id = int(user["id"])
            if parsed.path == "/api/recommendations/dismissals":
                clear_recommendation_dismissals(user_id)
                self._json({"ok": True})
                return
            owned_match = re.fullmatch(r"/api/collection/(\d+)", parsed.path)
            if owned_match:
                remove_owned(user_id, int(owned_match.group(1)))
                self._json({"ok": True})
                return
            match = re.fullmatch(r"/api/wishlist/(\d+)", parsed.path)
            if not match:
                self._json({"error": "API not found"}, HTTPStatus.NOT_FOUND)
                return
            delete_wishlist(user_id, int(match.group(1)))
            self._json({"ok": True})
        except RequestError as exc:
            self.close_connection = True
            self._json({"error": str(exc)}, exc.status)
        except (ValueError, KeyError) as exc:
            self._json({"error": str(exc).strip("'")}, HTTPStatus.BAD_REQUEST)
        except Exception:
            self._server_failure()

    def _legacy_do_DELETE(self) -> None:
        parsed = urlparse(self.path)
        try:
            if parsed.path == "/api/recommendations/dismissals":
                clear_recommendation_dismissals()
                self._json({"ok": True})
                return
            match = re.fullmatch(r"/api/wishlist/(\d+)", parsed.path)
            if not match:
                self._json({"error": "找不到 API"}, HTTPStatus.NOT_FOUND)
                return
            delete_wishlist(int(match.group(1)))
            self._json({"ok": True})
        except Exception as exc:
            self._json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)

    def _require_user(self, parsed, method) -> dict[str, Any] | None:
        allowed, user = self._lookup_user()
        if not allowed or not self._seed_verified_precheck(parsed, method, user):
            return None
        if not user:
            self._json({"error": "Authentication required"}, HTTPStatus.UNAUTHORIZED)
        return user

    def _seed_verified_precheck(self, parsed, method, user):
        if not user or not getattr(self, "_new_session_hint", None):
            return True
        bucket = category(parsed.path, method)
        return self._rate_check(f"pre:{self._new_session_hint}:{bucket}", bucket)

    def _lookup_user(self):
        cookie = self.headers.get("Cookie")
        token = cookie_value(cookie, SESSION_COOKIE)
        self._new_session_hint = None
        if not token:
            return True, None  # No DB work to budget without a session cookie.
        identity = session_identity(token, "")
        known = READ_SESSION_HINTS.known(identity)
        lane, limit = ("verified", VERIFIED_LOOKUPS) if known else ("unverified", UNVERIFIED_LOOKUPS)
        if not self._rate_check(lane, "auth", limit, limiter=AUTH_LOOKUPS):
            return False, None
        user = current_user(cookie)
        if user:
            READ_SESSION_HINTS.remember(identity, user["id"])
            if not known:
                self._new_session_hint = identity
        elif known:
            READ_SESSION_HINTS.forget(identity)
        return True, user

    def _guest_session(self, path: str) -> None:
        settings = get_settings()
        expected = urlparse(settings.public_url)
        origin = self.headers.get("Origin", "")
        if origin != f"{expected.scheme}://{expected.netloc}":
            raise RequestError("訪客操作必須來自本站", 403)
        self._body()
        token = cookie_value(self.headers.get("Cookie"), guest.COOKIE)
        visitor = guest.identity(token)
        if visitor:
            if not self._rate_check(f"guest:{visitor}:auth", "auth", limiter=GUEST_LIMITER):
                return
        else:
            peer = str(getattr(self, "client_address", ("unknown",))[0])
            # Only issuance is source-limited. Verified visitors have independent
            # quotas even behind Render's proxy; no spoofable forwarded IP used.
            if not self._rate_check(f"guest-issue:{peer}", "auth", limiter=GUEST_ISSUE_LIMITER):
                return
        if path.endswith("/end"):
            self._json({"ok": True}, cookies=[clear_cookie(guest.COOKIE)])
            return
        if not visitor:
            visitor, token = guest.issue()
        self._json({"guest": True, "id": "guest:" + visitor, "display_name": "訪客", "is_guest": True,
                    "is_admin": False, "general_audience": True}, cookies=[guest.cookie(token, bool(settings.cloud_mode))])

    def _guest_get(self, parsed: Any) -> None:
        validate_query(parsed)
        visitor = guest.identity(cookie_value(self.headers.get("Cookie"), guest.COOKIE))
        if not visitor:
            self._json({"error": "訪客識別已過期", "guest_expired": True}, HTTPStatus.UNAUTHORIZED)
            return
        path = parsed.path.removeprefix("/api/guest/")
        bucket = category("/api/" + path, "GET")
        if path == "book-batch":
            bucket = "browse"
        if not self._rate_check(f"guest:{visitor}:{bucket}", bucket, limiter=GUEST_LIMITER):
            return
        query = {key: values[0] for key, values in parse_qs(parsed.query).items()}
        self._json(RESOURCES.public(f"guest:{visitor}", path, query,
                                   lambda: guest.public_get(path, query)))

    def _read_denied(self, exc: ReadDenied) -> None:
        self._retry_after = exc.retry_after
        self.close_connection = True
        self._json({"error": str(exc), "retry_after": exc.retry_after,
                    "rate_limit_bucket": "read-budget" if exc.status == 429 else "read-overload",
                    "read_protection": True}, exc.status)

    def _require_admin(self, user: dict[str, Any]) -> bool:
        if user.get("role") != "admin":
            self._json({"error": "Administrator permission required"}, HTTPStatus.FORBIDDEN)
            return False
        return True

    def _require_csrf(self, user: dict[str, Any]) -> bool:
        expected = str(user.get("csrf_token") or "")
        supplied = self.headers.get("X-CSRF-Token", "")
        if not expected or not secrets.compare_digest(expected, supplied):
            self._json({"error": "Invalid CSRF token"}, HTTPStatus.FORBIDDEN)
            return False
        return True

    def _require_catalog_sync(self) -> bool:
        settings = get_settings()
        if not settings.catalog_sync_configured:
            self._json(
                {"error": "Catalog sync is not configured"},
                HTTPStatus.SERVICE_UNAVAILABLE,
            )
            return False
        authorization = self.headers.get("Authorization", "")
        prefix = "Bearer "
        supplied = authorization[len(prefix) :] if authorization.startswith(prefix) else ""
        if not supplied or not secrets.compare_digest(settings.catalog_sync_token, supplied):
            peer = str(getattr(self, "client_address", ("unknown",))[0])
            if not self._rate_check(f"bad-sync:{peer}", "auth"):
                return False
            self._json({"error": "Invalid catalog sync token"}, HTTPStatus.UNAUTHORIZED)
            return False
        return True

    def _catalog_sync_get(self, parsed: Any) -> None:
        query = {key: values[0] for key, values in parse_qs(parsed.query).items()}
        if parsed.path == "/api/catalog-sync/status":
            self._json(
                {
                    "protocol_version": PROTOCOL_VERSION,
                    "sync_hash_version": SYNC_HASH_VERSION,
                    "audience_classification_version": 1,
                    "source_aliases_version": 1,
                    **catalog_sync_status(),
                }
            )
        elif parsed.path == "/api/catalog-sync/aliases":
            from .catalog_reconciliation import alias_page
            self._json({"protocol_version": PROTOCOL_VERSION,
                        **alias_page(int(query.get("after_id", "0")), int(query.get("limit", "100")))})
        elif parsed.path == "/api/catalog-sync/manifest":
            self._json(
                {
                    "protocol_version": PROTOCOL_VERSION,
                    "sync_hash_version": SYNC_HASH_VERSION,
                    **catalog_manifest(
                        int(query.get("after_id", "0")), int(query.get("limit", "500"))
                    ),
                }
            )
        elif parsed.path == "/api/catalog-sync/books":
            status = catalog_sync_status()
            self._json(
                {
                    "protocol_version": PROTOCOL_VERSION,
                    "snapshot_change_id": status["latest_change_id"],
                    **catalog_books(
                        int(query.get("after_id", "0")), int(query.get("limit", "500"))
                    ),
                }
            )
        elif parsed.path == "/api/catalog-sync/changes":
            self._json(
                {
                    "protocol_version": PROTOCOL_VERSION,
                    **catalog_change_feed(
                        int(query.get("after", "0")), int(query.get("limit", "500"))
                    ),
                }
            )
        else:
            self._json({"error": "Catalog sync API not found"}, HTTPStatus.NOT_FOUND)

    def _start_google_login(self) -> None:
        location, state = begin_google_login()
        self._redirect(location, [oauth_state_cookie(state)])

    def _finish_google_login(self, parsed: Any) -> None:
        query = parse_qs(parsed.query)
        if query.get("error"):
            raise AuthenticationError("Google 登入已取消")
        state = query.get("state", [""])[0]
        code = query.get("code", [""])[0]
        cookie_state = cookie_value(self.headers.get("Cookie"), OAUTH_STATE_COOKIE)
        token, user = finish_google_login(code, state, cookie_state)
        READ_SESSION_HINTS.remember(session_identity(token, ""), user["id"])
        self._redirect(
            "/",
            [
                session_cookie(token),
                clear_cookie(OAUTH_STATE_COOKIE, path="/auth/google/callback"),
            ],
        )

    def _redirect(self, location: str, cookies: list[str] | None = None) -> None:
        self.send_response(HTTPStatus.SEE_OTHER)
        self.send_header("Location", location)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        for cookie in cookies or []:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()

    def _health(self) -> None:
        settings = get_settings()
        if not settings.database_configured:
            self._json(
                {"ok": False, "configured": False, "message": "MySQL 尚未初始化"},
                HTTPStatus.SERVICE_UNAVAILABLE,
            )
            return
        ok, info = _database_health(settings)
        if ok:
            self._json({"ok": True, "configured": True, **info})
        else:
            self._json(
                {"ok": False, "configured": True, "message": "資料庫暫時無法連線"},
                HTTPStatus.SERVICE_UNAVAILABLE,
            )

    def _static(self, request_path: str) -> None:
        relative = "index.html" if request_path in {"", "/"} else request_path.lstrip("/")
        path = (WEB_ROOT / relative).resolve()
        if WEB_ROOT.resolve() not in path.parents and path != WEB_ROOT.resolve():
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        if not path.is_file():
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        content = path.read_bytes()
        mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", f"{mime}; charset=utf-8" if mime.startswith("text/") else mime)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(content)

    def _body(self) -> dict[str, Any]:
        if self.headers.get("Transfer-Encoding"):
            raise RequestError("不支援的請求編碼")
        lengths = self.headers.get_all("Content-Length") if hasattr(self.headers, "get_all") else [self.headers.get("Content-Length", "0")]
        if lengths and len(lengths) > 1:
            raise RequestError("重複的請求長度")
        raw_length = self.headers.get("Content-Length", "0")
        if not raw_length.isascii() or not raw_length.isdigit():
            raise RequestError("無效的請求長度")
        length = int(raw_length)
        large_body = {"/api/catalog-sync/books", "/api/guest-import/preview", "/api/guest-import/apply"}
        maximum = 1_000_000 if urlparse(self.path).path in large_body else 65_536
        if length > maximum:
            raise RequestError("請求內容過大", 413)
        if not length:
            return {}
        if self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != "application/json":
            raise RequestError("請使用 JSON 格式", 415)
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeError, RecursionError):
            raise RequestError("無效的 JSON 內容") from None
        if not isinstance(payload, dict):
            raise RequestError("JSON 內容必須為物件")
        return payload

    def _json(
        self,
        payload: Any,
        status: HTTPStatus = HTTPStatus.OK,
        cookies: list[str] | None = None,
    ) -> None:
        content = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        for cookie in cookies or []:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(content)

    def _download(self, content: bytes, mime: str, filename: str) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(content)

    def _export_csv(
        self,
        user_id: int,
        wishlist_only: bool,
        collection_only: bool = False,
    ) -> None:
        data = export_catalog(user_id, wishlist_only, collection_only)
        output = io.StringIO()
        fields = [
            "publisher_name",
            "title",
            "series_title",
            "volume_label",
            "edition_type",
            "media_type",
            "author",
            "isbn",
            "release_date",
            "release_status",
            "list_price",
            "wishlist_state",
            "wishlist_priority",
            "wishlist_store",
            "wishlist_order_number",
            "wishlist_paid_price",
            "wishlist_format",
            "wishlist_purchased_at",
            "source_url",
        ]
        writer = csv.DictWriter(output, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows({key: csv_cell(value) for key, value in item.items()} for item in data["items"])
        self._download(
            ("\ufeff" + output.getvalue()).encode("utf-8"),
            "text/csv; charset=utf-8",
            "anishelf-collection.csv" if collection_only else "anishelf-export.csv",
        )

    def _export_calendar(self, user_id: int, days: int) -> None:
        lines = [
            "BEGIN:VCALENDAR",
            "VERSION:2.0",
            "PRODID:-//AniShelf//Release Calendar//ZH-TW",
            "CALSCALE:GREGORIAN",
        ]
        for book in upcoming_books(user_id, days):
            if not book["release_date"]:
                continue
            stamp = book["release_date"].replace("-", "")
            title = str(book["title"]).replace("\\", "\\\\").replace(",", "\\,").replace(";", "\\;")
            lines.extend(
                [
                    "BEGIN:VEVENT",
                    f"UID:anishelf-{book['id']}@local",
                    f"DTSTART;VALUE=DATE:{stamp}",
                    f"SUMMARY:{title}",
                    f"DESCRIPTION:{book['publisher_name']} / {book.get('author') or '作者未提供'}",
                    f"URL:{book['source_url']}",
                    "END:VEVENT",
                ]
            )
        lines.append("END:VCALENDAR")
        self._download(
            ("\r\n".join(lines) + "\r\n").encode("utf-8"),
            "text/calendar; charset=utf-8",
            "anishelf-calendar.ics",
        )

    def log_message(self, format: str, *args: Any) -> None:
        # OAuth callback query strings contain one-time credentials. Never log them.
        print(f"[{self.log_date_time_string()}] {getattr(self, 'command', '?')} "
              f"{getattr(self, 'path', '').partition('?')[0][:512]} {args[1] if len(args) > 1 else ''}")


def main() -> None:
    settings = get_settings()
    if not _acquire_instance_lock(settings.port):
        print(f"AniShelf 已在執行：http://{settings.host}:{settings.port}")
        return
    schema_ready = False
    if settings.database_configured:
        try:
            ensure_schema()
            schema_ready = True
        except Exception as exc:
            print(f"MySQL schema 檢查失敗：{exc}")
    try:
        server = ThreadingHTTPServer((settings.host, settings.port), Handler)
    except Exception:
        _release_instance_lock()
        raise
    print(f"AniShelf 已啟動：http://{settings.host}:{settings.port}")
    if not settings.database_configured:
        print("MySQL 尚未初始化；請先執行 python anishelf.py setup")
    elif schema_ready and settings.auto_update:
        try:
            job_id = create_job("all", force=False)
            if job_id:
                print(f"已自動開始六家出版社資料更新（工作 #{job_id}）")
            else:
                print("六小時內已執行過更新，略過本次啟動更新")
        except Exception as exc:
            print(f"啟動時自動更新失敗：{exc}")
    elif schema_ready:
        print("雲端模式已關閉網站啟動更新；資料更新交由排程工作執行")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nAniShelf 已停止")
    finally:
        server.server_close()
        close_connection_pools()
        _release_instance_lock()


if __name__ == "__main__":
    main()
