"""Sprint 2.5a — Daily monitor worker entry-point.

Thin CLI wrapper around `app.monitor.run_daily_cycle`. Lets a cron task or an
operator invoke the daily diff as a subprocess without going through the HTTP
API. Idempotent: re-running for the same date produces the same
`product_changes` rows thanks to the unique index on
(bank, product_name, change_type, snapshot_date).

Usage:
    python -m app.services.daily_monitor                       # today
    python -m app.services.daily_monitor 2026-07-15            # specific date
    python -m app.services.daily_monitor 2026-07-15 --force-rescrape
    python -m app.services.daily_monitor --json                # machine-readable
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path


def _bootstrap_path() -> None:
    """Ensure `app` package is importable when invoked as `python -m app.services.X`."""
    here = Path(__file__).resolve()
    project_root = here.parent.parent.parent
    pstr = str(project_root)
    if pstr not in sys.path:
        sys.path.insert(0, pstr)


_bootstrap_path()

from app.monitor import run_daily_cycle  # noqa: E402


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m app.services.daily_monitor",
        description="Marketing Radar — daily bank monitor cycle",
    )
    p.add_argument(
        "date",
        nargs="?",
        default=None,
        help="Date in YYYY-MM-DD (default: today, Europe/Moscow wall clock)",
    )
    p.add_argument(
        "--force-rescrape",
        action="store_true",
        help="Force re-scrape probes (Last-Modified HEAD) for every active bank",
    )
    p.add_argument(
        "--json",
        action="store_true",
        help="Print only the JSON result (suppresses Python log noise)",
    )
    return p


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    date = args.date or datetime.now().strftime("%Y-%m-%d")
    result = run_daily_cycle(date, force_rescrape=args.force_rescrape)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
