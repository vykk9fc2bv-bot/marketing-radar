"""Marketing Radar daily backend-agent chain.

The notification step now follows the owner setting
``telegram_live_push_enabled``.  Disabled means a truthful DB-recorded
simulation; enabled means the same outbox path calls the real Radar bot.
A CLI live override plus a repeatable kind filter exists for bounded canaries.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import traceback
from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional


def _bootstrap_path() -> None:
    project_root = Path(__file__).resolve().parent.parent.parent
    pstr = str(project_root)
    if pstr not in sys.path:
        sys.path.insert(0, pstr)


_bootstrap_path()

from app.monitor import run_daily_cycle  # noqa: E402
from app.config import DATABASE_PATH  # noqa: E402
from app.services import (  # noqa: E402
    banki_ru_playwright,
    lifecycle_engine,
    rss_monitor,
    sber_retail_playwright,
    source_chain,
    telegram_notifications,
    win_back_detector,
)
from app.services.event_detector import run_all  # noqa: E402
from app.services.field_reports import summary_for_date  # noqa: E402
from app.services.telegram_credentials import SETTINGS_PATH  # noqa: E402
from app.services.telegram_runtime import read_live_push_enabled  # noqa: E402
from app.services.telegram_transport import TelegramTransport  # noqa: E402


def _simulated_transport_send(*, chat_id: int, text: str, **_kwargs) -> dict:
    """No-network sender. The outbox records ``simulated``, never ``sent``."""
    return {
        "ok": True,
        "result": {
            "chat_id": int(chat_id),
            "message_id": 1,
            "text": str(text)[:50],
        },
    }


_simulated_transport_send.delivery_mode = "simulated"


def _resolve_notification_sender(live_override: Optional[bool] = None):
    live = (
        bool(live_override)
        if live_override is not None
        else read_live_push_enabled(SETTINGS_PATH)
    )
    if not live:
        return _simulated_transport_send
    transport = TelegramTransport()
    return transport.send_message


def _safe_step(name: str, fn) -> dict:
    try:
        out = fn()
        return {"status": "ok", **_jsonable(out)}
    except Exception as exc:  # surface failure shape without secrets
        return {
            "status": "error",
            "error": f"{type(exc).__name__}: {exc}",
            "traceback": traceback.format_exc(limit=8),
        }


def _jsonable(obj):
    if isinstance(obj, dict):
        return {k: _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonable(v) for v in obj]
    if isinstance(obj, (str, int, float, bool)) or obj is None:
        return obj
    return str(obj)


def _run_source_selection_step() -> dict:
    """Evaluate every bank's ordered source policy and persist the decisions.

    The existing ingestion jobs remain independent; this step is their shared
    policy/audit seam and does not pretend to suppress a parser that has no
    bank-scoped dispatch API yet.
    """
    config = source_chain.load_sources_config()
    coverage_provider = source_chain.build_sqlite_coverage_provider(
        DATABASE_PATH,
        config=config,
    )
    decisions: list[dict] = []
    warnings: list[dict] = []
    for bank in config.get("active_banks", []):
        bank_id = bank.get("bank_id") or bank.get("name")
        try:
            decision = source_chain.select_source(
                bank_id,
                coverage_provider,
                config=config,
            )
            audit_log_id = source_chain.record_source_decision(
                decision,
                DATABASE_PATH,
            )
            decisions.append({
                **decision,
                "bank_name": bank.get("name"),
                "audit_log_id": audit_log_id,
            })
        except (OSError, sqlite3.Error, ValueError) as exc:
            # Backward compatibility: source policy observability may degrade,
            # but the pre-existing daily monitor still proceeds.
            warnings.append({
                "bank_id": str(bank_id),
                "error": f"{type(exc).__name__}: {exc}",
                "fallback": "existing_daily_chain_behavior",
            })
    return {
        "decisions": decisions,
        "warnings": warnings,
        "fallbacks": sum(1 for row in decisions if row["fallback_triggered"]),
        "all_failed": sum(1 for row in decisions if row["all_failed"]),
    }


def _run_notification_step(
    date: str,
    *,
    live_override: Optional[bool],
    notification_kinds: Optional[Iterable[str]],
) -> dict:
    sender = _resolve_notification_sender(live_override)
    # Normal cron delivery is the owner-requested four-message brief. Keep the
    # old per-event dispatcher available only for explicit --notification-kind
    # canaries, so a legacy operator command cannot silently change cron format.
    if notification_kinds is not None:
        return telegram_notifications.cumulative_for_date(
            date,
            transport_send=sender,
            allowed_kinds=notification_kinds,
        )
    from app.services.daily_brief import build_daily_brief
    brief = build_daily_brief(date)
    return telegram_notifications.dispatch_daily_brief(
        date,
        brief=brief,
        transport_send=sender,
    )


def run_chain(
    date: str,
    stop_on_error: bool = False,
    *,
    notification_live_override: Optional[bool] = None,
    notification_kinds: Optional[Iterable[str]] = None,
) -> dict:
    """Run the complete pipeline; each step remains independently visible."""
    out = {"date": date, "steps": {}, "status": "ok"}
    # sber_retail step adaptive: live mode when Playwright importable,
    # honest waf-probe when only the signature-based fallback works.
    # Either path produces an audit row in data/sber_retail_ingest_log.jsonl
    # so the next cron ALWAYS leaves a trail (inserts OR fail-closed WAF log).
    _sr_mode = "live" if sber_retail_playwright.sync_playwright is not None else "waf-probe"
    sber_step = lambda: sber_retail_playwright.run(mode=_sr_mode)
    # banki.ru step adaptive: live mode when Playwright importable,
    # honest waf-probe when only the signature-based fallback works.
    # Either path produces an audit row in data/banki_ru_ingest_log.jsonl
    # so the next cron ALWAYS leaves a trail (inserts OR fail-closed WAF log).
    _br_mode = "live" if banki_ru_playwright.sync_playwright is not None else "waf-probe"
    banki_step = lambda: banki_ru_playwright.run(mode=_br_mode)
    steps = [
        ("source_selection", _run_source_selection_step),
        ("daily", lambda: run_daily_cycle(date)),
        ("sber_retail", sber_step),
        ("banki_ru", banki_step),
        ("events", lambda: run_all(date)),
        ("rss", lambda: rss_monitor.refresh_signals()),
        ("lifecycle", lambda: lifecycle_engine.run_cycle(date)),
        ("win_back", lambda: win_back_detector.run_cycle(date)),
        ("notif", lambda: _run_notification_step(
            date,
            live_override=notification_live_override,
            notification_kinds=notification_kinds,
        )),
        ("field_reports", lambda: summary_for_date(date)),
    ]

    for name, fn in steps:
        out["steps"][name] = _safe_step(name, fn)
        if out["steps"][name]["status"] != "ok" and stop_on_error:
            out["status"] = "failed"
            out["failed_step"] = name
            return out

    if any(step["status"] != "ok" for step in out["steps"].values()):
        out["status"] = "degraded"
        out["failed_steps"] = [
            name for name, step in out["steps"].items() if step["status"] != "ok"
        ]
    return out


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.services.daily_chain",
        description="Marketing Radar — full daily backend-agent pipeline",
    )
    parser.add_argument("date", nargs="?", default=None)
    parser.add_argument("--stop-on-error", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument(
        "--summary",
        action="store_true",
        help="Print compact step statuses plus the notification ledger.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--telegram-live",
        dest="telegram_live",
        action="store_const",
        const=True,
        default=None,
        help="Use the live Radar bot for this run (bounded owner canary).",
    )
    mode.add_argument(
        "--telegram-dry-run",
        dest="telegram_live",
        action="store_const",
        const=False,
        help="Force truthful simulated notification delivery for this run.",
    )
    parser.add_argument(
        "--notification-kind",
        action="append",
        choices=telegram_notifications.NOTIFICATION_KINDS,
        default=None,
        help="Limit notification delivery to one kind; repeatable.",
    )
    return parser


def main(argv=None) -> int:
    args = _build_parser().parse_args(argv)
    target_date = args.date or datetime.now().strftime("%Y-%m-%d")
    result = run_chain(
        target_date,
        stop_on_error=args.stop_on_error,
        notification_live_override=args.telegram_live,
        notification_kinds=args.notification_kind,
    )
    if args.summary:
        result = {
            "date": result["date"],
            "status": result["status"],
            "steps": {
                name: step.get("status")
                for name, step in result["steps"].items()
            },
            "notif": result["steps"].get("notif", {}),
        }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["status"] == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
