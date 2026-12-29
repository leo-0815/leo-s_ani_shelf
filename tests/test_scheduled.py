from __future__ import annotations

import unittest

from app.scheduled import SCHEDULED_SOURCES


class ScheduledSourceTests(unittest.TestCase):
    def test_only_current_errors_fail_daily_update_and_send_failure_notice(self):
        from contextlib import ExitStack, redirect_stdout
        from io import StringIO
        import json
        from types import SimpleNamespace
        from unittest.mock import patch
        from app import scheduled
        settings = SimpleNamespace(public_url="https://example.test", discord_webhook_url="", notification_lead_days=(7,3,1,0))
        backlog_only = {"spp": {"warning": True, "oldest_days": 27, "failed": 1, "errors": [], "scan": "completed"},
                        "tongli": {"warning": True, "oldest_days": 27, "failed": 3, "errors": [], "scan": "not_due"}}
        cases = (
            ("completed", backlog_only, False),
            ("partial", backlog_only, True),
            ("failed", {}, True),
            ("completed", {"spp": {"errors": ["HTTP 503"], "warning": True}}, True),
            ("completed", {"tongli": {"scan": "partial", "errors": []}}, True),
            ("completed", {"error": "database unavailable"}, True),
        )
        for job_status, recent_result, failure in cases:
            with self.subTest(status=job_status, recent_result=recent_result), ExitStack() as stack:
                for name, value in (("get_settings", settings), ("ensure_schema", None),
                    ("run_incremental_sources", 1), ("get_job", {"id": 1, "status": job_status}),
                    ("refresh_recent_ratings", {}), ("run_recent_rechecks", recent_result)):
                    stack.enter_context(patch.object(scheduled, name, return_value=value))
                email = stack.enter_context(patch.object(scheduled, "deliver_email_notifications", return_value={}))
                discord = stack.enter_context(patch.object(scheduled, "deliver_notifications", return_value={}))
                stdout = stack.enter_context(redirect_stdout(StringIO()))
                if failure:
                    with self.assertRaises(SystemExit) as exc:
                        scheduled.main()
                    self.assertEqual(exc.exception.code, 1)
                else:
                    scheduled.main()
                email.assert_called_once(); discord.assert_called_once()
                self.assertEqual(len(discord.call_args.kwargs["extra_events"]), int(failure))
                self.assertEqual(json.loads(stdout.getvalue())["recent_recheck"], recent_result)

    def test_daily_entry_refreshes_grades_before_notifications(self):
        from contextlib import ExitStack
        from types import SimpleNamespace
        from unittest.mock import patch
        from app import scheduled
        order = []
        settings = SimpleNamespace(public_url="https://example.test", discord_webhook_url="",
                                   notification_lead_days=(7,3,1,0))
        with ExitStack() as stack:
            stack.enter_context(patch.object(scheduled,"get_settings",return_value=settings))
            stack.enter_context(patch.object(scheduled,"ensure_schema"))
            stack.enter_context(patch.object(scheduled,"run_incremental_sources",return_value=1))
            stack.enter_context(patch.object(scheduled,"get_job",return_value={"id":1,"status":"completed"}))
            stack.enter_context(patch.object(scheduled,"crawl_status_event",return_value=None))
            stack.enter_context(patch.object(scheduled,"refresh_recent_ratings",side_effect=lambda **kw: order.append("rating") or {}))
            stack.enter_context(patch.object(scheduled,"run_recent_rechecks",side_effect=lambda **kw: order.append("recent") or {}))
            stack.enter_context(patch.object(scheduled,"deliver_email_notifications",side_effect=lambda **kw: order.append("email") or {}))
            stack.enter_context(patch.object(scheduled,"deliver_notifications",side_effect=lambda **kw: order.append("discord") or {}))
            scheduled.main()
        self.assertEqual(order, ["rating","recent","email","discord"])

    def test_cloud_schedule_excludes_deferred_egmanga_and_manual_chingwin(self) -> None:
        from app import rating_refresh, recent_recheck

        self.assertEqual(
            SCHEDULED_SOURCES,
            ("tohan", "kadokawa", "tongli", "spp"),
        )
        self.assertNotIn("egmanga", SCHEDULED_SOURCES)
        self.assertNotIn("chingwin", SCHEDULED_SOURCES)
        self.assertCountEqual(recent_recheck.SOURCES, SCHEDULED_SOURCES)
        self.assertCountEqual(rating_refresh.SCHEDULED_RATING_SOURCES, SCHEDULED_SOURCES)

    def test_chingwin_cloud_flag_and_source_pause(self):
        from contextlib import ExitStack, redirect_stdout
        from io import StringIO
        import json
        import os
        from types import SimpleNamespace
        from unittest.mock import patch
        from app import scheduled
        from app.sources.chingwin_cloud_access import cloud_access_for, ChingwinCloudPaused

        for flag, blocked in (("false", False), ("true", False), ("true", True)):
            with self.subTest(flag=flag, blocked=blocked), ExitStack() as stack:
                def update(sources):
                    if blocked:
                        access = cloud_access_for("https://www.ching-win.com.tw")
                        with self.assertRaises(ChingwinCloudPaused):
                            access.pause("403")
                    return 1

                stack.enter_context(patch.dict(os.environ, {scheduled.CHINGWIN_AUTO_UPDATE: flag}))
                ensure = stack.enter_context(patch.object(scheduled, "ensure_schema"))
                results = {
                    "get_settings": SimpleNamespace(public_url="", discord_webhook_url="", notification_lead_days=[]),
                    "get_job": {"id": 1, "status": "completed"},
                    "deliver_email_notifications": {}, "deliver_notifications": {},
                    "refresh_recent_ratings": {}, "run_recent_rechecks": {},
                }
                mocks = {name: stack.enter_context(patch.object(scheduled, name, return_value=result))
                         for name, result in results.items()}
                update_mock = stack.enter_context(patch.object(scheduled, "run_incremental_sources", side_effect=update))
                stdout = stack.enter_context(redirect_stdout(StringIO()))

                scheduled.main()

                expected = ("tohan", "chingwin", "kadokawa", "tongli", "spp") if flag == "true" else SCHEDULED_SOURCES
                update_mock.assert_called_once_with(expected)
                for name in ("refresh_recent_ratings", "run_recent_rechecks"):
                    mocks[name].assert_called_once_with(sources=SCHEDULED_SOURCES if blocked else expected)
                ensure.assert_called_once()
                status = "paused" if blocked else "enabled" if flag == "true" else "off"
                self.assertEqual(json.loads(stdout.getvalue())["chingwin_cloud"]["status"], status)
                self.assertEqual(mocks["deliver_notifications"].call_args.kwargs["extra_events"], [])

    def test_rating_refresh_exception_and_item_errors_alert_and_exit_nonzero(self):
        from contextlib import ExitStack, redirect_stdout
        from io import StringIO
        import json
        from types import SimpleNamespace
        from unittest.mock import patch
        from app import scheduled

        settings = SimpleNamespace(
            public_url="https://example.test",
            discord_webhook_url="",
            notification_lead_days=(7, 3, 1, 0),
        )
        cases = (
            ("exception_message", RuntimeError("rating pass crashed"), None, True, "rating pass crashed"),
            ("exception_empty", RuntimeError(), None, True, "RuntimeError"),
            (
                "item_errors",
                None,
                {"checked": 3, "errors": [{"publisher": "spp", "source_key": "1", "error": "HTTP 503"}]},
                True,
                "spp（共 1 筆錯誤）",
            ),
            ("paused_only", None, {"checked": 0, "errors": [], "access_paused": "403"}, False, ""),
            ("budget_only", None, {"checked": 20, "errors": [], "budget_exhausted": True}, False, ""),
        )
        for label, exc_to_raise, return_val, should_fail, expected_detail in cases:
            with self.subTest(case=label), ExitStack() as stack:
                for name, value in (
                    ("get_settings", settings),
                    ("ensure_schema", None),
                    ("run_incremental_sources", 1),
                    ("get_job", {"id": 1, "status": "completed"}),
                    ("run_recent_rechecks", {}),
                    ("deliver_email_notifications", {}),
                ):
                    stack.enter_context(patch.object(scheduled, name, return_value=value))
                if exc_to_raise is not None:
                    stack.enter_context(patch.object(scheduled, "refresh_recent_ratings", side_effect=exc_to_raise))
                else:
                    stack.enter_context(patch.object(scheduled, "refresh_recent_ratings", return_value=return_val))
                discord = stack.enter_context(patch.object(scheduled, "deliver_notifications", return_value={}))
                stdout = stack.enter_context(redirect_stdout(StringIO()))

                if should_fail:
                    with self.assertRaises(SystemExit) as exit_exc:
                        scheduled.main()
                    self.assertEqual(exit_exc.exception.code, 1)
                    extra_events = discord.call_args.kwargs["extra_events"]
                    self.assertEqual(len(extra_events), 1)
                    self.assertIn("分級補查失敗", extra_events[0].line)
                    self.assertIn(expected_detail, extra_events[0].line)
                else:
                    scheduled.main()
                    self.assertEqual(discord.call_args.kwargs["extra_events"], [])

                payload = json.loads(stdout.getvalue())
                if exc_to_raise is not None:
                    self.assertEqual(payload["rating_refresh"]["error"], expected_detail)

    def test_discord_failure_still_prints_json_summary_and_exits_nonzero(self):
        from contextlib import ExitStack, redirect_stdout
        from io import StringIO
        import json
        from types import SimpleNamespace
        from unittest.mock import patch
        from app import scheduled
        from app.notifications import NotificationError

        webhook = "https://discord.example/api/webhooks/123/secret-token"
        settings = SimpleNamespace(
            public_url="https://example.test",
            discord_webhook_url=webhook,
            notification_lead_days=(7, 3, 1, 0),
        )
        for exc in (
            NotificationError("Discord webhook returned HTTP 500"),
            RuntimeError(f"failed posting to {webhook}"),
        ):
            with self.subTest(exc=type(exc).__name__), ExitStack() as stack:
                for name, value in (
                    ("get_settings", settings),
                    ("ensure_schema", None),
                    ("run_incremental_sources", 1),
                    ("get_job", {"id": 1, "status": "completed"}),
                    ("refresh_recent_ratings", {"checked": 2, "errors": []}),
                    ("run_recent_rechecks", {"spp": {"errors": [], "scan": "not_due"}}),
                    ("deliver_email_notifications", {"enabled": True, "delivered_count": 0}),
                ):
                    stack.enter_context(patch.object(scheduled, name, return_value=value))
                stack.enter_context(patch.object(scheduled, "deliver_notifications", side_effect=exc))
                stdout = stack.enter_context(redirect_stdout(StringIO()))

                with self.assertRaises(SystemExit) as exit_exc:
                    scheduled.main()
                self.assertEqual(exit_exc.exception.code, 1)

                summary = json.loads(stdout.getvalue())
                self.assertEqual(summary["job"]["status"], "completed")
                self.assertEqual(summary["rating_refresh"]["checked"], 2)
                self.assertTrue(summary["discord"]["enabled"])
                self.assertIn("error", summary["discord"])
                self.assertNotIn("secret-token", summary["discord"]["error"])

    def test_chingwin_paused_writes_step_summary_without_alert_or_failure(self):
        from contextlib import ExitStack, redirect_stderr, redirect_stdout
        from io import StringIO
        import json
        import os
        from pathlib import Path
        import tempfile
        from types import SimpleNamespace
        from unittest.mock import patch
        from app import scheduled
        from app.sources.chingwin_cloud_access import ChingwinCloudPaused, cloud_access_for

        with tempfile.TemporaryDirectory() as tmpdir:
            summary_file = Path(tmpdir) / "step_summary.md"
            for flag, blocked, expect_summary in (
                ("true", True, True),
                ("true", False, False),
                ("false", False, False),
            ):
                if summary_file.exists():
                    summary_file.unlink()
                with self.subTest(flag=flag, blocked=blocked), ExitStack() as stack:
                    def update(sources):
                        if blocked:
                            access = cloud_access_for("https://www.ching-win.com.tw")
                            with self.assertRaises(ChingwinCloudPaused):
                                access.pause("HTTP 403 challenge")
                        return 1

                    stack.enter_context(
                        patch.dict(
                            os.environ,
                            {
                                scheduled.CHINGWIN_AUTO_UPDATE: flag,
                                "GITHUB_STEP_SUMMARY": str(summary_file),
                            },
                        )
                    )
                    for name, value in (
                        ("ensure_schema", None),
                        ("get_settings", SimpleNamespace(public_url="", discord_webhook_url="", notification_lead_days=[])),
                        ("get_job", {"id": 1, "status": "completed"}),
                        ("deliver_email_notifications", {}),
                        ("refresh_recent_ratings", {}),
                        ("run_recent_rechecks", {}),
                    ):
                        stack.enter_context(patch.object(scheduled, name, return_value=value))
                    discord = stack.enter_context(patch.object(scheduled, "deliver_notifications", return_value={}))
                    stack.enter_context(patch.object(scheduled, "run_incremental_sources", side_effect=update))
                    stdout = stack.enter_context(redirect_stdout(StringIO()))

                    scheduled.main()

                    payload = json.loads(stdout.getvalue())
                    self.assertEqual(discord.call_args.kwargs["extra_events"], [])
                    if expect_summary:
                        self.assertEqual(payload["chingwin_cloud"]["status"], "paused")
                        text = summary_file.read_text(encoding="utf-8")
                        self.assertIn("paused", text)
                        self.assertIn("HTTP 403 challenge", text)
                    else:
                        self.assertFalse(summary_file.exists())

            # Unwritable GITHUB_STEP_SUMMARY path must not fail or corrupt stdout JSON.
            with ExitStack() as stack:
                def pause_chingwin(sources):
                    access = cloud_access_for("https://www.ching-win.com.tw")
                    with self.assertRaises(ChingwinCloudPaused):
                        access.pause("403")
                    return 1

                stack.enter_context(
                    patch.dict(
                        os.environ,
                        {
                            scheduled.CHINGWIN_AUTO_UPDATE: "true",
                            "GITHUB_STEP_SUMMARY": tmpdir,
                        },
                    )
                )
                for name, value in (
                    ("ensure_schema", None),
                    ("get_settings", SimpleNamespace(public_url="", discord_webhook_url="", notification_lead_days=[])),
                    ("get_job", {"id": 1, "status": "completed"}),
                    ("deliver_email_notifications", {}),
                    ("deliver_notifications", {}),
                    ("refresh_recent_ratings", {}),
                    ("run_recent_rechecks", {}),
                ):
                    stack.enter_context(patch.object(scheduled, name, return_value=value))
                stack.enter_context(patch.object(scheduled, "run_incremental_sources", side_effect=pause_chingwin))
                stdout = stack.enter_context(redirect_stdout(StringIO()))
                stderr = stack.enter_context(redirect_stderr(StringIO()))

                scheduled.main()

                self.assertEqual(json.loads(stdout.getvalue())["chingwin_cloud"]["status"], "paused")
                self.assertIn("GITHUB_STEP_SUMMARY", stderr.getvalue())

    def test_email_unexpected_exception_preserves_rating_alert_json_and_step_summary(self):
        from contextlib import ExitStack, redirect_stdout
        from io import StringIO
        import json
        import os
        from pathlib import Path
        import tempfile
        from types import SimpleNamespace
        from unittest.mock import patch
        from app import scheduled
        from app.notifications import NotificationError
        from app.sources.chingwin_cloud_access import ChingwinCloudPaused, cloud_access_for

        settings = SimpleNamespace(
            public_url="https://example.test",
            discord_webhook_url="https://discord.example/api/webhooks/1/secret",
            notification_lead_days=(7, 3, 1, 0),
            email_configured=True,
        )

        # Case 1: rating item error + unexpected Email RuntimeError + Chingwin paused.
        with tempfile.TemporaryDirectory() as tmpdir, ExitStack() as stack:
            summary_file = Path(tmpdir) / "step_summary.md"

            def pause_chingwin(sources):
                access = cloud_access_for("https://www.ching-win.com.tw")
                with self.assertRaises(ChingwinCloudPaused):
                    access.pause("HTTP 403 challenge")
                return 1

            stack.enter_context(
                patch.dict(
                    os.environ,
                    {
                        scheduled.CHINGWIN_AUTO_UPDATE: "true",
                        "GITHUB_STEP_SUMMARY": str(summary_file),
                    },
                )
            )
            for name, value in (
                ("ensure_schema", None),
                ("get_settings", settings),
                ("get_job", {"id": 1, "status": "completed"}),
                (
                    "refresh_recent_ratings",
                    {"checked": 2, "errors": [{"publisher": "spp", "source_key": "1", "error": "HTTP 503"}]},
                ),
                ("run_recent_rechecks", {}),
            ):
                stack.enter_context(patch.object(scheduled, name, return_value=value))
            stack.enter_context(patch.object(scheduled, "run_incremental_sources", side_effect=pause_chingwin))
            stack.enter_context(
                patch.object(
                    scheduled,
                    "deliver_email_notifications",
                    side_effect=RuntimeError("db failed for secret-user@example.com password=topsecret"),
                )
            )
            discord = stack.enter_context(
                patch.object(scheduled, "deliver_notifications", return_value={"enabled": True, "delivered_count": 2})
            )
            stdout = stack.enter_context(redirect_stdout(StringIO()))

            with self.assertRaises(SystemExit) as exit_exc:
                scheduled.main()
            self.assertEqual(exit_exc.exception.code, 1)

            discord.assert_called_once()
            extra_events = discord.call_args.kwargs["extra_events"]
            self.assertEqual(len(extra_events), 2)
            lines = "\n".join(event.line for event in extra_events)
            self.assertIn("分級補查失敗", lines)
            self.assertIn("spp（共 1 筆錯誤）", lines)
            self.assertIn("RuntimeError", lines)
            self.assertNotIn("secret-user@example.com", lines)
            self.assertNotIn("topsecret", lines)

            summary = json.loads(stdout.getvalue())
            self.assertEqual(summary["job"]["status"], "completed")
            self.assertEqual(len(summary["rating_refresh"]["errors"]), 1)
            self.assertTrue(summary["email"]["enabled"])
            self.assertIn("RuntimeError", summary["email"]["error"])
            self.assertNotIn("secret-user@example.com", summary["email"]["error"])
            self.assertNotIn("topsecret", summary["email"]["error"])
            self.assertEqual(summary["chingwin_cloud"]["status"], "paused")

            step_summary = summary_file.read_text(encoding="utf-8")
            self.assertIn("paused", step_summary)
            self.assertIn("HTTP 403 challenge", step_summary)

        # Case 2: rating crash + unexpected Email error + Discord failure still emit sanitized JSON and exit 1.
        with ExitStack() as stack:
            for name, value in (
                ("ensure_schema", None),
                ("get_settings", settings),
                ("run_incremental_sources", 1),
                ("get_job", {"id": 1, "status": "completed"}),
                ("run_recent_rechecks", {}),
            ):
                stack.enter_context(patch.object(scheduled, name, return_value=value))
            stack.enter_context(
                patch.object(scheduled, "refresh_recent_ratings", side_effect=RuntimeError("rating pass crashed"))
            )
            stack.enter_context(
                patch.object(
                    scheduled,
                    "deliver_email_notifications",
                    side_effect=RuntimeError("smtp_user=leak@example.com"),
                )
            )
            discord = stack.enter_context(
                patch.object(
                    scheduled,
                    "deliver_notifications",
                    side_effect=NotificationError("Discord webhook returned HTTP 502"),
                )
            )
            stdout = stack.enter_context(redirect_stdout(StringIO()))

            with self.assertRaises(SystemExit) as exit_exc:
                scheduled.main()
            self.assertEqual(exit_exc.exception.code, 1)

            discord.assert_called_once()
            self.assertEqual(len(discord.call_args.kwargs["extra_events"]), 2)
            summary = json.loads(stdout.getvalue())
            self.assertEqual(summary["rating_refresh"]["error"], "rating pass crashed")
            self.assertIn("RuntimeError", summary["email"]["error"])
            self.assertNotIn("leak@example.com", summary["email"]["error"])
            self.assertEqual(summary["discord"]["error"], "Discord webhook returned HTTP 502")


if __name__ == "__main__":
    unittest.main()
