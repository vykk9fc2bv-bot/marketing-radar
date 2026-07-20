"""Marketing Radar — FastAPI Application."""
import sys
from pathlib import Path

# Ensure app package is importable
sys.path.insert(0, str(Path(__file__).parent.parent))

import sqlite3
import anyio
import csv as csvlib
import io
from datetime import datetime
from fastapi import FastAPI, Request, Response, HTTPException, Depends
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
import bcrypt
import json
import re

from app.database import init_db, get_db
from app.config import APP_NAME, APP_VERSION, ROLES, SECRET_KEY, SESSION_COOKIE, BASE_DIR

# Sprint 45 #1: per-event winner-push for Lite A/B. The hook lives in
# lite_ab_set_winner() below — it routes through telegram_notifications.dispatch()
# so a winner-set appears as a real Telegram push (admin/product/marketing),
# with the UNIQUE dedup index (event_id, notification_kind, telegram_id)
# preventing duplicates against prior winner rows.
from app.services.telegram_credentials import SETTINGS_PATH  # noqa: E402
from app.services.telegram_runtime import read_live_push_enabled  # noqa: E402
from app.services.telegram_transport import TelegramTransport  # noqa: E402
from app.services import telegram_notifications  # noqa: E402


def _simulated_winner_push_sender():
    """No-network sender for winner-push (dry-run).

    Mirrors daily_chain._simulated_transport_send; the dispatcher's
    ``delivery_mode='simulated'`` flips the outbox row to status='simulated'
    rather than 'sent', so an operator who runs with live push disabled
    still sees an auditable DB trace.
    """
    def _send(*, chat_id: int, text: str, **_kwargs):
        return {
            "ok": True,
            "result": {
                "chat_id": int(chat_id),
                "message_id": 1,
                "text": str(text)[:50],
            },
        }
    _send.delivery_mode = "simulated"
    return _send


def _resolve_winner_push_sender():
    """Pick live vs. simulated transport for the winner push.

    Reads ``telegram_live_push_enabled`` from settings.json — same gate
    the daily_chain ``notif`` step uses, so a canary or dry-run toggle
    affects winner push in lockstep.
    """
    if read_live_push_enabled(SETTINGS_PATH):
        return TelegramTransport().send_message
    return _simulated_winner_push_sender()()


def _build_winner_item_row(sim_row, winner: str) -> dict:
    """Compose the dispatcher item_row for a winner-set push.

    bank and hypothesis come from the sim row; scores are formatted
    with 2 decimals. ``message`` carries the variant name + scores +
    hypothesis so the recipient does not need a separate lookup to
    understand the decision.
    """
    if sim_row is None:
        return {
            "bank": "Lite A/B",
            "product_name": "winner-set",
            "severity": "info",
            "message": f"winner={winner}",
        }
    score_a = sim_row["keyword_score_a"]
    score_b = sim_row["keyword_score_b"]
    score_a_str = f"{score_a:.2f}" if score_a is not None else "—"
    score_b_str = f"{score_b:.2f}" if score_b is not None else "—"
    bank = (sim_row["bank"] or "").strip() or "Lite A/B"
    hypothesis = (sim_row["hypothesis"] or "").strip()
    if hypothesis:
        message = (
            f"Variant <b>{winner.upper()}</b> выбран для «{sim_row['name']}»: "
            f"scores A={score_a_str} / B={score_b_str}. "
            f"Гипотеза: <i>{hypothesis}</i>"
        )
    else:
        message = (
            f"Variant <b>{winner.upper()}</b> выбран для «{sim_row['name']}»: "
            f"scores A={score_a_str} / B={score_b_str}"
        )
    return {
        "bank": bank,
        "product_name": sim_row["name"],
        "category": sim_row["category"],
        "hypothesis": hypothesis,
        "score_a": score_a,
        "score_b": score_b,
        "winner": winner,
        "severity": "info",
        "message": message,
    }

app = FastAPI(title=APP_NAME, version=APP_VERSION)

# Mount static files
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")

# Templates
templates = Jinja2Templates(directory=BASE_DIR / "templates")


# ============ Auth helpers ============

def get_session_user(request: Request):
    """Get current user from session cookie."""
    import hmac
    session_data = request.cookies.get(SESSION_COOKIE)
    if not session_data:
        return None
    try:
        import base64
        data = base64.b64decode(session_data.encode()).decode()
        user_data = json.loads(data)
        if hmac.compare_digest(user_data.get("secret", ""), SECRET_KEY[:8]):
            return user_data
    except Exception:
        pass
    return None


def create_session(user_id: int, username: str, role: str) -> str:
    """Create session token."""
    import base64
    data = json.dumps({
        "user_id": user_id,
        "username": username,
        "role": role,
        "secret": SECRET_KEY[:8]
    })
    return base64.b64encode(data.encode()).decode()


def require_auth(request: Request):
    """Require authentication."""
    user = get_session_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="Требуется авторизация")
    return user


def require_admin(request: Request):
    """Require admin role."""
    user = require_auth(request)
    if user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Требуются права администратора")
    return user


# ============ Routes ============

@app.on_event("startup")
async def startup():
    """Initialize database on startup."""
    await init_db()
    print(f"✅ {APP_NAME} v{APP_VERSION} запущен")
    print(f"   База данных: {BASE_DIR / 'data' / 'marketing_radar.db'}")


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    """Main page or redirect to login."""
    user = get_session_user(request)
    if not user:
        return RedirectResponse(url="/login")
    return templates.TemplateResponse("dashboard.html", {
        "request": request,
        "user": user,
        "roles": ROLES,
        "app_name": APP_NAME,
        "app_version": APP_VERSION
    })


@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    """Login page."""
    return templates.TemplateResponse(
        "login.html",
        {"request": request, "app_name": APP_NAME, "app_version": APP_VERSION},
    )


@app.post("/login")
async def login(request: Request):
    """Handle login."""
    form = await request.json()
    username = form.get("username", "").strip()
    password = form.get("password", "").encode()
    
    if not username or not password:
        return JSONResponse({"error": "Логин и пароль обязательны"}, status_code=400)
    
    db = await get_db()
    try:
        cursor = await db.execute(
            "SELECT id, username, password_hash, role, full_name FROM users WHERE username = ?",
            (username,)
        )
        user = await cursor.fetchone()
        
        if not user or not bcrypt.checkpw(password, user["password_hash"].encode()):
            return JSONResponse({"error": "Неверный логин или пароль"}, status_code=401)
        
        session = create_session(user["id"], user["username"], user["role"])
        response = JSONResponse({"redirect": "/"})
        response.set_cookie(
            SESSION_COOKIE, session,
            httponly=True,
            secure=False,  # Set True in production with HTTPS
            max_age=86400    # 24 hours
        )
        return response
    finally:
        await db.close()


@app.get("/logout")
async def logout():
    """Logout."""
    response = RedirectResponse(url="/login")
    response.delete_cookie(SESSION_COOKIE)
    return response


@app.get("/api/me")
async def api_me(request: Request):
    """Get current user info."""
    user = get_session_user(request)
    if not user:
        return JSONResponse({"authenticated": False})
    return JSONResponse({"authenticated": True, **user})


# ============ Competitors API ============

@app.get("/api/competitors")
async def get_competitors(request: Request):
    """Get list of competitor banks."""
    user = require_auth(request)

    db = await get_db()
    try:
        cursor = await db.execute(
            "SELECT id, name, domain, segment, active, "
            "COALESCE(updated_at, created_at, CURRENT_TIMESTAMP) AS updated_at "
            "FROM competitor_banks ORDER BY name"
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]
    finally:
        await db.close()


@app.post("/api/competitors/upload")
async def upload_competitors_csv(request: Request):
    """Bulk-upload competitor banks from CSV (admin only).

    Body (multipart/form-data): file=<CSV> with columns name,domain,segment.
    Headers can include `active` (1/0) and `display_name` (optional).
    Returns: { inserted, updated, skipped, errors, total_rows }.
    """
    require_admin(request)

    import csv as csvlib
    import io

    form = await request.form()
    upload = form.get("file")
    if upload is None or not hasattr(upload, "filename"):
        return JSONResponse({"error": "Файл не передан (поле 'file')"}, status_code=400)
    raw = await upload.read()
    text = None
    for enc in ("utf-8-sig", "utf-8", "cp1251"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        return JSONResponse({"error": "Не удалось декодировать файл (попробуйте UTF-8 или CP1251)"},
                            status_code=400)

    reader = csvlib.DictReader(io.StringIO(text))
    if not reader.fieldnames or "name" not in reader.fieldnames or "domain" not in reader.fieldnames:
        return JSONResponse(
            {"error": "CSV должен содержать колонки name,domain (segment — опционально)"},
            status_code=400,
        )

    inserted = 0
    updated = 0
    skipped = 0
    errors = []
    rows = list(reader)
    db = await get_db()
    try:
        for i, row in enumerate(rows, 2):  # row 2 = first data row (1 is header)
            name = (row.get("name") or "").strip()
            domain = (row.get("domain") or "").strip()
            segment = (row.get("segment") or "").strip().lower() or None
            active_raw = (row.get("active") or "1").strip()
            try:
                active = int(active_raw)
            except ValueError:
                active = 1
            if not name or not domain:
                errors.append({"row": i, "error": "empty name or domain", "data": row})
                skipped += 1
                continue
            if segment and segment not in ("retail", "smb", "both"):
                errors.append({"row": i, "error": f"bad segment '{segment}'", "data": row})
                skipped += 1
                continue
            try:
                cursor = await db.execute(
                    "SELECT id FROM competitor_banks WHERE name = ?", (name,)
                )
                existing = await cursor.fetchone()
                if existing:
                    await db.execute(
                        """UPDATE competitor_banks
                           SET domain = ?, segment = ?, active = ?
                           WHERE id = ?""",
                        (domain, segment, active, existing["id"]),
                    )
                    updated += 1
                else:
                    await db.execute(
                        """INSERT INTO competitor_banks (name, domain, segment, active)
                           VALUES (?, ?, ?, ?)""",
                        (name, domain, segment, active),
                    )
                    inserted += 1
            except Exception as e:
                errors.append({"row": i, "error": str(e), "data": row})
                skipped += 1
        await db.commit()
        return {
            "status": "ok",
            "total_rows": len(rows),
            "inserted": inserted,
            "updated": updated,
            "skipped": skipped,
            "errors": errors[:20],  # cap
        }
    finally:
        await db.close()


@app.get("/competitors", response_class=HTMLResponse)
async def competitors_page(request: Request):
    """Competitors admin page (Sprint 2.9 — feature #13)."""
    user = get_session_user(request)
    if not user:
        return RedirectResponse(url="/login")
    return templates.TemplateResponse(
        "competitors.html",
        {
            "request": request,
            "user": user,
            "roles": ROLES,
            "app_name": APP_NAME,
            "app_version": APP_VERSION,
        },
    )


@app.get("/competitors_sample.csv")
async def competitors_sample_csv():
    """Sample CSV template for /api/competitors/upload."""
    sample = (
        "name,domain,segment,active\n"
        "СберБанк,sberbank.ru,both,1\n"
        "Альфа-Банк,alfabank.ru,both,1\n"
        "ВТБ,vtb.ru,both,1\n"
        "Т-Банк,tbank.ru,retail,1\n"
        "Озон Банк,ozonbank.ru,retail,1\n"
        "WB Банк,wbbank.ru,retail,0\n"
    )
    from fastapi.responses import Response
    return Response(
        content="\ufeff" + sample,  # BOM для Excel
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="competitors_sample.csv"'},
    )


@app.get("/users", response_class=HTMLResponse)
async def users_page(request: Request):
    """Users admin page (Sprint 2.9 — feature #13)."""
    user = get_session_user(request)
    if not user or user["role"] != "admin":
        return RedirectResponse(url="/login")
    return templates.TemplateResponse(
        "users.html",
        {
            "request": request,
            "user": user,
            "roles": ROLES,
            "app_name": APP_NAME,
            "app_version": APP_VERSION,
        },
    )


# ============ Event detector rules (admin only) ============

@app.get("/rules", response_class=HTMLResponse)
async def rules_page(request: Request):
    """Editable event-detector thresholds (admin only)."""
    user = get_session_user(request)
    if not user or user["role"] != "admin":
        return RedirectResponse(url="/login")
    return templates.TemplateResponse(
        "rules.html",
        {
            "request": request,
            "user": user,
            "roles": ROLES,
            "app_name": APP_NAME,
            "app_version": APP_VERSION,
        },
    )


@app.get("/api/rules")
async def get_rules(request: Request):
    """Return the merged event-detector rules (admin only)."""
    require_admin(request)
    from app.services.event_detector import DEFAULT_RULES, load_rules
    return {"rules": load_rules(), "available": sorted(DEFAULT_RULES)}


@app.put("/api/rules")
async def update_rules(request: Request):
    """Validate and persist event-detector rules, recording an audit row."""
    user = require_admin(request)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "JSON body required"}, status_code=400)
    candidate = body.get("rules") if isinstance(body, dict) and "rules" in body else body
    from app.services.event_detector import save_rules
    try:
        rules = save_rules(candidate)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    db = await get_db()
    try:
        await db.execute(
            """INSERT INTO audit_log (user_id, action, entity_type, details)
               VALUES (?, ?, ?, ?)""",
            (user["user_id"], "update_event_rules", "event_rules",
             json.dumps({"rule_names": sorted(rules)}, ensure_ascii=False)),
        )
        await db.commit()
    finally:
        await db.close()
    return {"status": "ok", "rules": rules}


