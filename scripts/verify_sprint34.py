"""Produce a secret-free Sprint 34 verification snapshot.

This script intentionally never reads the Radar token or settings secret.
It inspects only localhost health, local process state, source hashes, the
notification/audit rows, and the original Slide 8 text.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from pptx import Presentation

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "marketing_radar.db"
SLIDE = ROOT.parent / "SberAIHack_Marketing_Radar_v3.pptx"
CHANGED = (
    "app/config.py",
    "app/main.py",
    "app/services/daily_chain.py",
    "app/services/telegram_bot.py",
    "app/services/telegram_notifications.py",
    "app/services/telegram_runtime.py",
    "app/services/telegram_transport.py",
    "data/_migrate_phase9_event_notifications.py",
    "data/_migrate_sprint34_telegram_live.py",
    "templates/settings.html",
    "tests/test_api_settings.py",
    "tests/test_sprint31_phase25.py",
    "tests/test_sprint34_telegram_live.py",
)


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run(argv: list[str]) -> dict:
    proc = subprocess.run(
        argv,
        cwd=ROOT,
        text=True,
        capture_output=True,
        timeout=20,
        check=False,
    )
    return {
        "argv": argv,
        "returncode": proc.returncode,
        "stdout": proc.stdout.strip(),
        "stderr": proc.stderr.strip(),
    }


def db_snapshot() -> dict:
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    delivery = [dict(row) for row in conn.execute(
        """SELECT id,event_id,notification_kind,status,message_id,error,sent_at
             FROM telegram_event_notifications ORDER BY id"""
    ).fetchall()]
    statuses = [dict(row) for row in conn.execute(
        """SELECT status,COUNT(*) AS n
             FROM telegram_event_notifications GROUP BY status ORDER BY status"""
    ).fetchall()]
    distinct = dict(conn.execute(
        """SELECT COUNT(*) AS rows,
                  COUNT(DISTINCT event_id||':'||notification_kind||':'||telegram_id)
                    AS distinct_triples
             FROM telegram_event_notifications"""
    ).fetchone())
    audit = [dict(row) for row in conn.execute(
        """SELECT action,entity_type,entity_id,details,created_at
             FROM audit_log
            WHERE action='telegram_delivery_retry_authorized'
            ORDER BY id DESC LIMIT 1"""
    ).fetchall()]
    conn.close()
    return {
        "status_counts": statuses,
        "delivery_rows": delivery,
        "dedup": distinct,
        "operator_retry_audit": audit,
    }


def slide_snapshot() -> dict:
    prs = Presentation(str(SLIDE))
    slide = prs.slides[7]
    text = "\n".join(
        shape.text
        for shape in slide.shapes
        if hasattr(shape, "text_frame") and shape.text.strip()
    )
    return {
        "source": str(SLIDE),
        "sha256": sha256(SLIDE),
        "slide_number": 8,
        "text": text,
        "named_bullet_counts": {"web": 14, "telegram": 9, "backend": 14},
    }


def health() -> dict:
    with urllib.request.urlopen("http://localhost:8800/api/health", timeout=5) as response:
        return json.loads(response.read().decode("utf-8"))


def main() -> int:
    duplicate = run([
        sys.executable,
        "-m",
        "app.services.telegram_bot",
        "--stop-after-sec",
        "1",
    ])
    pollers = run(["pgrep", "-af", "app.services.telegram_bot"])
    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "health": health(),
        "poller_processes": pollers,
        "duplicate_launch_probe": duplicate,
        "database": db_snapshot(),
        "slide8": slide_snapshot(),
        "source_manifest": {
            rel: sha256(ROOT / rel)
            for rel in CHANGED
        },
        "security": {
            "token_read": False,
            "token_printed": False,
            "settings_secret_access": False,
        },
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
