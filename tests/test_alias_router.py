"""Sprint 43 #2 — exact proposal command aliases.

The aliases are verified at the dispatcher boundary so they cannot diverge from
/alert, /script, and /status behavior.  No live database or Telegram token is
used in this suite.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

PROJECT_DIR = Path(__file__).resolve().parent.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from app.services import telegram_bot as tb  # noqa: E402
from app.services.telegram_transport import Update  # noqa: E402


class AliasRouterTests(unittest.TestCase):
    @staticmethod
    def message(text: str, update_id: int = 4302) -> Update:
        return Update.from_payload({
            "update_id": update_id,
            "message": {
                "message_id": update_id,
                "from": {"id": 216719090, "username": "owner"},
                "chat": {"id": 216719090},
                "text": text,
            },
        })

    @staticmethod
    def context() -> MagicMock:
        ctx = MagicMock()
        ctx.bump = MagicMock()
        return ctx

    def test_proposal_route_table_is_exact(self):
        self.assertEqual(
            tb.PROPOSAL_COMMAND_ALIASES,
            {
                "/status": "/status",
                "/alerts": "/alert",
                "/drafts": "/script",
            },
        )

    def test_alerts_reuses_alert_handler_and_preserves_arguments(self):
        ctx = self.context()
        with patch.object(tb, "handle_alert") as handler:
            tb.dispatch(self.message("/alerts ВТБ warning 2"), ctx)
        handler.assert_called_once()
        routed, routed_ctx = handler.call_args.args
        self.assertIs(routed_ctx, ctx)
        self.assertEqual(routed.text, "/alert ВТБ warning 2")

    def test_drafts_reuses_script_handler_and_preserves_bot_mention(self):
        ctx = self.context()
        with patch.object(tb, "handle_script") as handler:
            tb.dispatch(self.message("/drafts@Enisey_radar_bot Альфа-Банк"), ctx)
        handler.assert_called_once()
        routed, routed_ctx = handler.call_args.args
        self.assertIs(routed_ctx, ctx)
        self.assertEqual(routed.text, "/script@Enisey_radar_bot Альфа-Банк")

    def test_status_reuses_existing_operational_handler(self):
        ctx = self.context()
        with patch.object(tb, "handle_status") as handler:
            tb.dispatch(self.message("/status"), ctx)
        handler.assert_called_once()
        routed, routed_ctx = handler.call_args.args
        self.assertIs(routed_ctx, ctx)
        self.assertEqual(routed.text, "/status")

    def test_alias_normalization_is_idempotent(self):
        once = tb._normalize_proposal_command(self.message("/alerts СберБанк"))
        twice = tb._normalize_proposal_command(once)
        self.assertEqual(once.text, "/alert СберБанк")
        self.assertEqual(twice.text, once.text)

    def test_help_lists_all_exact_proposal_commands(self):
        ctx = self.context()
        tb.handle_help(self.message("/help"), ctx)
        ctx.send.assert_called_once()
        body = ctx.send.call_args.args[1]
        self.assertIn("/status", body)
        self.assertIn("/alerts", body)
        self.assertIn("/drafts", body)
        self.assertIn("alias для /alert", body)
        self.assertIn("alias для /script", body)


if __name__ == "__main__":
    unittest.main()