# ============ Products API ============

@app.get("/api/products")
async def get_products(request: Request, bank: str = None, category: str = None, segment: str = None):
    """Get products with optional filters."""
    user = require_auth(request)
    
    db = await get_db()
    try:
        query = "SELECT * FROM products WHERE 1=1"
        params = []
        
        if bank:
            query += " AND bank_name = ?"
            params.append(bank)
        if category:
            query += " AND category = ?"
            params.append(category)
        if segment:
            query += " AND segment = ?"
            params.append(segment)
        
        query += " ORDER BY updated_at DESC LIMIT 500"
        
        cursor = await db.execute(query, params)
        rows = await cursor.fetchall()
        from app.services.source_chain import load_sources_config, source_ui_meta
        source_config = load_sources_config()
        products = []
        for row in rows:
            product = dict(row)
            product["data_source"] = source_ui_meta(
                product.get("bank_name", ""),
                product.get("source"),
                product.get("external_url"),
                config=source_config,
            )
            products.append(product)
        return products
    finally:
        await db.close()


@app.post("/api/products")
async def add_product(request: Request):
    """Add product manually."""
    user = require_auth(request)
    if user["role"] not in ("admin", "product"):
        raise HTTPException(status_code=403, detail="Нет прав")

    data = await request.json()

    db = await get_db()
    try:
        await db.execute(
            """INSERT INTO products (bank_name, category, product_name, rate, conditions, segment, source)
               VALUES (?, ?, ?, ?, ?, ?, 'manual')""",
            (data["bank_name"], data["category"], data["product_name"],
             data.get("rate"), data.get("conditions"), data.get("segment", "retail"))
        )
        await db.commit()
        return {"status": "ok"}
    finally:
        await db.close()


@app.get("/api/products/{product_id}/history")
async def get_product_history(product_id: int, request: Request):
    """History timeline for a single product (Sprint 2.9 — feature #2).

    Joins product_changes to the given product_id and ALSO falls back to
    (bank_name, product_name) match for changes whose product_id was never
    resolved (e.g. aggregator inserts that pre-date the FK resolution path).

    Returns:
      {
        "product": { ...full product row... },
        "history": [
            { change_type, old_value, new_value, detected_at,
              snapshot_date, source, ext_id, source_label },
            ...
        ],
        "total": N
      }
    """
    user = require_auth(request)

    db = await get_db()
    try:
        cursor = await db.execute("SELECT * FROM products WHERE id = ?", (product_id,))
        product = await cursor.fetchone()
        if not product:
            return JSONResponse(
                {"error": f"Продукт id={product_id} не найден"},
                status_code=404,
            )

        cursor = await db.execute(
            """SELECT pc.id,
                      pc.change_type,
                      pc.old_value,
                      pc.new_value,
                      pc.detected_at,
                      pc.snapshot_date,
                      pc.source,
                      pc.ext_id,
                      CASE
                          WHEN pc.source = 'sravni.ru'        THEN 'Агрегатор: sravni.ru'
                          WHEN pc.source = 'banki.ru'         THEN 'Агрегатор: banki.ru'
                          WHEN pc.source = 'bank-direct'      THEN 'Bank-direct (PDF/XLSX)'
                          WHEN pc.source = 'aggregator'       THEN 'Агрегатор'
                          ELSE COALESCE(pc.source, 'неизвестно')
                      END AS source_label
               FROM product_changes pc
               WHERE pc.product_id = ?
                  OR (pc.bank = ? AND pc.product_name = ?)
               ORDER BY pc.detected_at DESC, pc.id DESC""",
            (product_id, product["bank_name"], product["product_name"]),
        )
        rows = await cursor.fetchall()
        history = [dict(r) for r in rows]
        from app.services.source_chain import load_sources_config, source_ui_meta
        product_data = dict(product)
        product_data["data_source"] = source_ui_meta(
            product_data.get("bank_name", ""),
            product_data.get("source"),
            product_data.get("external_url"),
            config=load_sources_config(),
        )

        return {
            "product": product_data,
            "history": history,
            "total": len(history),
        }
    finally:
        await db.close()


@app.get("/products", response_class=HTMLResponse)
async def products_page(request: Request):
    """Products list page (Sprint 2.9 — closes dead sidebar link)."""
    user = get_session_user(request)
    if not user:
        return RedirectResponse(url="/login")
    return templates.TemplateResponse(
        "products.html",
        {
            "request": request,
            "user": user,
            "roles": ROLES,
            "app_name": APP_NAME,
            "app_version": APP_VERSION,
        },
    )


@app.get("/products/{product_id}/history", response_class=HTMLResponse)
async def product_history_page(product_id: int, request: Request):
    """Render the history timeline page for a single product."""
    user = get_session_user(request)
    if not user:
        return RedirectResponse(url="/login")
    return templates.TemplateResponse(
        "product_history.html",
        {
            "request": request,
            "user": user,
            "roles": ROLES,
            "app_name": APP_NAME,
            "app_version": APP_VERSION,
            "product_id": product_id,
        },
    )


# The duplicate Sprint 2.9 history/page and early /alerts route definitions
# were removed in Sprint 3.0. Route uniqueness is now regression-tested.


@app.get("/api/products/recent-changes")
async def get_recent_changes(request: Request):
    """Top 5 most recent product_changes (linked + aggregator rows).
    For linked rows returns history_link=/products/{id}/history; aggregator rows
    have product_id=NULL and no link until aggregator_monitor links them."""
    user = require_auth(request)

    db = await get_db()
    try:
        cursor = await db.execute(
            """SELECT pc.id, pc.product_id, pc.bank, pc.product_name,
                      pc.change_type, pc.detected_at, pc.source,
                      p.rate AS current_rate
               FROM product_changes pc
               LEFT JOIN products p ON p.id = pc.product_id
               ORDER BY pc.detected_at DESC
               LIMIT 5"""
        )
        rows = await cursor.fetchall()
        return [
            {
                "id": r["product_id"],
                "bank_name": r["bank"] or "Неизвестный банк",
                "product_name": r["product_name"] or "(без названия)",
                "change_type": r["change_type"],
                "detected_at": r["detected_at"],
                "rate": r["current_rate"],
                "source": r["source"],
                "history_link": f"/products/{r['product_id']}/history" if r["product_id"] else None,
            }
            for r in rows
        ]
    finally:
        await db.close()


# ============ Dashboard API ============

@app.get("/api/dashboard/stats")
async def dashboard_stats(request: Request):
    """Dashboard statistics."""
    user = require_auth(request)
    
    db = await get_db()
    try:
        stats = {}
        
        # Total products
        cursor = await db.execute("SELECT COUNT(*) as cnt FROM products")
        row = await cursor.fetchone()
        stats["total_products"] = row["cnt"]

        # Products by bank
        cursor = await db.execute(
            "SELECT bank_name, COUNT(*) as cnt FROM products GROUP BY bank_name ORDER BY cnt DESC"
        )
        stats["by_bank"] = [dict(r) for r in await cursor.fetchall()]

        # Macro indicators (FX rates from CBR daily_utf8.xml)
        # Sprint 2.9 Phase 3: cbr_currency_rates stores {date, char_code, value, ...}.
        # We expose stats.macro with one entry per code; the dashboard JS reads
        # .cbr_usd.value, .cbr_eur.value, .cbr_key_rate. Key rate is a known
        # information gap for v1 — cbr-xml-daily.ru returns only FX, and the
        # cbr.ru/key-rate/ HTML / XML_KeyRate.asp paths returned 404 in our probe.
        cursor = await db.execute(
            """SELECT char_code, value, date AS observed_at
               FROM cbr_currency_rates
               WHERE date = (SELECT MAX(date) FROM cbr_currency_rates)
                 AND char_code IN ('USD','EUR','GBP','CNY')"""
        )
        macro = {"cbr_key_rate": None}
        for r in await cursor.fetchall():
            macro[f"cbr_{r['char_code'].lower()}"] = {
                "value": r["value"],
                "observed_at": r["observed_at"],
            }
        stats["macro"] = macro

        # Unacknowledged alerts
        cursor = await db.execute(
            "SELECT COUNT(*) as cnt FROM alerts WHERE acknowledged = 0"
        )
        stats["unread_alerts"] = (await cursor.fetchone())["cnt"]
        
        # Recent changes
        cursor = await db.execute(
            "SELECT COUNT(*) as cnt FROM product_changes WHERE detected_at > datetime('now', '-7 days')"
        )
        stats["weekly_changes"] = (await cursor.fetchone())["cnt"]
        
        # Active promo campaigns
        cursor = await db.execute(
            "SELECT COUNT(*) as cnt FROM promo_campaigns WHERE end_date IS NULL OR end_date > date('now')"
        )
        stats["active_promos"] = (await cursor.fetchone())["cnt"]

        # Sprint 3.0: review friction + actionable opportunity windows.
        cursor = await db.execute(
            """SELECT COUNT(*) AS cnt FROM competitor_reviews
               WHERE sentiment_label='negative'
                 AND (published_at IS NULL OR published_at >= datetime('now', '-30 days'))"""
        )
        stats["negative_reviews_30d"] = (await cursor.fetchone())["cnt"]
        cursor = await db.execute(
            """SELECT COUNT(*) AS cnt FROM promo_campaigns
               WHERE COALESCE(status, 'active') != 'archived'
                 AND end_date BETWEEN date('now', '-30 days') AND date('now', '+30 days')"""
        )
        stats["actionable_windows"] = (await cursor.fetchone())["cnt"]
        
        return stats
    finally:
        await db.close()


# ============ Alerts API ============

