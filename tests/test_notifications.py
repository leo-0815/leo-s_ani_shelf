from __future__ import annotations

import unittest
import json
from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from app.notifications import (
    MAX_DISCORD_CONTENT,
    EMAIL_CHANNEL,
    NotificationEvent,
    crawl_status_event,
    date_change_event,
    event_batches,
    format_email,
    format_batch,
    followed_series_event,
    milestone_event,
    deliver_notifications,
    deliver_email_notifications,
    send_test_email,
    send_test_discord,
    dispatch_test_email_workflow,
)


class NotificationTests(unittest.TestCase):
    def test_release_milestones_only_use_configured_days(self) -> None:
        row = {
            "user_id": 4,
            "book_id": 12,
            "title": "測試新刊",
            "publisher_name": "測試出版社",
            "release_date": date(2026, 7, 29),
        }
        event = milestone_event(row, date(2026, 7, 22), (7, 3, 1, 0))
        self.assertIsNotNone(event)
        self.assertEqual(event.event_key, "release:4:12:2026-07-29:7")
        self.assertIn("7 天後上市", event.line)
        self.assertIsNone(milestone_event(row, date(2026, 7, 23), (7, 3, 1, 0)))
        self.assertIsNone(
            milestone_event({**row, "release_precision": "month"}, date(2026, 7, 22), (7,))
        )

    def test_today_milestone_accepts_available_book(self) -> None:
        row = {
            "user_id": 1,
            "book_id": 2,
            "title": "今天的新書",
            "publisher_name": "出版社",
            "release_date": "2026-07-22",
            "release_status": "available",
        }
        event = milestone_event(row, date(2026, 7, 22), (0,))
        self.assertIn("今天上市", event.line)

    def test_date_change_and_followed_series_keys_are_stable(self) -> None:
        changed = date_change_event(
            {
                "user_id": 1,
                "book_id": 9,
                "history_id": 33,
                "title": "延期作品",
                "old_value": "2026-08-01",
                "new_value": "2026-08-15",
            }
        )
        followed = followed_series_event(
            {
                "user_id": 1,
                "book_id": 10,
                "title": "系列新刊",
                "publisher_name": "出版社",
                "release_date": None,
            }
        )
        self.assertEqual(changed.event_key, "date-change:1:33")
        self.assertIn("2026/08/01 → 2026/08/15", changed.line)
        self.assertEqual(followed.event_key, "followed-series:1:10")
        self.assertIn("日期未定", followed.line)

    def test_crawl_alert_only_reports_partial_or_failed_jobs(self) -> None:
        self.assertIsNone(crawl_status_event({"id": 1, "status": "completed"}))
        event = crawl_status_event({"id": 2, "status": "partial", "message": "one source failed"})
        self.assertIsNotNone(event)
        self.assertEqual(event.event_key, "crawl:2:partial")

    def test_discord_batches_stay_under_limit(self) -> None:
        events = [
            NotificationEvent(f"event:{index}", "test", "測試內容" * 50)
            for index in range(30)
        ]
        batches = event_batches(events, "https://anishelf.example.com")
        self.assertGreater(len(batches), 1)
        self.assertEqual(sum(len(batch) for batch in batches), len(events))
        for batch in batches:
            self.assertLessEqual(len(format_batch(batch, "https://anishelf.example.com")), MAX_DISCORD_CONTENT)

    def test_successful_delivery_is_recorded_after_sending(self) -> None:
        event = NotificationEvent("release:1:2:2026-07-29:7", "release_milestone", "測試通知", 1, 2)
        sent: list[tuple[str, str]] = []
        with patch("app.notifications.collect_events", return_value=[event]), patch(
            "app.notifications.undelivered_events", return_value=[event]
        ), patch("app.notifications.mark_delivered") as mark_delivered:
            result = deliver_notifications(
                webhook_url="https://discord.example/webhook",
                since=datetime(2026, 7, 22),
                lead_days=(7, 3, 1, 0),
                sender=lambda url, message: sent.append((url, message)),
            )
        self.assertEqual(result["delivered_count"], 1)
        self.assertEqual(len(sent), 1)
        mark_delivered.assert_called_once_with([event])

    def test_email_digest_is_grouped_per_user_and_recorded_separately(self) -> None:
        event = NotificationEvent(
            "release:7:12:2026-07-29:7",
            "release_milestone",
            "⏰ **7 天後上市**｜測試新刊",
            7,
            12,
            "reader@example.com",
            "讀者",
        )
        sent = []
        settings = SimpleNamespace(email_configured=True)
        with patch("app.notifications.collect_email_events", return_value=[event]), patch(
            "app.notifications.undelivered_events", return_value=[event]
        ), patch("app.notifications.mark_delivered") as mark_delivered:
            result = deliver_email_notifications(
                since=datetime(2026, 7, 22),
                public_url="https://anishelf.example.com",
                settings=settings,
                sender=lambda *args: sent.append(args),
            )
        self.assertEqual(result["recipient_count"], 1)
        self.assertEqual(result["delivered_count"], 1)
        self.assertEqual(sent[0][1], "reader@example.com")
        mark_delivered.assert_called_once_with([event], EMAIL_CHANNEL)

    def test_email_body_contains_settings_link_without_discord_markdown(self) -> None:
        event = NotificationEvent("event:1", "test", "🔄 **上市日異動**｜<測試>")
        subject, plain, html = format_email(
            [event],
            "讀者",
            "https://anishelf.example.com",
        )
        self.assertIn("1 則更新", subject)
        self.assertNotIn("**", plain)
        self.assertIn("/#notifications", plain)
        self.assertIn("&lt;測試&gt;", html)

    def test_explicit_email_smoke_test_uses_smtp_username_without_delivery_record(self) -> None:
        sent = []
        settings = SimpleNamespace(
            email_configured=True,
            smtp_username="mailer@example.com",
        )
        result = send_test_email(
            settings=settings,
            sender=lambda *args: sent.append(args),
        )
        self.assertEqual(result["delivered_count"], 1)
        self.assertEqual(result["recipient_count"], 1)
        self.assertEqual(sent[0][1], "mailer@example.com")
        self.assertIn("AniShelf", sent[0][2])

    def test_discord_smoke_test_does_not_create_delivery_records(self) -> None:
        sent = []
        result = send_test_discord(
            webhook_url="https://discord.example/webhook",
            public_url="https://anishelf.example.com",
            sender=lambda *args: sent.append(args),
        )
        self.assertEqual(result["delivered_count"], 1)
        self.assertEqual(sent[0][0], "https://discord.example/webhook")
        self.assertIn("Discord 通知測試成功", sent[0][1])
        self.assertIn("/#notifications", sent[0][1])

    def test_github_actions_relay_dispatches_only_the_current_user_id(self) -> None:
        settings = SimpleNamespace(
            github_email_test_configured=True,
            github_repository="leo-0815/leo-s_ani_shelf",
            github_workflow="scheduled-update.yml",
            github_ref="cloud/deployment",
            github_actions_token="secret-token",
        )
        response = MagicMock(status=204)
        opener = MagicMock()
        opener.return_value.__enter__.return_value = response

        result = dispatch_test_email_workflow(
            settings=settings,
            user_id=7,
            opener=opener,
        )

        request = opener.call_args.args[0]
        payload = json.loads(request.data)
        self.assertTrue(result["queued"])
        self.assertEqual(payload["inputs"]["test_email_user_id"], "7")
        self.assertEqual(payload["ref"], "cloud/deployment")
        self.assertEqual(request.get_method(), "POST")
        self.assertNotIn("secret-token", request.full_url)

    def test_test_email_endpoint_enforces_user_daily_and_sitewide_quotas(self) -> None:
        from app.abuse import SlidingWindow, TestEmailQuota
        from app.server import Handler

        now = [0.0]
        quota = TestEmailQuota(
            clock=lambda: now[0],
            cooldown_seconds=60,
            user_daily_limit=3,
            global_hourly_limit=4,
            global_daily_limit=5,
        )

        def post_test_email(user_id: int) -> tuple[dict, int]:
            handler = object.__new__(Handler)
            handler.path = "/api/notifications/test-email"
            handler.headers = {}
            handler.client_address = ("127.0.0.1", 12345)
            handler.responses = []
            handler._json = lambda payload, status=200, cookies=None: handler.responses.append(
                (payload, int(status))
            )
            handler._require_user = lambda *_: {
                "id": user_id,
                "email": f"user{user_id}@example.com",
                "role": "user",
            }
            handler._require_csrf = lambda user: True
            handler._body = lambda: {}
            handler.do_POST()
            return handler.responses[-1]

        settings = SimpleNamespace(email_test_mode="github_actions")
        with patch("app.server.EMAIL_TEST_QUOTA", quota), patch(
            "app.server.LIMITER", SlidingWindow(clock=lambda: now[0])
        ), patch("app.server.PRE_AUTH_LIMITER", SlidingWindow(clock=lambda: now[0])), patch(
            "app.server.get_settings", return_value=settings
        ), patch("app.server.dispatch_test_email_workflow", return_value={"queued": True}) as dispatch:
            # User 1 hits per-account 60s cooldown, then daily limit (3/day).
            payload, status = post_test_email(1)
            self.assertEqual(status, 200)
            payload, status = post_test_email(1)
            self.assertEqual(status, 429)
            self.assertEqual(payload["quota_scope"], "user_cooldown")

            now[0] = 60.0
            self.assertEqual(post_test_email(1)[1], 200)
            now[0] = 120.0
            self.assertEqual(post_test_email(1)[1], 200)
            now[0] = 180.0
            payload, status = post_test_email(1)
            self.assertEqual(status, 429)
            self.assertEqual(payload["quota_scope"], "user_daily")
            self.assertEqual(payload["retry_after"], 86400 - 180)
            self.assertEqual(dispatch.call_count, 3)

            # Denied requests from user 1 must not consume global quota.
            self.assertEqual(post_test_email(2)[1], 200)
            self.assertEqual(dispatch.call_count, 4)

            # Site-wide hourly limit (4/hour) now blocks user 3 without consuming user 3's quota.
            payload, status = post_test_email(3)
            self.assertEqual(status, 429)
            self.assertEqual(payload["quota_scope"], "global_hourly")
            self.assertEqual(dispatch.call_count, 4)

            # After 1 hour, hourly window reopens and user 3 succeeds (5th global send today).
            now[0] = 3600.0
            self.assertEqual(post_test_email(3)[1], 200)
            self.assertEqual(dispatch.call_count, 5)

            # Site-wide daily limit (5/day) blocks user 4 even though hourly window has room.
            payload, status = post_test_email(4)
            self.assertEqual(status, 429)
            self.assertEqual(payload["quota_scope"], "global_daily")
            self.assertEqual(dispatch.call_count, 5)

            # After 24 hours from the first send, both user 1 and site-wide daily quotas reopen.
            now[0] = 86400.0
            self.assertEqual(post_test_email(1)[1], 200)
            self.assertEqual(dispatch.call_count, 6)


if __name__ == "__main__":
    unittest.main()
