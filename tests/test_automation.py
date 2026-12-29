from __future__ import annotations

import re
import unittest

from app.config import ROOT


def _eval_actions_expr(expr: str, event_name: str, inputs: dict[str, object]) -> object:
    """Evaluate the restricted boolean/string expression used in concurrency.group."""
    tokens = re.findall(r"\(|\)|&&|\|\||==|!=|'[^']*'|true|false|[A-Za-z_][A-Za-z0-9_.]*", expr)
    pos = 0

    def parse_or() -> object:
        nonlocal pos
        left = parse_and()
        while pos < len(tokens) and tokens[pos] == "||":
            pos += 1
            right = parse_and()
            left = left if left else right
        return left

    def parse_and() -> object:
        nonlocal pos
        left = parse_cmp()
        while pos < len(tokens) and tokens[pos] == "&&":
            pos += 1
            right = parse_cmp()
            left = right if left else left
        return left

    def parse_cmp() -> object:
        nonlocal pos
        left = parse_atom()
        if pos < len(tokens) and tokens[pos] in {"==", "!="}:
            op = tokens[pos]
            pos += 1
            right = parse_atom()
            return (left == right) if op == "==" else (left != right)
        return left

    def parse_atom() -> object:
        nonlocal pos
        token = tokens[pos]
        pos += 1
        if token == "(":
            value = parse_or()
            assert tokens[pos] == ")"
            pos += 1
            return value
        if token.startswith("'") and token.endswith("'"):
            return token[1:-1]
        if token == "true":
            return True
        if token == "false":
            return False
        if token == "github.event_name":
            return event_name
        if token.startswith("inputs."):
            return inputs.get(token.split(".", 1)[1], "")
        raise AssertionError(f"Unsupported token: {token}")

    result = parse_or()
    assert pos == len(tokens)
    return result


class ScheduledWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.workflow = (ROOT / ".github" / "workflows" / "scheduled-update.yml").read_text(
            encoding="utf-8"
        )

    def test_daily_schedule_and_manual_dispatch_are_available(self) -> None:
        self.assertIn('cron: "15 0 * * *"', self.workflow)
        self.assertIn("workflow_dispatch:", self.workflow)
        self.assertIn("test_email_only:", self.workflow)
        self.assertIn("test_database_only:", self.workflow)
        self.assertIn("migrate_database_only:", self.workflow)
        self.assertIn("test_email_user_id:", self.workflow)
        self.assertIn("test_publisher_only:", self.workflow)
        self.assertIn('python -m app.publisher_check "$ANISHELF_PUBLISHER"', self.workflow)

    def test_workflow_runs_the_combined_update_and_notification_command(self) -> None:
        self.assertIn("python -m app.scheduled", self.workflow)
        self.assertIn("secrets.ANISHELF_DB_PASSWORD", self.workflow)
        self.assertIn("secrets.ANISHELF_DISCORD_WEBHOOK_URL", self.workflow)
        self.assertIn("secrets.ANISHELF_SMTP_PASSWORD", self.workflow)
        self.assertIn("secrets.ANISHELF_EMAIL_FROM", self.workflow)
        self.assertIn("python -m app.notifications --test-email", self.workflow)
        self.assertIn("python -m app.database_check", self.workflow)
        self.assertIn("python anishelf.py migrate", self.workflow)
        self.assertIn('python -m app.notifications --test-user-id "$ANISHELF_TEST_USER_ID"', self.workflow)

    def test_test_email_uses_independent_concurrency_group(self) -> None:
        match = re.search(
            r"^concurrency:\s*\n\s+group:\s*\$\{\{\s*(.+?)\s*\}\}\s*\n\s+cancel-in-progress:\s*(\w+)",
            self.workflow,
            re.MULTILINE,
        )
        self.assertIsNotNone(match)
        expr, cancel_in_progress = match.group(1), match.group(2)
        self.assertEqual(cancel_in_progress, "false")

        defaults: dict[str, object] = {
            "test_publisher_only": "none",
            "test_recent_recheck_only": False,
            "test_ratings_only": False,
            "test_email_only": False,
            "test_database_only": False,
            "migrate_database_only": False,
            "test_email_user_id": "",
        }
        cases = (
            ("schedule", {}, "anishelf-scheduled-update"),
            ("workflow_dispatch", defaults, "anishelf-scheduled-update"),
            ("workflow_dispatch", {**defaults, "test_publisher_only": "chingwin_probe"}, "anishelf-chingwin-probe"),
            ("workflow_dispatch", {**defaults, "test_email_only": True}, "anishelf-test-email"),
            ("workflow_dispatch", {**defaults, "test_email_user_id": "7"}, "anishelf-test-email"),
            (
                "workflow_dispatch",
                {"test_email_only": False, "test_database_only": False, "test_email_user_id": "7"},
                "anishelf-test-email",
            ),
            ("workflow_dispatch", {**defaults, "test_publisher_only": "tohan"}, "anishelf-scheduled-update"),
            (
                "workflow_dispatch",
                {**defaults, "test_publisher_only": "tohan", "test_email_user_id": "7"},
                "anishelf-scheduled-update",
            ),
            (
                "workflow_dispatch",
                {**defaults, "migrate_database_only": True, "test_email_only": True},
                "anishelf-scheduled-update",
            ),
        )
        for event_name, inputs, expected_group in cases:
            with self.subTest(event=event_name, inputs=inputs):
                self.assertEqual(_eval_actions_expr(expr, event_name, inputs), expected_group)


class FrontendBootstrapTests(unittest.TestCase):
    def test_home_bootstrap_does_not_prefetch_library_or_redundant_health(self) -> None:
        script = (ROOT / "web" / "app.js").read_text(encoding="utf-8")
        load_all = script.split("async function loadAll()", 1)[1].split(
            "async function loadStats()", 1
        )[0]

        self.assertNotIn("/api/health", load_all)
        self.assertNotIn("loadBooks()", load_all)
        self.assertIn('switchView(location.hash.slice(1) || "home", true)', load_all)


if __name__ == "__main__":
    unittest.main()