@app.get("/api/alerts")
async def get_alerts(request: Request,
                     severity: str = None,
                     acknowledged: str = None,
                     change_type: str = None,
                     bank: str = None,
                     limit: int = 50,
                     offset: int = 0):
    """Get alerts for current user. Optional filters:
      - severity: info | warning | critical
      - acknowledged: 0 (unread) | 1 (read) | all
      - change_type: e.g. new_rate, new_product, removed, fee_change
      - bank: СберБанк | Альфа-Банк | ВТБ | Т-Банк
    Pagination via limit (1..200, default 50) and offset (default 0).
    Response includes `total` (with current filters) for the UI badge.
    """
    user = require_auth(request)

    limit = max(1, min(int(limit), 200))
    offset = max(0, int(offset))

    db = await get_db()
    try:
        where = []
        params: list = []
        # acknowledged filter
        if acknowledged in (None, "0"):
            where.append("a.acknowledged = 0")
        elif acknowledged == "1":
            where.append("a.acknowledged = 1")
        # else "all" → no constraint
        if severity in ("info", "warning", "critical"):
            where.append("a.severity = ?")
            params.append(severity)
        if change_type:
            where.append("pc.change_type = ?")
            params.append(change_type)
        if bank:
            where.append("pc.bank = ?")
            params.append(bank)
        where_clause = (" WHERE " + " AND ".join(where)) if where else ""

        # Total count under current filters (for UI badge / pagination)
        count_sql = (
            "SELECT COUNT(*) AS c FROM alerts a "
            "LEFT JOIN product_changes pc ON a.change_id = pc.id"
            + where_clause
        )
        cursor = await db.execute(count_sql, params)
        total = (await cursor.fetchone())["c"]

        # Severity breakdown for the UI (always under current non-severity filter)
        breakdown_where: list[str] = []
        breakdown_params: list = []
        # acknowledged
        if acknowledged in (None, "0"):
            breakdown_where.append("a.acknowledged = 0")
        elif acknowledged == "1":
            breakdown_where.append("a.acknowledged = 1")
        if change_type:
            breakdown_where.append("pc.change_type = ?")
            breakdown_params.append(change_type)
        if bank:
            breakdown_where.append("pc.bank = ?")
            breakdown_params.append(bank)
        breakdown_clause = (" WHERE " + " AND ".join(breakdown_where)) if breakdown_where else ""
        breakdown_sql = (
            "SELECT "
            "  SUM(CASE WHEN a.severity='critical' THEN 1 ELSE 0 END) AS cnt_critical, "
            "  SUM(CASE WHEN a.severity='warning'  THEN 1 ELSE 0 END) AS cnt_warning, "
            "  SUM(CASE WHEN a.severity='info'     THEN 1 ELSE 0 END) AS cnt_info "
            "FROM alerts a "
            "LEFT JOIN product_changes pc ON a.change_id = pc.id"
            + breakdown_clause
        )
        cursor = await db.execute(breakdown_sql, breakdown_params)
        b_row = await cursor.fetchone()
        severity_breakdown = {
            "critical": b_row["cnt_critical"] or 0,
            "warning":  b_row["cnt_warning"]  or 0,
            "info":     b_row["cnt_info"]     or 0,
        }

        list_sql = (
            "SELECT a.id, a.change_id, a.severity, a.message, a.acknowledged, a.created_at, "
            "       pc.change_type, pc.bank AS pc_bank, pc.product_name, pc.category, "
            "       pc.product_id, pc.old_value, pc.new_value, pc.source, pc.detected_at "
            "FROM alerts a "
            "LEFT JOIN product_changes pc ON a.change_id = pc.id"
            + where_clause
            + " ORDER BY a.created_at DESC LIMIT ? OFFSET ?"
        )
        cursor = await db.execute(list_sql, params + [limit, offset])
        rows = await cursor.fetchall()
        items = []
        for r in rows:
            d = dict(r)
            d["acknowledged"] = bool(d["acknowledged"])
            d["history_link"] = (
                f"/products/{d['product_id']}/history"
                if d.get("product_id") else None
            )
            items.append(d)
        return {
            "total": total,
            "limit": limit,
            "offset": offset,
            "items": items,
            "severity_breakdown": severity_breakdown,
        }
    finally:
        await db.close()


@app.post("/api/alerts/{alert_id}/acknowledge")
async def acknowledge_alert(alert_id: int, request: Request):
    """Acknowledge an alert (idempotent)."""
    user = require_auth(request)

    db = await get_db()
    try:
        await db.execute(
            "UPDATE alerts SET acknowledged = 1 WHERE id = ?", (alert_id,)
        )
        await db.commit()
        return {"status": "ok", "alert_id": alert_id}
    finally:
        await db.close()


@app.post("/api/alerts/acknowledge-all")
async def acknowledge_all_alerts(request: Request, severity: str = None):
    """Bulk-acknowledge all (optionally filtered by severity) unack alerts."""
    user = require_auth(request)

    where = ["acknowledged = 0"]
    params: list = []
    if severity and severity in ("info", "warning", "critical"):
        where.append("severity = ?")
        params.append(severity)

    db = await get_db()
    try:
        cursor = await db.execute(
            f"UPDATE alerts SET acknowledged = 1 WHERE {' AND '.join(where)}",
            params,
        )
        await db.commit()
        return {"status": "ok", "updated": cursor.rowcount}
    finally:
        await db.close()


@app.get("/alerts", response_class=HTMLResponse)
async def alerts_page(request: Request):
    """Alerts feed page (Sprint 2.9 — feature #4)."""
    user = get_session_user(request)
    if not user:
        return RedirectResponse(url="/login")
    return templates.TemplateResponse(
        "alerts.html",
        {
            "request": request,
            "user": user,
            "roles": ROLES,
            "app_name": APP_NAME,
            "app_version": APP_VERSION,
        },
    )


@app.get("/api/sentiment/signals")
async def api_sentiment_signals(request: Request,
                                bank: str = None,
                                sentiment: str = None,
                                limit: int = 50,
                                offset: int = 0):
    """Recent source-attributed RSS/review sentiment signals."""
    require_auth(request)
    from app.services.rss_monitor import list_signals
    return await anyio.to_thread.run_sync(
        lambda: list_signals(bank=bank, sentiment=sentiment, limit=limit, offset=offset)
    )


@app.post("/api/sentiment/refresh")
async def api_sentiment_refresh(request: Request):
    """Refresh the bounded RSS/review source registry (admin only)."""
    require_admin(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        return JSONResponse({"error": "JSON object required"}, status_code=400)
    try:
        page_size = int(body.get("page_size", 25))
    except (TypeError, ValueError):
        return JSONResponse({"error": "page_size must be an integer"}, status_code=400)
    from app.services.rss_monitor import refresh_signals
    return await anyio.to_thread.run_sync(
        lambda: refresh_signals(page_size=page_size)
    )


@app.get("/sentiment", response_class=HTMLResponse)
async def sentiment_page(request: Request):
    """RSS and review signal feed."""
    user = get_session_user(request)
    if not user:
        return RedirectResponse(url="/login")
    return templates.TemplateResponse(
        "sentiment.html",
        {
            "request": request,
            "user": user,
            "roles": ROLES,
            "app_name": APP_NAME,
            "app_version": APP_VERSION,
        },
    )


# ============ Sentiment Reviews + Opportunity Windows (Sprint 3.0) ============

@app.get("/api/reviews")
async def api_reviews(request: Request,
                      bank: str = None,
                      sentiment: str = None,
                      product_tag: str = None,
                      limit: int = 30,
                      offset: int = 0):
    """Source-attributed competitor review feed with deterministic sentiment."""
    require_auth(request)
    from app.services.review_sentiment import query_reviews
    return await anyio.to_thread.run_sync(
        lambda: query_reviews(
            bank=bank,
            sentiment=sentiment,
            product_tag=product_tag,
            limit=limit,
            offset=offset,
        )
    )


@app.post("/api/reviews/refresh")
async def api_reviews_refresh(request: Request):
    """Fetch a bounded latest page from Sravni for four banks (admin only)."""
    require_admin(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    try:
        page_size = int(body.get("page_size", 25))
    except (TypeError, ValueError):
        return JSONResponse({"error": "page_size must be an integer"}, status_code=400)
    from app.services.review_sentiment import refresh_reviews
    return await anyio.to_thread.run_sync(
        lambda: refresh_reviews(page_size=page_size)
    )


@app.get("/reviews", response_class=HTMLResponse)
async def reviews_page(request: Request):
    """Competitor review/sentiment feed (Web SPA item #6)."""
    user = get_session_user(request)
    if not user:
        return RedirectResponse(url="/login")
    return templates.TemplateResponse(
        "reviews.html",
        {
            "request": request,
            "user": user,
            "roles": ROLES,
            "app_name": APP_NAME,
            "app_version": APP_VERSION,
        },
    )


@app.get("/api/opportunities")
async def api_opportunities(request: Request,
                            bank: str = None,
                            stage: str = None,
                            actionable: str = None,
                            as_of: str = None):
    """Compute T-30/T-14/T-7/post-expiry windows from promo end dates."""
    require_auth(request)
    actionable_value = None
    if actionable is not None:
        normalized = actionable.strip().lower()
        if normalized in {"1", "true", "yes"}:
            actionable_value = True
        elif normalized in {"0", "false", "no"}:
            actionable_value = False
        else:
            return JSONResponse({"error": "actionable must be true or false"}, status_code=400)
    from app.services.opportunity_windows import STAGE_META, list_opportunities
    if stage and stage not in STAGE_META:
        return JSONResponse({"error": "unknown opportunity stage"}, status_code=400)
    try:
        return await anyio.to_thread.run_sync(
            lambda: list_opportunities(
                as_of=as_of,
                bank=bank,
                stage=stage,
                actionable=actionable_value,
            )
        )
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)


@app.post("/api/opportunities/campaigns")
async def api_opportunity_campaign(request: Request):
    """Create/update a source-attributed competitor campaign (admin only)."""
    require_admin(request)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "JSON body required"}, status_code=400)
    from app.services.opportunity_windows import upsert_campaign
    try:
        return await anyio.to_thread.run_sync(lambda: upsert_campaign(body))
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)


@app.post("/api/opportunities/sync")
async def api_opportunities_sync(request: Request):
    """Sync products with explicit promo_text + valid_until (admin only)."""
    require_admin(request)
    from app.services.opportunity_windows import sync_campaigns_from_products
    return await anyio.to_thread.run_sync(sync_campaigns_from_products)


@app.get("/api/win-back/actions")
async def api_win_back_actions(request: Request, status: str = None, limit: int = 100):
    """Return proposed retention/counter-offer actions for expiring promos."""
    require_auth(request)
    from app.services.win_back_detector import list_actions
    return {
        "items": await anyio.to_thread.run_sync(
            lambda: list_actions(status=status, limit=limit)
        ),
        "status": status,
    }


@app.get("/api/win-back/actions/{action_id}")
async def api_win_back_action(action_id: int, request: Request):
    """Read one win-back action for a CRM/manual follow-up."""
    require_auth(request)
    from app.services.win_back_detector import list_actions
    items = await anyio.to_thread.run_sync(lambda: list_actions(limit=500))
    for item in items:
        if item["id"] == action_id:
            return item
    return JSONResponse({"error": "win-back action not found"}, status_code=404)


@app.get("/opportunities", response_class=HTMLResponse)
async def opportunities_page(request: Request):
    """Opportunity-window registry (Web SPA item #11)."""
    user = get_session_user(request)
    if not user:
        return RedirectResponse(url="/login")
    return templates.TemplateResponse(
        "opportunities.html",
        {
            "request": request,
            "user": user,
            "roles": ROLES,
            "app_name": APP_NAME,
            "app_version": APP_VERSION,
        },
    )


# ============ Compliance pre-check + feedback (backend-agent) ============

