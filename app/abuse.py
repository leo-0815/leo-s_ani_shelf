"""Process-local, bounded guards. No database or external cache per request."""
from __future__ import annotations

from collections import OrderedDict, deque
from hashlib import sha256
from math import ceil
from threading import Lock
from time import monotonic
from urllib.parse import parse_qs


class RequestError(ValueError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


class SlidingWindow:
    def __init__(self, clock=monotonic, capacity: int = 4096):
        self.clock = clock
        self.capacity = capacity
        self.entries: dict[str, deque[tuple[float, object | None]]] = {}
        self.lock = Lock()
        self.last_cleanup = float("-inf")

    def check(self, key: str, limit: int = 20, seconds: int = 60) -> int:
        """Return zero when allowed, otherwise seconds until retry; atomic."""
        return self._check(key, limit, seconds, None)

    def reserve(self, key: str, limit: int = 20, seconds: int = 60) -> tuple[int, object | None]:
        """Take a provisional slot that may be released after authentication."""
        ticket = object()
        retry = self._check(key, limit, seconds, ticket)
        return retry, None if retry else ticket

    def release(self, key: str, ticket: object) -> None:
        with self.lock:
            queue = self.entries.get(key)
            if not queue:
                return
            for index, (_, receipt) in enumerate(queue):
                if receipt is ticket:
                    del queue[index]
                    if not queue:
                        self.entries.pop(key, None)
                    break

    def _check(self, key: str, limit: int, seconds: int, ticket: object | None) -> int:
        with self.lock:
            now = self.clock()
            if now - self.last_cleanup >= 1:
                # All windows are <= 60 seconds. Never evict active keys to admit
                # attacker-controlled identities (that would reset their quota).
                self.entries = {k: v for k, v in self.entries.items() if v and v[-1][0] > now - 60}
                self.last_cleanup = now
            queue = self.entries.get(key)
            if queue is None:
                if len(self.entries) >= self.capacity:
                    return 60
                queue = self.entries[key] = deque()
            while queue and queue[0][0] <= now - seconds:
                queue.popleft()
            if len(queue) >= limit:
                return max(1, ceil(queue[0][0] + seconds - now))
            queue.append((now, ticket))
            return 0


class ReadSessionHints:
    """Bounded, short-lived precheck hints. Never an authentication cache."""

    def __init__(self, clock=monotonic, capacity: int = 128, ttl: int = 60):
        self.clock, self.capacity, self.ttl = clock, capacity, ttl
        self.lock = Lock()
        self.entries: OrderedDict[str, tuple[int, float]] = OrderedDict()

    def known(self, session_hash: str, allowlist: frozenset[int] | None = None) -> bool:
        with self.lock:
            hint = self.entries.get(session_hash)
            if hint is None:
                return False
            user_id, expires = hint
            if expires <= self.clock():
                self.entries.pop(session_hash, None)
                return False
            return allowlist is None or user_id in allowlist

    def remember(self, session_hash: str, user_id: int) -> None:
        with self.lock:
            self.entries[session_hash] = (user_id, self.clock() + self.ttl)
            self.entries.move_to_end(session_hash)
            if len(self.entries) > self.capacity:
                self.entries.popitem(last=False)

    def forget(self, session_hash: str) -> None:
        with self.lock:
            self.entries.pop(session_hash, None)


EMAIL_TEST_COOLDOWN_SECONDS = 60
EMAIL_TEST_USER_DAILY_LIMIT = 3
EMAIL_TEST_GLOBAL_HOURLY_LIMIT = 10
EMAIL_TEST_GLOBAL_DAILY_LIMIT = 30
EMAIL_TEST_HOUR_SECONDS = 3600
EMAIL_TEST_DAY_SECONDS = 86400


class TestEmailQuota:
    """Bounded, atomic per-user and site-wide quota for test-email sends."""

    def __init__(
        self,
        clock=monotonic,
        *,
        capacity: int = 4096,
        cooldown_seconds: int = EMAIL_TEST_COOLDOWN_SECONDS,
        user_daily_limit: int = EMAIL_TEST_USER_DAILY_LIMIT,
        global_hourly_limit: int = EMAIL_TEST_GLOBAL_HOURLY_LIMIT,
        global_daily_limit: int = EMAIL_TEST_GLOBAL_DAILY_LIMIT,
    ):
        self.clock = clock
        self.capacity = capacity
        self.cooldown_seconds = cooldown_seconds
        self.user_daily_limit = user_daily_limit
        self.global_hourly_limit = global_hourly_limit
        self.global_daily_limit = global_daily_limit
        self.lock = Lock()
        self.users: dict[int, deque[float]] = {}
        self.global_events: deque[float] = deque()
        self.last_cleanup = float("-inf")

    def check(self, user_id: int) -> tuple[int, str]:
        """Return (0, '') when allowed, otherwise (retry_after_seconds, scope)."""
        with self.lock:
            now = self.clock()
            day_cutoff = now - EMAIL_TEST_DAY_SECONDS
            hour_cutoff = now - EMAIL_TEST_HOUR_SECONDS
            if now - self.last_cleanup >= 1:
                self.users = {
                    uid: queue
                    for uid, queue in self.users.items()
                    if queue and queue[-1] > day_cutoff
                }
                self.last_cleanup = now
            while self.global_events and self.global_events[0] <= day_cutoff:
                self.global_events.popleft()
            user_queue = self.users.get(user_id)
            if user_queue is not None:
                while user_queue and user_queue[0] <= day_cutoff:
                    user_queue.popleft()
                if not user_queue:
                    self.users.pop(user_id, None)
                    user_queue = None

            if self.user_daily_limit <= 0:
                return max(1, self.cooldown_seconds), "user_daily"
            if user_queue is not None:
                if len(user_queue) >= self.user_daily_limit:
                    return max(1, ceil(user_queue[0] + EMAIL_TEST_DAY_SECONDS - now)), "user_daily"
                if self.cooldown_seconds > 0 and user_queue[-1] > now - self.cooldown_seconds:
                    return max(1, ceil(user_queue[-1] + self.cooldown_seconds - now)), "user_cooldown"
            elif len(self.users) >= self.capacity:
                return max(1, self.cooldown_seconds), "user_capacity"

            if self.global_daily_limit <= 0:
                return max(1, self.cooldown_seconds), "global_daily"
            if len(self.global_events) >= self.global_daily_limit:
                return max(1, ceil(self.global_events[0] + EMAIL_TEST_DAY_SECONDS - now)), "global_daily"

            if self.global_hourly_limit <= 0:
                return max(1, self.cooldown_seconds), "global_hourly"
            hourly_count = 0
            oldest_in_hour: float | None = None
            for ts in self.global_events:
                if ts > hour_cutoff:
                    if oldest_in_hour is None:
                        oldest_in_hour = ts
                    hourly_count += 1
            if hourly_count >= self.global_hourly_limit and oldest_in_hour is not None:
                return max(1, ceil(oldest_in_hour + EMAIL_TEST_HOUR_SECONDS - now)), "global_hourly"

            if user_queue is None:
                user_queue = self.users[user_id] = deque()
            user_queue.append(now)
            self.global_events.append(now)
            return 0, ""


LIMITER = SlidingWindow()
PRE_AUTH_LIMITER = SlidingWindow()
GUEST_LIMITER = SlidingWindow()
GUEST_ISSUE_LIMITER = SlidingWindow()
LOGIN_LIMITER = SlidingWindow()
AUTH_CONFIG_LIMITER = SlidingWindow(capacity=1)
AUTH_LOOKUPS = SlidingWindow(capacity=2)
EMAIL_TEST_QUOTA = TestEmailQuota()
# Preserve the 400/minute aggregate DB bound, but reserve a lane for
# recently verified sessions. A hint never replaces the DB check.
UNVERIFIED_LOOKUPS = 100
VERIFIED_LOOKUPS = 300
READ_SESSION_HINTS = ReadSessionHints()


def category(path: str, method: str) -> str:
    if path == "/api/auth/config" and method == "GET":
        return "metadata"
    if path.startswith("/auth/") or path.startswith("/api/auth/"):
        return "auth"
    if path.startswith("/api/notifications/test-"):
        return "notification-test"
    if path == "/api/update":
        return "update"
    if path.startswith("/api/export.") or path == "/api/calendar.ics":
        return "export"
    if method != "GET":
        return "write"
    if "recommendations" in path:
        return "recommendations"
    if path.startswith("/api/books") or path.startswith("/api/series") or path == "/api/upcoming":
        return "browse"
    return "metadata"


def session_identity(token: str, peer: str) -> str:
    # No raw credentials or cookies retained in limiter state; forwarding headers
    # are deliberately ignored (they must not provide a spoofable quota bypass).
    return "session:" + sha256(token.encode()).hexdigest() if token else "peer:" + peer


def validate_query(parsed) -> None:
    if len(parsed.geturl()) > 8192:
        raise RequestError("網址過長", 414)
    for part in parsed.path.split("/"):
        if part.isdecimal() and (not part.isascii() or len(part) > 18):
            raise RequestError("無效的書目識別碼")
    try:
        query = parse_qs(parsed.query, keep_blank_values=True, max_num_fields=32)
    except ValueError:
        raise RequestError("查詢參數過多") from None
    if any(len(values) != 1 for values in query.values()):
        raise RequestError("查詢參數不可重複")
    for key, values in query.items():
        maximum = 200 if key == "q" else 300 if key == "title" else 1000
        if len(key) > 64 or len(values[0]) > maximum:
            raise RequestError("查詢文字過長")
    if parsed.path.startswith("/auth/") or parsed.path.startswith("/api/catalog-sync/"):
        return  # OAuth token lengths and existing machine pagination are distinct.
    for key, maximum in (("limit", 200), ("offset", 1_000_000), ("days", 366)):
        if key in query:
            value = query[key][0]
            minimum = 0 if key == "offset" else 1
            if not value.isascii() or not value.isdigit() or not minimum <= int(value) <= maximum:
                raise RequestError(f"{key} 超出允許範圍")
    sorts = {"", "release_asc", "title_asc", "added_desc", "updated_desc", "purchased_desc"}
    if "sort" in query and query["sort"][0] not in sorts:
        raise RequestError("不支援的排序")
    if "content_filter" in query:
        from .filters import content_filter_sql
        try:
            content_filter_sql(query["content_filter"][0])
        except ValueError as exc:
            raise RequestError(str(exc)) from exc


def csv_cell(value):
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value
