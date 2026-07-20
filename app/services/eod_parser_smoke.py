"""EOD HTML probe smoke — CLI wrapper.

Usage::

    python -m app.services.eod_parser_smoke            # probe only, JSON to stdout
    python -m app.services.eod_parser_smoke --seed     # probe + idempotent DB seed

Exit codes::

    0 - all live URLs parsed ≥ 1 product
    1 - some URLs returned no_data / probe_failed
    2 - all URLs failed (full outage)
"""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path

from app.config import BASE_DIR
from app.services.eod_parser import DEAD_URLS, probe_bank, seed_products


def _render_results(results) -> tuple[int, int]:
    success = 0
    failed = 0
    for probe, products in results:
        if probe.status == "ok" and products:
            success += 1
        else:
            failed += 1
        print(json.dumps({
            "url": probe.url,
            "final_url": probe.final_url,
            "http_code": probe.http_code,
            "status": probe.status,
            "error": probe.error,
            "products_found": len(products),
            "products": [asdict(p) for p in products],
        }, ensure_ascii=False, indent=2))
    return success, failed


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="EOD HTML probe smoke")
    parser.add_argument("--seed", action="store_true",
                        help="Seed parsed products into products table (idempotent)")
    parser.add_argument("--timeout", type=float, default=10.0,
                        help="HTTP timeout per URL (seconds)")
    args = parser.parse_args(argv)

    print(f"EOD dead URLs ({len(DEAD_URLS)}, NOT probed):")
    for url, cat, reason in DEAD_URLS:
        print(f"  - {url} [{cat}] — {reason}")
    print()

    results = probe_bank(timeout=args.timeout)
    success, failed = _render_results(results)
    print(f"\nSummary: {success} OK, {failed} failed")

    if args.seed:
        all_products = [p for _, products in results for p in products]
        if all_products:
            db_path = BASE_DIR / "data" / "marketing_radar.db"
            stats = seed_products(all_products, db_path)
            print(f"Seed: inserted={stats['inserted']}, skipped={stats['skipped']}, "
                  f"errors={stats['errors']}")
        else:
            print("Seed: nothing to seed (no products parsed)")

    if success > 0 and failed == 0:
        return 0
    if success == 0:
        return 2
    return 1


if __name__ == "__main__":
    sys.exit(main())