@app.post("/api/compliance/check")
async def api_compliance_check(request: Request):
    """Run the deterministic legal/regulatory/brand baseline."""
    user = require_auth(request)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "JSON body required"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "JSON object required"}, status_code=400)
    from app.services.compliance_check import check_text
    try:
        result = check_text(body.get("text", ""))
    except (TypeError, ValueError, OSError, json.JSONDecodeError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    # Keep the check result ephemeral; only explicit feedback enters durable
    # learning state. The caller may associate it with an action_id later.
    result["checked_by"] = user["username"]
    return result


@app.get("/compliance", response_class=HTMLResponse)
async def compliance_page(request: Request):
    """Compliance pre-check page."""
    user = get_session_user(request)
    if not user:
        return RedirectResponse(url="/login")
    return templates.TemplateResponse(
        "compliance.html",
        {
            "request": request,
            "user": user,
            "roles": ROLES,
            "app_name": APP_NAME,
            "app_version": APP_VERSION,
        },
    )


# ============ Audit-trail (admin only, Slide 8 #14) ============

@app.get("/audit", response_class=HTMLResponse)
async def audit_page(request: Request):
    """Audit-trail page (admin only)."""
    user = get_session_user(request)
    if not user or user["role"] != "admin":
        return RedirectResponse(url="/login")
    return templates.TemplateResponse(
        "audit.html",
        {
            "request": request,
            "user": user,
            "roles": ROLES,
            "app_name": APP_NAME,
            "app_version": APP_VERSION,
        },
    )


@app.get("/api/audit")
async def api_audit(
    request: Request,
    action: str = "",
    entity_type: str = "",
    user_id: int = 0,
    limit: int = 100,
    offset: int = 0,
):
    """Return paginated audit_log rows joined with users (admin only).

    Filters: action (LIKE), entity_type (LIKE), user_id (exact). Default
    limit=100, max=500. Sorted by id DESC (newest first).
    """
    require_admin(request)
    limit = max(1, min(int(limit), 500))
    offset = max(0, int(offset))
    where, params = [], []
    if action:
        where.append("a.action LIKE ?")
        params.append(f"%{action}%")
    if entity_type:
        where.append("a.entity_type = ?")
        params.append(entity_type)
    if user_id:
        where.append("a.user_id = ?")
        params.append(int(user_id))
    where_sql = ("WHERE " + " AND ".join(where)) if where else ""
    db = await get_db()
    try:
        cur = await db.execute(
            f"""SELECT a.id, a.user_id, u.username, a.action,
                       a.entity_type, a.entity_id, a.details, a.created_at
                  FROM audit_log a
                  LEFT JOIN users u ON u.id = a.user_id
                  {where_sql}
                  ORDER BY a.id DESC
                  LIMIT ? OFFSET ?""",
            (*params, limit, offset),
        )
        rows = [dict(r) for r in await cur.fetchall()]
        cur = await db.execute(f"SELECT COUNT(*) AS c FROM audit_log a {where_sql}", params)
        total = (await cur.fetchone())["c"]
    finally:
        await db.close()
    return {"total": total, "limit": limit, "offset": offset, "items": rows}


@app.get("/api/audit/export")
async def api_audit_export(
    request: Request,
    format: str = "csv",
    action: str = "",
    entity_type: str = "",
    user_id: int = 0,
    since: str = "",
    until: str = "",
):
    """Export audit_log as CSV (UTF-8 BOM), XLSX (openpyxl), or PDF (reportlab)
    (admin only).

    Filters mirror /api/audit: action (LIKE), entity_type (LIKE), user_id
    (exact), and an optional created_at window (since/until, ISO date).
    The XLSX path uses openpyxl with frozen header + column widths.
    The CSV path emits a UTF-8 BOM so Excel renders Cyrillic correctly.
    The PDF path uses ReportLab with a TTF font (Arial Unicode / Helvetica)
    so Cyrillic (Сбер, ВТБ, Альфа-Банк, Т-Банк) renders without mojibake.
    """
    require_admin(request)
    fmt = (format or "csv").lower()
    if fmt not in ("csv", "xlsx", "pdf"):
        return JSONResponse({"error": "format must be csv|xlsx|pdf"}, status_code=400)

    where, params = [], []
    if action:
        where.append("a.action LIKE ?"); params.append(f"%{action}%")
    if entity_type:
        where.append("a.entity_type = ?"); params.append(entity_type)
    if user_id:
        where.append("a.user_id = ?"); params.append(int(user_id))
    if since:
        where.append("a.created_at >= ?"); params.append(since)
    if until:
        where.append("a.created_at <= ?"); params.append(until)
    where_sql = ("WHERE " + " AND ".join(where)) if where else ""

    db = await get_db()
    try:
        cur = await db.execute(
            f"""SELECT a.id, a.created_at, u.username, a.user_id,
                       a.action, a.entity_type, a.entity_id, a.details
                  FROM audit_log a
                  LEFT JOIN users u ON u.id = a.user_id
                  {where_sql}
                  ORDER BY a.id ASC""",
            params,
        )
        rows = [dict(r) for r in await cur.fetchall()]
    finally:
        await db.close()

    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    if fmt == "csv":
        import csv as _csv
        import io as _io
        buf = _io.StringIO()
        # UTF-8 BOM so Excel recognises Cyrillic.
        buf.write("\ufeff")
        writer = _csv.writer(buf, delimiter=",", quoting=_csv.QUOTE_MINIMAL)
        writer.writerow(["id", "created_at", "username", "user_id", "action", "entity_type", "entity_id", "details"])
        for r in rows:
            writer.writerow([
                r.get("id"), r.get("created_at"),
                r.get("username") or "", r.get("user_id") or "",
                r.get("action") or "", r.get("entity_type") or "",
                r.get("entity_id") if r.get("entity_id") is not None else "",
                r.get("details") or "",
            ])
        from fastapi.responses import Response as _Response
        return _Response(
            content=buf.getvalue().encode("utf-8"),
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="audit_log_{ts}.csv"',
            },
        )

    if fmt == "pdf":
        return _render_audit_pdf(
            rows, ts,
            action=action, entity_type=entity_type, user_id=user_id,
            since=since, until=until,
        )

    # XLSX path
    import io as _io
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    wb = Workbook()
    ws = wb.active
    ws.title = "audit_log"
    headers = ["id", "created_at", "username", "user_id", "action", "entity_type", "entity_id", "details"]
    ws.append(headers)
    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill("solid", fgColor="2A2A33")
    for col_idx, h in enumerate(headers, start=1):
        cell = ws.cell(row=1, column=col_idx)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="left", vertical="center")
    for r in rows:
        ws.append([
            r.get("id"), r.get("created_at"),
            r.get("username") or "", r.get("user_id") or "",
            r.get("action") or "", r.get("entity_type") or "",
            r.get("entity_id") if r.get("entity_id") is not None else "",
            r.get("details") or "",
        ])
    # Column widths
    widths = {1: 6, 2: 22, 3: 14, 4: 8, 5: 28, 6: 14, 7: 10, 8: 80}
    for col_idx, w in widths.items():
        ws.column_dimensions[ws.cell(row=1, column=col_idx).column_letter].width = w
    ws.freeze_panes = "A2"

    buf = _io.BytesIO()
    wb.save(buf)
    if fmt == "xlsx":
        from fastapi.responses import Response as _Response
        return _Response(
            content=buf.getvalue(),
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={
                "Content-Disposition": f'attachment; filename="audit_log_{ts}.xlsx"',
            },
        )


# ============ Audit-trail (admin only, Slide 8 #14) ============


def _render_audit_pdf(rows: list, ts: str, *,
                      action: str, entity_type: str, user_id: int,
                      since: str, until: str):
    """Render audit_log rows as a Cyrillic-safe PDF (admin only).

    ReportLab with a TTF (Arial Unicode.ttf on macOS, DejaVu Sans elsewhere)
    so bank names like Сбер / ВТБ / Альфа-Банк / Т-Банк render without
    mojibake. Long "details" cells are wrapped via Paragraph so the 80+ char
    JSON stays readable on a landscape A4 page.
    """
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib import colors
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.platypus import (
        SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle,
    )

    # Pick a TTF that has Cyrillic. Arial Unicode.ttf ships with macOS and
    # covers virtually all of Unicode; DejaVuSans is a deterministic
    # fallback when the Mac bundle isn't available (e.g. Docker/Linux).
    TTF_CANDIDATES = (
        "/Library/Fonts/Arial Unicode.ttf",
        "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/dejavu/DejaVuSans.ttf",
    )
    ttf_path = next((p for p in TTF_CANDIDATES if Path(p).exists()), None)
    if not ttf_path:
        from fastapi.responses import JSONResponse as _JSONResponse
        return _JSONResponse(
            {"error": "PDF export requires a TTF font with Cyrillic glyphs "
                      "(Arial Unicode.ttf or DejaVuSans.ttf)"},
            status_code=500,
        )
    FONT_NAME = "CyrillicAuditFont"
    FONT_BOLD = "CyrillicAuditFont-Bold"
    try:
        pdfmetrics.registerFont(TTFont(FONT_NAME, ttf_path))
        # Re-register the same TTF under a bold alias so the heading style
        # has visibly bolder weight without a second font file.
        pdfmetrics.registerFont(TTFont(FONT_BOLD, ttf_path))
        pdfmetrics.registerFontFamily(
            FONT_NAME, normal=FONT_NAME, bold=FONT_BOLD,
            italic=FONT_NAME, boldItalic=FONT_BOLD,
        )
    except Exception as exc:
        from fastapi.responses import JSONResponse as _JSONResponse
        return _JSONResponse(
            {"error": f"Failed to register TTF font '{ttf_path}': {exc}"},
            status_code=500,
        )

    import io as _io
    buf = _io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=landscape(A4),
        leftMargin=12 * mm, rightMargin=12 * mm,
        topMargin=14 * mm, bottomMargin=14 * mm,
        title="Audit Log Export",
        author="Marketing Radar",
    )

    styles = getSampleStyleSheet()
    base = styles["BodyText"]
    title_style = ParagraphStyle(
        "TitleAudit", parent=styles["Heading1"],
        fontName=FONT_BOLD, fontSize=16, spaceAfter=4,
    )
    meta_style = ParagraphStyle(
        "MetaAudit", parent=base,
        fontName=FONT_NAME, fontSize=8,
        textColor=colors.HexColor("#4a4a55"),
    )
    cell_style = ParagraphStyle(
        "CellAudit", parent=base,
        fontName=FONT_NAME, fontSize=7, leading=8.5,
        wordWrap="CJK",
    )
    header_style = ParagraphStyle(
        "HeaderAudit", parent=base,
        fontName=FONT_BOLD, fontSize=8, leading=9.5,
        textColor=colors.white,
    )
    action_style = ParagraphStyle(
        "ActionAudit", parent=cell_style, fontName=FONT_BOLD,
    )

    flow = []
    filter_desc = []
    if action:
        filter_desc.append(f'action ~ "{action}"')
    if entity_type:
        filter_desc.append(f'entity_type = "{entity_type}"')
    if user_id:
        filter_desc.append(f"user_id = {user_id}")
    if since:
        filter_desc.append(f"since ≥ {since}")
    if until:
        filter_desc.append(f"until ≤ {until}")
    filters_str = "; ".join(filter_desc) if filter_desc else "(без фильтров)"

    flow.append(Paragraph("Журнал аудита — Marketing Radar", title_style))
    flow.append(Paragraph(
        f"Сгенерировано: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} · "
        f"Строк: <b>{len(rows)}</b> · "
        f"Фильтры: {filters_str}", meta_style))
    flow.append(Spacer(1, 6))

    if not rows:
        flow.append(Paragraph(
            "Нет строк, удовлетворяющих фильтрам.", cell_style))
    else:
        headers = ["id", "created_at", "username", "user_id",
                   "action", "entity_type", "entity_id", "details"]
        header_row = [Paragraph(h, header_style) for h in headers]
        data_rows = [header_row]
        for r in rows:
            details = r.get("details") or ""
            if len(details) > 240:
                details = details[:237].rstrip() + "..."
            action_text = (r.get("action") or "").split(".")[-1]
            data_rows.append([
                Paragraph(str(r.get("id") or ""), cell_style),
                Paragraph(str(r.get("created_at") or ""), cell_style),
                Paragraph(r.get("username") or "", cell_style),
                Paragraph(str(r.get("user_id") or ""), cell_style),
                Paragraph(action_text, action_style),
                Paragraph(r.get("entity_type") or "", cell_style),
                Paragraph(
                    str(r.get("entity_id") if r.get("entity_id") is not None else ""),
                    cell_style,
                ),
                Paragraph(details, cell_style),
            ])
        col_widths = [
            12 * mm, 28 * mm, 22 * mm, 14 * mm,
            42 * mm, 28 * mm, 18 * mm, 88 * mm,
        ]
        table = Table(data_rows, colWidths=col_widths, repeatRows=1)
        table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#2a2a33")),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("BOTTOMPADDING", (0, 0), (-1, 0), 5),
            ("TOPPADDING", (0, 0), (-1, 0), 5),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1),
             [colors.white, colors.HexColor("#f5f5f8")]),
            ("LINEBELOW", (0, 0), (-1, 0), 0.5, colors.HexColor("#1f1f29")),
            ("LEFTPADDING", (0, 0), (-1, -1), 3),
            ("RIGHTPADDING", (0, 0), (-1, -1), 3),
        ]))
        flow.append(table)

    doc.build(flow)
    from fastapi.responses import Response as _Response
    return _Response(
        content=buf.getvalue(),
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="audit_log_{ts}.pdf"',
        },
    )



