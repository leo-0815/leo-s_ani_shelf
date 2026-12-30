from __future__ import annotations

import smtplib
import traceback
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch

from app import crawler
from app.notifications import NotificationError, post_email
from tests.test_auth import settings


class DiagnosticPrivacyTests(unittest.TestCase):
    def test_smtp_recipient_rejection_does_not_leak_address_or_reply(self):
        recipient = "private-recipient@example.invalid"
        config = replace(settings(), smtp_host="smtp.example.invalid",
                         smtp_port=587, smtp_starttls=True, email_from="sender@example.invalid")
        with patch("app.notifications.smtplib.SMTP") as smtp:
            smtp.return_value.send_message.side_effect = smtplib.SMTPRecipientsRefused(
                {recipient: (550, b"private-upstream-reply")},
            )
            with self.assertRaises(NotificationError) as failure:
                post_email(config, recipient, "subject", "text", "<p>text</p>")
        error = failure.exception
        rendered = "".join(traceback.format_exception(error))
        self.assertTrue(error.__suppress_context__)
        self.assertIn("SMTPRecipientsRefused; status 550", rendered)
        self.assertNotIn(recipient, rendered)
        self.assertNotIn("private-upstream-reply", rendered)

    def test_failed_crawl_writes_only_exception_type(self):
        with patch.object(crawler, "_start_job", side_effect=RuntimeError("private-db-dsn")), patch(
            "app.crawler.transaction",
        ) as transaction:
            stdout = StringIO()
            with redirect_stdout(stdout):
                crawler._run_job(8, "spp")
        cursor = transaction.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
        query, params = cursor.execute.call_args.args
        self.assertIn("UPDATE crawl_jobs", query)
        self.assertEqual(params[0], "failed")
        self.assertEqual(params[-2], "更新工作失敗（RuntimeError）")
        self.assertNotIn("private-db-dsn", stdout.getvalue())

    def test_crawl_diagnostics_keep_counts_and_http_codes_not_upstream_text(self):
        sensitive = "private-recipient@example.invalid?token=private-upstream-value"
        source = SimpleNamespace(
            code="spp", name="尖端", collect=lambda **_: [],
            errors=[f"HTTP Error 502: {sensitive}"], advisories=[sensitive],
            schedule_error=sensitive,
        )
        with patch.dict(crawler.SOURCES, {"spp": lambda: source}), patch.object(
            crawler, "_start_job",
        ), patch.object(crawler, "get_sync_state", return_value={}), patch.object(
            crawler, "known_source_keys", return_value=set(),
        ), patch.object(crawler, "_refresh_known_releases"), patch.object(
            crawler, "_finish_job",
        ) as finish, patch.object(crawler, "_mark_source") as mark, redirect_stdout(StringIO()) as stdout:
            crawler._run_job(9, "spp")
        _, status, totals, message = finish.call_args.args
        self.assertEqual(status, "partial")
        self.assertEqual(totals["errors"], 1)
        self.assertIn("HTTP 502", message)
        self.assertNotIn(sensitive, message + str(mark.call_args) + stdout.getvalue())

    def test_historical_traceback_is_not_replayed(self):
        with patch("app.crawler.transaction") as transaction:
            cursor = transaction.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
            cursor.fetchone.return_value = {
                "status": "failed",
                "message": "private-error\nTraceback (most recent call last):\nprivate-stack",
            }
            job = crawler.get_job(8)
        self.assertEqual(job["message"], "歷史更新失敗（已隱藏詳細錯誤）")
