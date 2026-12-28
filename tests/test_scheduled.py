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


if __name__ == "__main__":
    unittest.main()