async def api_audit_distinct(request: Request):
    """Return distinct action / entity_type / username values (admin only).

    Powers the filter dropdowns on /audit so admins can pivot without
    hand-writing SQL.
    """
    require_admin(request)
    db = await get_db()
    try:
        cur = await db.execute(
            """SELECT DISTINCT a.action, a.entity_type, u.username, a.user_id
                     FROM audit_log a LEFT JOIN users u ON u.id = a.user_id
                     ORDER BY a.action, a.entity_type, u.username"""
        )
        rows = [dict(r) for r in await cur.fetchall()]
    finally:
        await db.close()
    return {
        "actions": sorted({r["action"] for r in rows if r["action"]}),
        "entity_types": sorted({r["entity_type"] for r in rows if r["entity_type"]}),
        "users": sorted(
            {r["username"]: r["user_id"] for r in rows if r["username"]}.items()
        ),
    }


@app.post("/api/feedback")
async def api_feedback(request: Request):
    """Record a 1–5 owner/user score for an action or recommendation."""
    user = require_auth(request)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "JSON body required"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "JSON object required"}, status_code=400)
    from app.services.feedback_groom import record_feedback
    try:
        result = await anyio.to_thread.run_sync(
            lambda: record_feedback(
                action_id=body.get("action_id"),
                action_type=body.get("action_type"),
                score=body.get("score"),
                comment=body.get("comment"),
                user_id=user["user_id"],
                metadata=body.get("metadata"),
            )
        )
    except (TypeError, ValueError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return result


@app.get("/api/feedback/summary")
async def api_feedback_summary(request: Request, action_type: str = None, days: int = 90):
    """Aggregate feedback for the dashboard and weekly review."""
    require_auth(request)
    from app.services.feedback_groom import feedback_summary
    try:
        return await anyio.to_thread.run_sync(
            lambda: feedback_summary(action_type=action_type, days=days)
        )
    except (TypeError, ValueError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)


@app.get("/feedback", response_class=HTMLResponse)
async def feedback_page(request: Request):
    """Feedback log summary page."""
    user = get_session_user(request)
    if not user:
        return RedirectResponse(url="/login")
    return templates.TemplateResponse(
        "feedback.html",
        {
            "request": request,
            "user": user,
            "roles": ROLES,
            "app_name": APP_NAME,
            "app_version": APP_VERSION,
        },
    )


# ============ Scripts API ============

@app.get("/api/scripts")
async def get_scripts(request: Request):
    """Get scripts (Phase 2: drafts workflow — all roles can list)."""
    user = require_auth(request)

    db = await get_db()
    try:
        cursor = await db.execute(
            """SELECT s.*, u1.full_name as creator_name, u2.full_name as approver_name
               FROM scripts s
               LEFT JOIN users u1 ON s.created_by = u1.id
               LEFT JOIN users u2 ON s.approved_by = u2.id
               ORDER BY s.updated_at DESC"""
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]
    finally:
        await db.close()


@app.post("/api/scripts")
async def create_script(request: Request):
    """Create a new draft script (admin/product only — Phase 2 RBAC)."""
    user = require_auth(request)
    if user.get("role") not in ("admin", "product"):
        return JSONResponse(
            {"error": "Создавать скрипты могут только admin/product"},
            status_code=403,
        )

    data = await request.json()
    title = (data.get("title") or "").strip()
    content = (data.get("content") or "").strip()
    trigger_event = (data.get("trigger_event") or "").strip() or None

    if not title or not content:
        return JSONResponse(
            {"error": "title и content обязательны"}, status_code=400
        )
    if len(title) > 200 or len(content) > 20000:
        return JSONResponse(
            {"error": "title ≤ 200 chars, content ≤ 20000 chars"}, status_code=400
        )

    db = await get_db()
    try:
        cursor = await db.execute(
            """INSERT INTO scripts (title, content, version, status, created_by, trigger_event, updated_at)
               VALUES (?, ?, 1, 'draft', ?, ?, CURRENT_TIMESTAMP)""",
            (title, content, user["user_id"], trigger_event),
        )
        script_id = cursor.lastrowid
        await db.commit()
        await db.execute(
            """INSERT INTO audit_log (user_id, action, entity_type, entity_id, details)
               VALUES (?, 'script_created', 'script', ?, ?)
            """,
            (user["user_id"], script_id, json.dumps({"title": title})),
        )
        await db.commit()
        return {"status": "ok", "id": script_id, "new_status": "draft"}
    finally:
        await db.close()


@app.post("/api/scripts/{script_id}/submit")
async def submit_script_for_review(script_id: int, request: Request):
    """Move a draft -> review (creator or admin/product)."""
    user = require_auth(request)
    if user.get("role") not in ("admin", "product"):
        return JSONResponse({"error": "Только admin/product"}, status_code=403)

    db = await get_db()
    try:
        cursor = await db.execute("SELECT id, status, created_by FROM scripts WHERE id = ?", (script_id,))
        row = await cursor.fetchone()
        if not row:
            return JSONResponse({"error": "Скрипт не найден"}, status_code=404)
        if dict(row)["status"] != "draft":
            return JSONResponse(
                {"error": f"submit допустим только из статуса draft (сейчас {dict(row)['status']})"},
                status_code=409,
            )
        await db.execute(
            """UPDATE scripts SET status='review', updated_at=CURRENT_TIMESTAMP WHERE id=?""",
            (script_id,),
        )
        await db.execute(
            """INSERT INTO audit_log (user_id, action, entity_type, entity_id, details)
               VALUES (?, 'script_submitted', 'script', ?, '{}')""",
            (user["user_id"], script_id),
        )
        await db.commit()
        return {"status": "ok", "new_status": "review"}
    finally:
        await db.close()


@app.post("/api/scripts/{script_id}/approve")
async def approve_script(script_id: int, request: Request):
    """Approve a script — review/approved transition (admin/product only)."""
    user = require_auth(request)
    if user.get("role") not in ("admin", "product"):
        return JSONResponse({"error": "Только admin/product"}, status_code=403)

    data = await request.json() if (await request.body()) else {}
    note = (data.get("note") or "").strip()[:1000] or None

    db = await get_db()
    try:
        cursor = await db.execute("SELECT id, status FROM scripts WHERE id = ?", (script_id,))
        row = await cursor.fetchone()
        if not row:
            return JSONResponse({"error": "Скрипт не найден"}, status_code=404)
        cur = dict(row)["status"]
        if cur not in ("draft", "review"):
            return JSONResponse(
                {"error": f"approve из статуса {cur} недопустим"}, status_code=409
            )
        await db.execute(
            """UPDATE scripts
               SET status='approved',
                   approved_by=?,
                   approved_at=CURRENT_TIMESTAMP,
                   approval_note=?,
                   reviewed_by=?,
                   updated_at=CURRENT_TIMESTAMP
               WHERE id=?""",
            (user["user_id"], note, user["user_id"], script_id),
        )
        await db.execute(
            """INSERT INTO audit_log (user_id, action, entity_type, entity_id, details)
               VALUES (?, 'script_approved', 'script', ?, ?)""",
            (user["user_id"], script_id, json.dumps({"note": note})),
        )
        await db.commit()
        return {"status": "ok", "new_status": "approved", "approved_by": user["username"]}
    finally:
        await db.close()


@app.post("/api/scripts/{script_id}/reject")
async def reject_script(script_id: int, request: Request):
    """Reject a script — sets status back to draft with a note (admin/product only)."""
    user = require_auth(request)
    if user.get("role") not in ("admin", "product"):
        return JSONResponse({"error": "Только admin/product"}, status_code=403)

    data = await request.json() if (await request.body()) else {}
    note = (data.get("note") or "").strip()[:1000]
    if not note:
        return JSONResponse(
            {"error": "reject требует непустое поле 'note'"}, status_code=400
        )

    db = await get_db()
    try:
        cursor = await db.execute("SELECT id, status FROM scripts WHERE id = ?", (script_id,))
        row = await cursor.fetchone()
        if not row:
            return JSONResponse({"error": "Скрипт не найден"}, status_code=404)
        cur = dict(row)["status"]
        if cur not in ("draft", "review"):
            return JSONResponse(
                {"error": f"reject из статуса {cur} недопустим"}, status_code=409
            )
        await db.execute(
            """UPDATE scripts
               SET status='draft',
                   approval_note=?,
                   reviewed_by=?,
                   updated_at=CURRENT_TIMESTAMP
               WHERE id=?""",
            (note, user["user_id"], script_id),
        )
        await db.execute(
            """INSERT INTO audit_log (user_id, action, entity_type, entity_id, details)
               VALUES (?, 'script_rejected', 'script', ?, ?)""",
            (user["user_id"], script_id, json.dumps({"note": note})),
        )
        await db.commit()
        return {"status": "ok", "new_status": "draft", "rejected_by": user["username"]}
    finally:
        await db.close()


@app.post("/api/scripts/{script_id}/publish")
async def publish_script(script_id: int, request: Request):
    """Publish an approved script (admin only)."""
    user = require_auth(request)
    if user.get("role") != "admin":
        return JSONResponse({"error": "publish только для admin"}, status_code=403)

    db = await get_db()
    try:
        cursor = await db.execute("SELECT id, status FROM scripts WHERE id = ?", (script_id,))
        row = await cursor.fetchone()
        if not row:
            return JSONResponse({"error": "Скрипт не найден"}, status_code=404)
        if dict(row)["status"] != "approved":
            return JSONResponse(
                {"error": "publish только из статуса approved"}, status_code=409
            )
        await db.execute(
            """UPDATE scripts SET status='published', updated_at=CURRENT_TIMESTAMP WHERE id=?""",
            (script_id,),
        )
        await db.execute(
            """INSERT INTO audit_log (user_id, action, entity_type, entity_id, details)
               VALUES (?, 'script_published', 'script', ?, '{}')""",
            (user["user_id"], script_id),
        )
        await db.commit()
        return {"status": "ok", "new_status": "published"}
    finally:
        await db.close()


@app.get("/lite-ab", response_class=HTMLResponse)
async def lite_ab_page(request: Request):
    """Lite A/B playground — side-by-side compliance scoring (Phase 5)."""
    user = require_auth(request)
    return templates.TemplateResponse(
        "lite_ab.html",
        {
            "request": request,
            "app_name": APP_NAME,
            "app_version": APP_VERSION,
            "user": user,
            "current_user": user,
            "roles": ROLES,
        },
    )


def _keyword_score(level: str, flag_count: int, rule_count: int) -> float:
    """Map a compliance result to a 0..1 keyword-compliance score.

    - level=ok → 1.0
    - level=warn → 0.6 - 0.05*flag_count (clamped 0..1)
    - level=block → max(0.0, 0.3 - 0.1*flag_count)
    - level=error → 0.0
    Falls back to 0.0 if rule_count==0.
    """
    if not rule_count:
        return 0.0
    if level == "ok":
        return 1.0
    if level == "warn":
        return max(0.0, min(1.0, 0.6 - 0.05 * flag_count))
    if level == "block":
        return max(0.0, 0.3 - 0.1 * flag_count)
    return 0.0


def _score_compliance_result(result: dict) -> dict:
    """Pick just the score-relevant fields out of a compliance_check result."""
    flags = result.get("flags") or []
    return {
        "level": result.get("level"),
        "flag_count": len(flags),
        "categories": result.get("categories") or {},
        "suggestions": result.get("suggestions") or [],
        "score": _keyword_score(
            result.get("level", "error"),
            len(flags),
            result.get("rule_count", 0),
        ),
    }


@app.post("/api/lite-ab/simulate")
async def lite_ab_simulate(request: Request):
    """Run a side-by-side compliance simulation (Phase 5).

    Body: { name, hypothesis, bank, category, strategy_a: {text, ...},
            strategy_b: {text, ...}, notes }.
    Persists a row to lite_ab_simulations and returns both scored sides.
    """
    from app.services.compliance_check import check_text
    user = require_auth(request)
    if user.get("role") not in ("admin", "product", "marketing"):
        return JSONResponse({"error": "Только admin/product/marketing"}, status_code=403)

    data = await request.json()
    name = (data.get("name") or "").strip()
    hypothesis = (data.get("hypothesis") or "").strip() or None
    bank = (data.get("bank") or "").strip() or None
    category = (data.get("category") or "").strip() or None
    text_a = (data.get("strategy_a") or {}).get("text") or ""
    text_b = (data.get("strategy_b") or {}).get("text") or ""
    notes = (data.get("notes") or "").strip() or None

    if not name or not text_a or not text_b:
        return JSONResponse(
            {"error": "name, strategy_a.text, strategy_b.text обязательны"},
            status_code=400,
        )
    if len(text_a) > 100000 or len(text_b) > 100000:
        return JSONResponse({"error": "strategy text ≤ 100000 chars"}, status_code=400)

    try:
        res_a = check_text(text_a)
        res_b = check_text(text_b)
    except Exception as e:
        return JSONResponse(
            {"error": f"compliance check failed: {e}"}, status_code=400
        )

    score_a = _score_compliance_result(res_a)
    score_b = _score_compliance_result(res_b)
    if score_a["score"] > score_b["score"]:
        winner = "a"
    elif score_b["score"] > score_a["score"]:
        winner = "b"
    else:
        winner = "tie"

    db = await get_db()
    try:
        cur = await db.execute(
            """INSERT INTO lite_ab_simulations
               (name, hypothesis, bank, category, strategy_a, strategy_b,
                compliance_a, compliance_b, keyword_score_a, keyword_score_b,
                winner, created_by, notes, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)""",
            (
                name, hypothesis, bank, category,
                json.dumps({"text": text_a}, ensure_ascii=False),
                json.dumps({"text": text_b}, ensure_ascii=False),
                json.dumps(res_a, ensure_ascii=False),
                json.dumps(res_b, ensure_ascii=False),
                score_a["score"], score_b["score"],
                winner, user["user_id"], notes,
            ),
        )
        sim_id = cur.lastrowid
        await db.commit()
        await db.execute(
            """INSERT INTO audit_log (user_id, action, entity_type, entity_id, details)
               VALUES (?, 'lite_ab_simulated', 'lite_ab_simulation', ?, ?)""",
            (user["user_id"], sim_id, json.dumps({"name": name, "winner": winner})),
        )
        await db.commit()
    finally:
        await db.close()
    return {
        "id": sim_id,
        "winner": winner,
        "score_a": score_a,
        "score_b": score_b,
        "compliance_a": res_a,
        "compliance_b": res_b,
    }


@app.get("/api/lite-ab/simulations")
async def lite_ab_list(request: Request, limit: int = 50):
    """List recent Lite A/B simulations (Phase 5)."""
    user = require_auth(request)
    limit = max(1, min(int(limit), 200))
    db = await get_db()
    try:
        cur = await db.execute(
            """SELECT id, name, hypothesis, bank, category,
                      strategy_a, strategy_b, compliance_a, compliance_b,
                      keyword_score_a, keyword_score_b, winner,
                      created_by, notes, created_at, updated_at
                 FROM lite_ab_simulations
                ORDER BY id DESC LIMIT ?""",
            (limit,),
        )
        rows = [dict(r) for r in await cur.fetchall()]
    finally:
        await db.close()
    # Decode JSON columns for the UI
    for r in rows:
        for k in ("strategy_a", "strategy_b", "compliance_a", "compliance_b"):
            try:
                r[k] = json.loads(r[k]) if r[k] else None
            except Exception:
                pass
    return rows


@app.post("/api/lite-ab/{sim_id}/winner")
async def lite_ab_set_winner(sim_id: int, request: Request):
    """Override the auto-winner on a simulation (admin only)."""
    user = require_auth(request)
    if user.get("role") != "admin":
        return JSONResponse({"error": "Только admin"}, status_code=403)
    data = await request.json()
    winner = (data.get("winner") or "").strip()
    if winner not in ("a", "b", "tie", "unset"):
        return JSONResponse({"error": "winner ∈ a|b|tie|unset"}, status_code=400)
    db = await get_db()
    try:
        cur = await db.execute("SELECT id FROM lite_ab_simulations WHERE id = ?", (sim_id,))
        if not await cur.fetchone():
            return JSONResponse({"error": "Simulation не найдена"}, status_code=404)
        await db.execute(
            "UPDATE lite_ab_simulations SET winner = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (winner, sim_id),
        )
        audit_cur = await db.execute(
            """INSERT INTO audit_log (user_id, action, entity_type, entity_id, details)
               VALUES (?, 'lite_ab_winner_set', 'lite_ab_simulation', ?, ?)""",
            (user["user_id"], sim_id, json.dumps({"winner": winner})),
        )
        audit_log_id = audit_cur.lastrowid
        await db.commit()

        # Read the sim row for the push payload BEFORE the connection closes.
        sim_cur = await db.execute(
            """SELECT bank, category, hypothesis, name,
                      keyword_score_a, keyword_score_b
                 FROM lite_ab_simulations WHERE id = ?""",
            (sim_id,),
        )
        sim_row = await sim_cur.fetchone()
    finally:
        await db.close()

    # Sprint 45 #1: per-event winner-push. The dispatch is best-effort
    # AFTER the audit_log row is committed; a push failure never rolls
    # back the winner-set (the audit trail is the durable source of truth).
    item_row = _build_winner_item_row(sim_row, winner)
    push_result: dict = {"status": "skipped", "reason": "no_audit_log_id"}
    if audit_log_id is not None:
        try:
            sender = _resolve_winner_push_sender()
            push_result = telegram_notifications.dispatch(
                "lite_ab_winner", int(audit_log_id), item_row,
                transport_send=sender,
            )
        except Exception as exc:
            push_result = {
                "status": "error",
                "error": f"{type(exc).__name__}: {exc}"[:200],
            }
    return {"status": "ok", "winner": winner, "push": push_result}


@app.get("/effectiveness", response_class=HTMLResponse)
async def effectiveness_page(request: Request):
    """Effectiveness dashboard — compliance / win-back / ack-rate (Phase 4)."""
    user = require_auth(request)
    return templates.TemplateResponse(
        "effectiveness.html",
        {
            "request": request,
            "app_name": APP_NAME,
            "app_version": APP_VERSION,
            "user": user,
            "current_user": user,
            "roles": ROLES,
        },
    )


@app.get("/api/effectiveness")
async def api_effectiveness(request: Request):
    """Aggregate effectiveness KPIs (Phase 4).

    Three widgets:
    1. compliance_top — top-10 most-triggered compliance flags in the last 30d
       (derived from audit_log action=compliance_checked entries).
    2. winback_outcomes — counts by status (proposed/accepted/rejected/done)
       plus win-back rate = (accepted+done)/total.
    3. alerts_ack_rate_7d — alerts created in last 7 days with their
       acknowledged ratio. Includes unacked count and median ack latency.

    Pure SELECTs against existing tables — no schema changes.
    """
    require_auth(request)
    db = await get_db()
    out: dict = {}
    try:
        # ---- 1. Compliance top-10 (last 30d) ----
        cur = await db.execute(
            """SELECT details
                 FROM audit_log
                WHERE action = 'compliance_checked'
                  AND created_at >= datetime('now', '-30 days')
                ORDER BY id DESC
                LIMIT 500"""
        )
        details_rows = [dict(r)["details"] or "" for r in await cur.fetchall()]
        import json as _json
        from collections import Counter
        flag_counter: Counter = Counter()
        level_counter: Counter = Counter()
        for d in details_rows:
            try:
                obj = _json.loads(d)
            except Exception:
                continue
            level = obj.get("level")
            if level:
                level_counter[level] += 1
            for flag in obj.get("flags") or []:
                # flag shape: {category, pattern} or string
                if isinstance(flag, dict):
                    key = flag.get("category") or "unknown"
                else:
                    key = "pattern"
                flag_counter[key] += 1
        out["compliance_top"] = [
            {"category": cat, "count": cnt}
            for cat, cnt in flag_counter.most_common(10)
        ]
        out["compliance_levels"] = dict(level_counter)
        out["compliance_total_checks"] = len(details_rows)

        # ---- 2. Win-back outcomes ----
        cur = await db.execute(
            """SELECT status, COUNT(*) AS c
                 FROM win_back_actions
                GROUP BY status"""
        )
        wb_rows = [dict(r) for r in await cur.fetchall()]
        wb_counts = {r["status"]: r["c"] for r in wb_rows}
        wb_total = sum(wb_counts.values())
        wb_won = wb_counts.get("accepted", 0) + wb_counts.get("done", 0)
        out["winback_outcomes"] = {
            "total": wb_total,
            "by_status": wb_counts,
            "winback_rate": round(wb_won / wb_total, 3) if wb_total else 0.0,
        }
        # Top-5 recent win-back actions with bank + product for context.
        cur = await db.execute(
            """SELECT w.id, w.action_type, w.status, w.action_date,
                       p.competitor_bank, p.product_type, p.product_name
                  FROM win_back_actions w
                  LEFT JOIN promo_campaigns p ON p.id = w.campaign_id
                 ORDER BY w.id DESC
                 LIMIT 5"""
        )
        out["winback_recent"] = [dict(r) for r in await cur.fetchall()]

        # ---- 3. Alerts ack rate (last 7d) ----
        cur = await db.execute(
            """SELECT COUNT(*) AS c,
                       SUM(CASE WHEN acknowledged=1 THEN 1 ELSE 0 END) AS ack_c
                 FROM alerts
                WHERE created_at >= datetime('now', '-7 days')"""
        )
        r = dict(await cur.fetchone())
        total_7d = r["c"] or 0
        ack_7d = r["ack_c"] or 0
        cur = await db.execute(
            """SELECT COUNT(*) AS c
                 FROM alerts
                WHERE created_at >= datetime('now', '-7 days')
                  AND acknowledged = 0"""
        )
        unack_7d = (await cur.fetchone())["c"] or 0
        out["alerts_ack_7d"] = {
            "total": total_7d,
            "acknowledged": ack_7d,
            "unacknowledged": unack_7d,
            "ack_rate": round(ack_7d / total_7d, 3) if total_7d else 0.0,
        }
        # Severity breakdown for 7d alerts
        cur = await db.execute(
            """SELECT severity,
                       COUNT(*) AS c,
                       SUM(CASE WHEN acknowledged=1 THEN 1 ELSE 0 END) AS ack_c
                 FROM alerts
                WHERE created_at >= datetime('now', '-7 days')
                GROUP BY severity"""
        )
        sev = []
        for row in await cur.fetchall():
            d = dict(row)
            d["ack_rate"] = round(d["ack_c"] / d["c"], 3) if d["c"] else 0.0
            sev.append(d)
        out["alerts_ack_7d"]["by_severity"] = sev
    finally:
        await db.close()
    return out


@app.get("/scripts", response_class=HTMLResponse)
async def scripts_page(request: Request):
    """Drafts workflow UI (Phase 2)."""
    user = require_auth(request)
    return templates.TemplateResponse(
        "scripts.html",
        {
            "request": request,
            "app_name": APP_NAME,
            "app_version": APP_VERSION,
            "user": user,
            "current_user": user,
            "roles": ROLES,
        },
    )


# ============ Users API (Admin only) ============

@app.get("/api/users")
async def get_users(request: Request):
    """Get all users (admin only)."""
    user = require_admin(request)
    
    db = await get_db()
    try:
        cursor = await db.execute(
            "SELECT id, username, role, full_name, created_at FROM users ORDER BY created_at"
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]
    finally:
        await db.close()


@app.post("/api/users")
async def create_user(request: Request):
    """Create user (admin only)."""
    user = require_admin(request)
    
    data = await request.json()
    username = data.get("username", "").strip()
    password = data.get("password", "").encode()
    role = data.get("role")
    full_name = data.get("full_name", "").strip()
    
    if not all([username, password, role, full_name]):
        return JSONResponse({"error": "Все поля обязательны"}, status_code=400)
    
    if role not in ROLES:
        return JSONResponse({"error": "Неверная роль"}, status_code=400)
    
    password_hash = bcrypt.hashpw(password, bcrypt.gensalt()).decode()
    
    db = await get_db()
    try:
        try:
            await db.execute(
                "INSERT INTO users (username, password_hash, role, full_name) VALUES (?, ?, ?, ?)",
                (username, password_hash, role, full_name)
            )
            await db.commit()
            return {"status": "ok"}
        except Exception as e:
            if "UNIQUE" in str(e):
                return JSONResponse({"error": "Пользователь уже существует"}, status_code=409)
            raise
    finally:
        await db.close()


# ============ Bank Monitor (Sprint 2.5a) ============

from app.monitor import run_daily_cycle, get_digest  # noqa: E402


@app.get("/api/digest/{date}")
async def api_digest(date: str, request: Request):
    """Read the daily digest for `date` (YYYY-MM-DD). Admin only."""
    require_admin(request)
    # Reject obvious garbage.
    try:
        from datetime import datetime as _dt
        _dt.strptime(date, "%Y-%m-%d")
    except ValueError:
        return JSONResponse({"error": "invalid date, expected YYYY-MM-DD"}, status_code=400)
    return get_digest(date)


# ============ Macro & Regulatory (Sprint 2.9 Phase 3) ============

@app.get("/api/macro/rate")
async def api_macro_rate(request: Request):
    """Latest CBR key rate + USD/EUR FX (Sprint 2.9 — feature #8)."""
    user = require_auth(request)
    db = await get_db()
    try:
        cursor = await db.execute(
            """SELECT key, value, observed_at, source, updated_at
               FROM macro_indicators
               WHERE key IN ('cbr_key_rate','cbr_usd','cbr_eur')
               ORDER BY key ASC"""
        )
        rows = await cursor.fetchall()
        out = {}
        for r in rows:
            d = dict(r)
            out[d["key"]] = d
        return out
    finally:
        await db.close()


@app.post("/api/macro/refresh")
async def api_macro_refresh(request: Request):
    """Force-refresh macro indicators + regulatory RSS (admin only)."""
    require_admin(request)
    from .services.cbr_parser import fetch_and_store_all
    from .services.regulatory_rss import fetch_and_store_all as fetch_reg
    macro_result = fetch_and_store_all()
    reg_result = fetch_reg(limit=20)
    return {
        "macro": macro_result,
        "regulatory": reg_result,
        "refreshed_at": __import__("datetime").datetime.now().isoformat(timespec="seconds"),
    }


@app.get("/api/regulatory/feed")
async def api_regulatory_feed(request: Request, agency: str = None, limit: int = 30):
    """Recent regulatory publications from CBR + ФАС (Sprint 2.9 — feature #7)."""
    user = require_auth(request)
    db = await get_db()
    try:
        if agency:
            cursor = await db.execute(
                """SELECT id, agency, title, url, published_at, summary, source_feed, fetched_at
                   FROM regulatory_publications
                   WHERE agency = ?
                   ORDER BY published_at DESC, id DESC
                   LIMIT ?""",
                (agency, limit),
            )
        else:
            cursor = await db.execute(
                """SELECT id, agency, title, url, published_at, summary, source_feed, fetched_at
                   FROM regulatory_publications
                   ORDER BY published_at DESC, id DESC
                   LIMIT ?""",
                (limit,),
            )
        rows = await cursor.fetchall()
        items = []
        for r in rows:
            d = dict(r)
            # Strip HTML from summary for the API response
            if d.get("summary"):
                d["summary"] = re.sub(r"<[^>]+>", " ", d["summary"])[:500]
            items.append(d)
        return {"items": items, "total": len(items), "limit": limit, "agency": agency}
    finally:
        await db.close()


@app.get("/regulatory", response_class=HTMLResponse)
async def regulatory_page(request: Request):
    """Regulatory publications feed page (Sprint 2.9 — feature #7)."""
    user = get_session_user(request)
    if not user:
        return RedirectResponse(url="/login")
    return templates.TemplateResponse(
        "regulatory.html",
        {
            "request": request,
            "user": user,
            "roles": ROLES,
            "app_name": APP_NAME,
            "app_version": APP_VERSION,
        },
    )


@app.post("/api/monitor/run")
async def api_monitor_run(request: Request):
    """Force a monitor cycle. Body or query: `date=YYYY-MM-DD`, `force_rescrape=true|false`.
    Admin only. Designed for cron-driven tasks (Sprint 2.5b wires Telegram),
    debugging, and the first-run baseline.
    """
    require_admin(request)
    body = {}
    try:
        body = await request.json()
    except Exception:
        body = {}
    # Allow ?date=… in query string as a convenience.
    qs = request.query_params
    date = body.get("date") or qs.get("date")
    if not date:
        date = __import__("datetime").datetime.now().strftime("%Y-%m-%d")
    force = bool(body.get("force_rescrape", False) or
                 qs.get("force_rescrape", "").lower() in ("1", "true", "yes"))
    try:
        from datetime import datetime as _dt
        _dt.strptime(date, "%Y-%m-%d")
    except ValueError:
        return JSONResponse({"error": "invalid date, expected YYYY-MM-DD"}, status_code=400)
    return run_daily_cycle(date, force_rescrape=force)


# ============ Health ============

@app.get("/api/health")
async def health():
    """Health check."""
    return {"status": "ok", "app": APP_NAME, "version": APP_VERSION}


# ============ Macro & Regulatory (Sprint 2.9 — Phase 3) ============

@app.get("/api/macro/rates")
async def get_macro_rates(request: Request,
                          codes: str = None,
                          limit: int = 12):
    """Свежие курсы валют ЦБ РФ (Phase 3: «Курсы ЦБ» плашка).

    Query params:
      - codes: comma-separated list like "USD,EUR,GBP" — если пусто, берём
        топ-12 по важности (USD, EUR, GBP, CNY, JPY, CHF, ...).
      - limit: max items (1..50, default 12).
    Sync sqlite3 call wrapped in to_thread (ЦБ таблица редкая, ok для v1).
    """
    from app.services.cbr_parser import get_cached_rates, DEFAULT_PANEL_CODES
    user = require_auth(request)
    import anyio
    limit = max(1, min(int(limit), 50))

    if codes:
        wanted = {c.strip().upper() for c in codes.split(",") if c.strip()}
    else:
        wanted = set(DEFAULT_PANEL_CODES[:limit])

    rows = await anyio.to_thread.run_sync(
        lambda: get_cached_rates(_resolve_macro_date(), wanted)
    )
    return {
        "date": _resolve_macro_date(),
        "items": rows,
        "total": len(rows),
    }


def _resolve_macro_date() -> str:
    """Pick the most recent date that has data in cbr_currency_rates.
    Returns '' if the table is empty (so caller can show an empty state)."""
    conn = sqlite3.connect(str(BASE_DIR / "data" / "marketing_radar.db"))
    cur = conn.cursor()
    cur.execute("SELECT MAX(date) FROM cbr_currency_rates")
    row = cur.fetchone()
    conn.close()
    return row[0] if row and row[0] else ""


# Note: /api/regulatory/feed is defined EARLIER in this file (at the
# original Phase 3 macro/regulatory section). The duplicate definition
# below was a mid-edit artifact and is now removed; the earlier
# definition wins.


# ============ Settings (Phase 5: delivered as bug-fix) ============
#
# Phase 5 originally planned an admin settings UI to write the Radar's
# Telegram bot token into data/settings.json. Phase 6 (telegram_credentials
# .py) reads from there but Phase 5 itself was never shipped: there was
# no /api/settings route, no settings.html template, no data/settings.json
# file, and the sidebar had no link. Owners who tried to add the key
# through the UI had no form to do so, so the "row disappeared" — it
# never existed in the first place.
#
# This block delivers the originally-planned Phase 5 surface:
#   - GET  /api/settings    (admin-only, masked values on read)
#   - POST /api/settings    (admin-only, allowlist + validation)
#   - GET  /settings        (admin-only HTML page)
#
# The Radar's bot token is stored ONLY in data/settings.json under key
# `telegram_radar_bot_token`. This is COMPLETELY SEPARATE from Ouroboros's
# telegram-bridge skill (which lives in ~/Ouroboros/data/state/skills/
# telegram-bridge/settings.json). The two systems never share a key path.

from app.services.telegram_credentials import (
    SETTINGS_PATH as _TG_SETTINGS_PATH,
    SETTINGS_KEY as _TG_SETTINGS_KEY,
    read_token as _read_radar_token,
    redact_token as _redact_token,
    record_token_rotation,
)
from app.services.telegram_runtime import (
    LIVE_PUSH_SETTINGS_KEY as _TG_LIVE_PUSH_KEY,
    parse_bool as _parse_bool,
)


# Allowlist of settings keys accepted via /api/settings and exposed on
# GET. Add new keys here as Radar features need them.
SETTINGS_KEY_ALLOWLIST = {
    _TG_SETTINGS_KEY: (
        "Telegram bot token for the Radar bot. Env var "
        "TELEGRAM_RADAR_BOT_TOKEN takes precedence over this file value. "
        "Distinct from Ouroboros telegram-bridge."
    ),
    _TG_LIVE_PUSH_KEY: (
        "Owner switch for real daily-chain Telegram delivery. False keeps "
        "the notification step in truthful simulated mode; true requires "
        "a configured Radar bot token."
    ),
}
SENSITIVE_SETTINGS_KEYS = {_TG_SETTINGS_KEY}


def _read_settings_file() -> dict:
    """Read data/settings.json. Returns {} if absent or invalid JSON."""
    if not _TG_SETTINGS_PATH.exists():
        return {}
    try:
        with open(_TG_SETTINGS_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _atomic_write_settings(data: dict) -> None:
    """Atomic write to data/settings.json. Creates parent dir if missing.

    Uses temp + os.replace for crash-safety; readable permissions
    preserved so Radar's own worker can re-read on next start.
    """
    import os  # local import keeps the top-level import set tight
    _TG_SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = _TG_SETTINGS_PATH.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2, sort_keys=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, _TG_SETTINGS_PATH)


def _is_masked(value) -> bool:
    """True if the value is the redact sentinel (treat as 'keep existing')."""
    return isinstance(value, str) and value.strip() == _redact_token("x")


@app.get("/api/settings")
async def get_settings(request: Request):
    """Return settings. Sensitive values (tokens) are masked on read.

    Admin-only. Returns the allowlist keys + their masked values + a
    per-key description. Also returns the on-disk path and whether the
    file already exists so the UI can render an honest state.
    """
    require_admin(request)
    raw = _read_settings_file()
    masked = {}
    for key in SETTINGS_KEY_ALLOWLIST:
        val = raw.get(key, False if key == _TG_LIVE_PUSH_KEY else "")
        if key in SENSITIVE_SETTINGS_KEYS:
            masked[key] = _redact_token(val) if isinstance(val, str) and val.strip() else ""
        elif key == _TG_LIVE_PUSH_KEY:
            masked[key] = _parse_bool(val, default=False)
        else:
            masked[key] = val
    return {
        "settings": masked,
        "allowlist": list(SETTINGS_KEY_ALLOWLIST.keys()),
        "descriptions": SETTINGS_KEY_ALLOWLIST,
        "settings_path": str(_TG_SETTINGS_PATH),
        "settings_exists": _TG_SETTINGS_PATH.exists(),
    }


@app.post("/api/settings")
async def post_settings(request: Request):
    """Persist a subset of settings. Admin-only.

    Body shape: {"<key>": "<new_value>" | "***redacted***" | ""}.
    - new_value: replaces the existing value (after validation).
    - "***redacted***": keeps the existing value (no-op if absent).
    - "" / null: clears the key from the file.

    Values that are not in SETTINGS_KEY_ALLOWLIST are rejected, not
    silently dropped, so a future owner adding the wrong field name
    gets a clear error instead of a quietly-missing row.
    """
    import os
    user = require_admin(request)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "JSON body required"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "JSON object required"}, status_code=400)

    existing = _read_settings_file()
    accepted: list[dict] = []
    rejected: list[dict] = []

    env_token_present = bool(os.environ.get("TELEGRAM_RADAR_BOT_TOKEN", "").strip())
    existing_token_present = bool(str(existing.get(_TG_SETTINGS_KEY) or "").strip())
    token_candidate = body.get(_TG_SETTINGS_KEY, "__unchanged__")
    if token_candidate is None or token_candidate == "":
        prospective_token_present = env_token_present
    elif _is_masked(token_candidate) or token_candidate == "__unchanged__":
        prospective_token_present = env_token_present or existing_token_present
    else:
        prospective_token_present = (
            isinstance(token_candidate, str)
            and len(token_candidate.strip()) >= 20
            and ":" in token_candidate
        )

    for key, value in body.items():
        if key not in SETTINGS_KEY_ALLOWLIST:
            rejected.append({"key": key, "reason": "not_in_allowlist"})
            continue
        if value is None or (isinstance(value, str) and value.strip() == ""):
            if key in existing:
                existing.pop(key, None)
                accepted.append({"key": key, "action": "cleared"})
            else:
                accepted.append({"key": key, "action": "noop_empty"})
            if key == _TG_SETTINGS_KEY and existing.get(_TG_LIVE_PUSH_KEY):
                existing[_TG_LIVE_PUSH_KEY] = False
                accepted.append({"key": _TG_LIVE_PUSH_KEY, "action": "disabled_with_token_clear"})
            continue
        if key in SENSITIVE_SETTINGS_KEYS and _is_masked(value):
            if key in existing:
                accepted.append({"key": key, "action": "kept"})
            else:
                rejected.append({
                    "key": key,
                    "reason": "masked_but_no_existing_value",
                })
            continue
        if key == _TG_LIVE_PUSH_KEY:
            parsed = _parse_bool(value, default=None)
            if parsed is None:
                rejected.append({"key": key, "reason": "must_be_boolean"})
                continue
            if parsed and not prospective_token_present:
                rejected.append({"key": key, "reason": "token_required_for_live_push"})
                continue
            existing[key] = bool(parsed)
            accepted.append({"key": key, "action": "updated"})
            continue
        if not isinstance(value, str):
            rejected.append({"key": key, "reason": "must_be_string"})
            continue
        if key == _TG_SETTINGS_KEY:
            v = value.strip()
            if len(v) < 20 or ":" not in v:
                rejected.append({
                    "key": key,
                    "reason": "invalid_format (expected '<id>:<secret>', 20+ chars)",
                })
                continue
            existing[key] = v
            accepted.append({"key": key, "action": "updated"})

    mutated = any(a.get("action") in ("updated", "cleared") for a in accepted)
    token_mutated = any(
        a.get("key") == _TG_SETTINGS_KEY
        and a.get("action") in ("updated", "cleared")
        for a in accepted
    )
    if mutated:
        _atomic_write_settings(existing)
    if token_mutated:
        try:
            record_token_rotation(user.get("username", "unknown"))
        except Exception:
            pass

    return {
        "ok": True,
        "accepted": accepted,
        "rejected": rejected,
        "settings_path": str(_TG_SETTINGS_PATH),
        "settings_exists": _TG_SETTINGS_PATH.exists(),
    }


