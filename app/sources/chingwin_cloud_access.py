"""Stop normal scheduled requests when Ching Win explicitly gates access."""
from __future__ import annotations

import re
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from urllib.parse import urlsplit


class ChingwinCloudPaused(RuntimeError):
    pass


@dataclass
class CloudAccess:
    reason: str | None = None

    def require_open(self) -> None:
        if self.reason:
            raise ChingwinCloudPaused(self.reason)

    def pause(self, reason: str) -> None:
        self.reason = self.reason or reason
        self.require_open()


_ACCESS: ContextVar[CloudAccess | None] = ContextVar("chingwin_cloud_access", default=None)
CHINGWIN_HOSTS = frozenset({"www.ching-win.com.tw", "ching-win.com.tw"})
STOP_HTTP = frozenset({401, 403, 429, 451})


@contextmanager
def cloud_access():
    access = CloudAccess()
    token = _ACCESS.set(access)
    try:
        yield access
    finally:
        _ACCESS.reset(token)


def cloud_access_for(url: str) -> CloudAccess | None:
    access = _ACCESS.get()
    return access if access is not None and urlsplit(url).hostname in CHINGWIN_HOSTS else None


def paused_reason(code: str) -> str | None:
    access = _ACCESS.get()
    return access.reason if code == "chingwin" and access is not None else None


def verify_response(access: CloudAccess, headers, payload: bytes) -> None:
    if headers.get("cf-mitigated", "").strip().lower() == "challenge":
        access.pause("青文回應網站驗證，停止本輪青文雲端請求")
    # A successful HTTP status can still contain the verification page.
    prefix = payload[:192 * 1024].lower()
    if (b"/cdn-cgi/challenge-platform/" in prefix or b"cf-chl-" in prefix or
            re.search(rb"<title[^>]*>\s*(just a moment|attention required)\b", prefix)):
        access.pause("青文回應網站驗證頁，停止本輪青文雲端請求")