@app.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request):
    """Admin-only settings UI page."""
    user = get_session_user(request)
    if not user:
        return RedirectResponse(url="/login")
    if user["role"] != "admin":
        return HTMLResponse(
            "Требуются права администратора",
            status_code=403,
        )
    return templates.TemplateResponse(
        "settings.html",
        {
            "request": request,
            "user": user,
            "roles": ROLES,
            "app_name": APP_NAME,
            "app_version": APP_VERSION,
            "settings_key": _TG_SETTINGS_KEY,
            "settings_descriptions": SETTINGS_KEY_ALLOWLIST,
        },
    )


# ============ Matrix + Compare views (Phase 1 — Web SPA gaps #1 + #2) ============
#
# Phase 1 of the 5-phase Web SPA gap closure plan:
#   - /api/matrix → bank × category grid with severity colouring
#   - /api/compare → side-by-side comparison of two banks in one category
#   - /matrix, /compare → HTML pages mirroring products.html's design
#
# Pure-function service lives in app/services/matrix_view.py; this section
# is a thin dispatcher that runs the sync SQLite helpers in anyio.to_thread.

from app.services.matrix_view import (
    build_matrix as _build_matrix_view,
    build_compare as _build_compare_view,
    build_compare_multi as _build_compare_multi_view,
    MAX_COMPARATOR_BANKS,
    MIN_COMPARATOR_BANKS,
)


@app.get("/api/matrix")
async def api_matrix(request: Request, segment: str = "", category: str = ""):
    """Bank × category matrix view (Phase 1 — Web SPA gap #1).

    Optional query params: segment (retail|smb|empty=all), category (one of
    the 9 codes; empty = all categories).

    Returns one representative product per bank/category, with SberBank first
    as the baseline column. Numeric comparison is category-aware and fail-closed:
    higher deposit/savings rates are better, lower borrowing/acquiring costs are
    better, and missing or semantically ambiguous metrics remain neutral. Legacy
    product_count, avg_rate, change_count_30d and severity fields stay available.
    """
    user = require_auth(request)
    import anyio
    from app.config import DATABASE_PATH as _DB
    try:
        result = await anyio.to_thread.run_sync(
            lambda: _build_matrix_view(
                str(_DB),
                segment=segment or None,
                category=category or None,
            )
        )
    except (OSError, sqlite3.Error) as exc:
        return JSONResponse({"error": str(exc)}, status_code=500)
    return result


@app.get("/api/compare")
async def api_compare(
    request: Request,
    bank1: str = "",
    bank2: str = "",
    category: str = "",
    segment: str = "",
    provenance: str = "",
):
    """Side-by-side comparison for two banks in one category (gap #2).

    Query params: bank1, bank2 (both required), category (required),
    segment (optional), provenance (optional, '' / 'on' / 'off').

    Backward-compat: `provenance` empty or 'off' returns the legacy shape.
    `provenance=on` returns the same shape plus per-row `provenance_chip`,
    `is_live`, `source_label`, plus a top-level `provenance` block with
    live_count / manual_count / parsed_count / source_breakdown per bank.
    No placeholders are inserted for missing rows — `our_products` /
    `competitor_products` lists stay as long as the actual DB rows allow.
    """
    user = require_auth(request)
    import anyio
    from app.config import DATABASE_PATH as _DB
    is_provenance = provenance.strip().lower() in ("on", "1", "true", "yes")
    try:
        result = await anyio.to_thread.run_sync(
            lambda: _build_compare_view(
                str(_DB),
                bank1=bank1,
                bank2=bank2,
                category=category,
                segment=segment or None,
                provenance=is_provenance,
            )
        )
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    except (OSError, sqlite3.Error) as exc:
        return JSONResponse({"error": str(exc)}, status_code=500)
    return result


@app.get("/api/comparator")
async def api_comparator(
    request: Request,
    banks: str = "",
    category: str = "",
    segment: str = "",
    provenance: str = "",
):
    """Side-by-side comparison for 2..4 banks in one category (Sprint 40a).

    Query params:
      - banks: comma-separated list of 2..4 bank names (required)
      - category: one of the 9 categories (required)
      - segment: optional (retail|smb; empty = all)
      - provenance: optional ('' = off, 'on' / '1' / 'true' / 'yes' = on)

    Validation:
      - 2 <= len(banks) <= 4 → 400
      - empty / duplicate / non-string bank names → 400
      - missing category → 400
      - bank not present in products catalog is allowed — bank_data[<missing>]
        returns `summary.product_count = 0` and an empty `products` list.

    Mirrors the matrix_view.build_compare shape (per-bank product rows carry
    id, product_name, rate, conditions, segment, source, category_ru,
    updated_at). Adding `provenance=on` decorates each row with
    provenance_chip / is_live / source_label and a top-level cross-bank
    provenance block (is_live_count, manual_count, source_breakdown).
    """
    user = require_auth(request)
    import anyio
    from app.config import DATABASE_PATH as _DB
    if not banks:
        return JSONResponse(
            {"error": "banks is required (comma-separated 2..4 names)"},
            status_code=400,
        )
    bank_list = [b.strip() for b in banks.split(",") if b.strip()]
    if len(bank_list) < MIN_COMPARATOR_BANKS or len(bank_list) > MAX_COMPARATOR_BANKS:
        return JSONResponse(
            {"error": f"comparator supports {MIN_COMPARATOR_BANKS}..{MAX_COMPARATOR_BANKS} banks, got {len(bank_list)}"},
            status_code=400,
        )
    if not category:
        return JSONResponse({"error": "category is required"}, status_code=400)
    is_provenance = provenance.strip().lower() in ("on", "1", "true", "yes")
    try:
        result = await anyio.to_thread.run_sync(
            lambda: _build_compare_multi_view(
                str(_DB),
                banks=bank_list,
                category=category,
                segment=segment or None,
                provenance=is_provenance,
            )
        )
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    except (OSError, sqlite3.Error) as exc:
        return JSONResponse({"error": str(exc)}, status_code=500)
    return result


@app.get("/comparator", response_class=HTMLResponse)
async def comparator_page(request: Request):
    """Multi-bank comparator page (Sprint 40a — Web SPA #3)."""
    user = get_session_user(request)
    if not user:
        return RedirectResponse(url="/login")
    return templates.TemplateResponse(
        "comparator.html",
        {
            "request": request,
            "user": user,
            "roles": ROLES,
            "app_name": APP_NAME,
            "app_version": APP_VERSION,
        },
    )


@app.get("/matrix", response_class=HTMLResponse)
async def matrix_page(request: Request):
    """Bank × category matrix page (Phase 1 — gap #1)."""
    user = get_session_user(request)
    if not user:
        return RedirectResponse(url="/login")
    return templates.TemplateResponse(
        "matrix.html",
        {
            "request": request,
            "user": user,
            "roles": ROLES,
            "app_name": APP_NAME,
            "app_version": APP_VERSION,
        },
    )


@app.get("/compare", response_class=HTMLResponse)
async def compare_page(request: Request):
    """Bank comparison page (Phase 1 — gap #2)."""
    user = get_session_user(request)
    if not user:
        return RedirectResponse(url="/login")
    return templates.TemplateResponse(
        "compare.html",
        {
            "request": request,
            "user": user,
            "roles": ROLES,
            "app_name": APP_NAME,
            "app_version": APP_VERSION,
        },
    )


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8800, reload=False)