"""SQLite database setup and initialization."""
import os

import aiosqlite
from pathlib import Path
from .config import DATABASE_PATH

SCHEMA_SQL = """
-- Пользователи
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('admin', 'product', 'sales', 'marketing')),
    full_name TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- Банки-конкуренты
CREATE TABLE IF NOT EXISTS competitor_banks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT UNIQUE NOT NULL,
    domain TEXT NOT NULL,
    segment TEXT CHECK(segment IN ('retail', 'smb', 'both')),
    active INTEGER DEFAULT 1,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- Продукты (наши + конкурентов)
CREATE TABLE IF NOT EXISTS products (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bank_name TEXT NOT NULL,
    category TEXT NOT NULL,
    product_name TEXT NOT NULL,
    rate REAL,
    conditions TEXT,
    segment TEXT CHECK(segment IN ('retail', 'smb')),
    source TEXT CHECK(source IN ('parsed', 'manual', 'llm')),
    external_url TEXT,
    parsed_at TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- Изменения продуктов (bank-direct + aggregator lineage)
CREATE TABLE IF NOT EXISTS product_changes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id INTEGER REFERENCES products(id),
    bank TEXT,
    category TEXT,
    product_name TEXT,
    change_type TEXT,
    old_value TEXT,
    new_value TEXT,
    snapshot_date TEXT,
    detected_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    source TEXT DEFAULT 'bank-direct',
    ext_id TEXT
);

-- Алерты
CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER REFERENCES users(id),
    change_id INTEGER REFERENCES product_changes(id),
    severity TEXT CHECK(severity IN ('info', 'warning', 'critical')),
    message TEXT NOT NULL,
    acknowledged INTEGER DEFAULT 0,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- Скрипты для продажников
CREATE TABLE IF NOT EXISTS scripts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    content TEXT NOT NULL,
    version INTEGER DEFAULT 1,
    status TEXT CHECK(status IN ('draft', 'review', 'approved', 'published')) DEFAULT 'draft',
    created_by INTEGER REFERENCES users(id),
    approved_by INTEGER REFERENCES users(id),
    trigger_event TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- Промо-кампании конкурентов / Opportunity Windows
CREATE TABLE IF NOT EXISTS promo_campaigns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    competitor_bank TEXT NOT NULL,
    product_type TEXT NOT NULL,
    description TEXT,
    start_date DATE,
    end_date DATE,
    detected_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    source_url TEXT,
    product_name TEXT,
    source_product_id INTEGER REFERENCES products(id),
    status TEXT DEFAULT 'active',
    stage TEXT DEFAULT 'unknown',
    stage_updated_at TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- Действия win-back, создаваемые по окнам окончания промо
CREATE TABLE IF NOT EXISTS win_back_actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    campaign_id INTEGER NOT NULL REFERENCES promo_campaigns(id),
    action_type TEXT NOT NULL,
    action_date DATE NOT NULL,
    status TEXT NOT NULL DEFAULT 'proposed' CHECK(status IN ('proposed', 'accepted', 'rejected', 'done')),
    payload_json TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(campaign_id, action_type, action_date)
);

-- Публичные отзывы конкурентов + воспроизводимый sentiment
CREATE TABLE IF NOT EXISTS competitor_reviews (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    external_id TEXT NOT NULL,
    bank_name TEXT NOT NULL,
    product_tag TEXT,
    title TEXT,
    review_text TEXT NOT NULL,
    rating REAL,
    author_name TEXT,
    published_at TEXT,
    sentiment_score REAL NOT NULL,
    sentiment_label TEXT NOT NULL CHECK(sentiment_label IN ('positive', 'neutral', 'negative')),
    sentiment_confidence REAL NOT NULL,
    problem_solved INTEGER DEFAULT 0,
    location TEXT,
    source_url TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(source, external_id)
);

-- Сигналы RSS/отзывов с воспроизводимым sentiment
CREATE TABLE IF NOT EXISTS sentiment_signals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    external_id TEXT NOT NULL,
    bank_name TEXT,
    signal_type TEXT NOT NULL DEFAULT 'review',
    title TEXT,
    signal_text TEXT NOT NULL,
    sentiment_score REAL NOT NULL,
    sentiment_label TEXT NOT NULL CHECK(sentiment_label IN ('positive', 'neutral', 'negative')),
    sentiment_confidence REAL NOT NULL,
    published_at TEXT,
    source_url TEXT,
    fetched_at TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(source, external_id)
);

CREATE INDEX IF NOT EXISTS idx_sentiment_signals_bank ON sentiment_signals(bank_name);
CREATE INDEX IF NOT EXISTS idx_sentiment_signals_label ON sentiment_signals(sentiment_label);
CREATE INDEX IF NOT EXISTS idx_sentiment_signals_published ON sentiment_signals(published_at DESC);

-- Обратная связь по действиям и рекомендациям
CREATE TABLE IF NOT EXISTS feedback_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    action_id TEXT NOT NULL,
    action_type TEXT,
    score INTEGER NOT NULL CHECK(score BETWEEN 1 AND 5),
    comment TEXT,
    user_id INTEGER REFERENCES users(id),
    metadata_json TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_feedback_action ON feedback_log(action_id);
CREATE INDEX IF NOT EXISTS idx_feedback_type ON feedback_log(action_type);
CREATE INDEX IF NOT EXISTS idx_feedback_created ON feedback_log(created_at DESC);

-- Рекомендации агента
CREATE TABLE IF NOT EXISTS recommendations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    type TEXT CHECK(type IN ('counter_action', 'script_update', 'promo', 'pricing')),
    description TEXT NOT NULL,
    priority TEXT CHECK(priority IN ('low', 'medium', 'high', 'critical')),
    status TEXT CHECK(status IN ('proposed', 'accepted', 'rejected', 'implemented')) DEFAULT 'proposed',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- Аудит-лог
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER REFERENCES users(id),
    action TEXT NOT NULL,
    entity_type TEXT,
    entity_id INTEGER,
    details TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- Индексы
CREATE INDEX IF NOT EXISTS idx_products_bank ON products(bank_name);
CREATE INDEX IF NOT EXISTS idx_products_category ON products(category);
CREATE INDEX IF NOT EXISTS idx_changes_product ON product_changes(product_id);
CREATE INDEX IF NOT EXISTS idx_changes_source ON product_changes(source);
CREATE INDEX IF NOT EXISTS idx_alerts_user ON alerts(user_id);
CREATE INDEX IF NOT EXISTS idx_scripts_status ON scripts(status);
CREATE INDEX IF NOT EXISTS idx_promo_end_date ON promo_campaigns(end_date);
CREATE INDEX IF NOT EXISTS idx_promo_bank ON promo_campaigns(competitor_bank);
CREATE INDEX IF NOT EXISTS idx_promo_status ON promo_campaigns(status);
CREATE INDEX IF NOT EXISTS idx_promo_stage ON promo_campaigns(stage);
CREATE INDEX IF NOT EXISTS idx_win_back_campaign ON win_back_actions(campaign_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_promo_source_product
    ON promo_campaigns(source_product_id) WHERE source_product_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_promo_natural_key
    ON promo_campaigns(
        competitor_bank,
        product_type,
        IFNULL(product_name, ''),
        IFNULL(end_date, ''),
        IFNULL(source_url, '')
    );
CREATE INDEX IF NOT EXISTS idx_reviews_bank ON competitor_reviews(bank_name);
CREATE INDEX IF NOT EXISTS idx_reviews_sentiment ON competitor_reviews(sentiment_label);
CREATE INDEX IF NOT EXISTS idx_reviews_tag ON competitor_reviews(product_tag);
CREATE INDEX IF NOT EXISTS idx_reviews_published ON competitor_reviews(published_at DESC);
"""

DEFAULT_COMPETITORS = [
    ("Альфа-Банк", "alfabank.ru", "both"),
    ("ВТБ", "vtb.ru", "both"),
    ("Т-Банк", "tbank.ru", "retail"),
    ("Озон Банк", "ozonbank.ru", "retail"),
    ("WB Банк", "wbbank.ru", "retail"),
    ("Газпромбанк", "gazprombank.ru", "both"),
    ("Росбанк", "rosbank.ru", "both"),
]

DEFAULT_ADMIN = {
    "username": "admin",
    "role": "admin",
    "full_name": "Администратор",
}
BOOTSTRAP_ADMIN_PASSWORD_ENV = "MARKETING_RADAR_BOOTSTRAP_ADMIN_PASSWORD"


async def init_db():
    """Initialize database with schema and default data."""
    async with aiosqlite.connect(DATABASE_PATH, timeout=5) as db:
        await db.execute("PRAGMA busy_timeout = 5000")
        await db.execute("PRAGMA journal_mode = WAL")
        await db.execute("PRAGMA foreign_keys = ON")
        await db.executescript(SCHEMA_SQL)
        
        # Insert default competitors
        for name, domain, segment in DEFAULT_COMPETITORS:
            await db.execute(
                "INSERT OR IGNORE INTO competitor_banks (name, domain, segment) VALUES (?, ?, ?)",
                (name, domain, segment)
            )
        
        # Insert the first admin only on a genuinely fresh database.  Normal
        # imports and restarts with an existing admin never require the env var.
        cursor = await db.execute(
            "SELECT 1 FROM users WHERE role = 'admin' LIMIT 1"
        )
        if await cursor.fetchone() is None:
            password = os.environ.get(BOOTSTRAP_ADMIN_PASSWORD_ENV, "")
            if not password:
                raise RuntimeError(
                    f"Fresh database: set {BOOTSTRAP_ADMIN_PASSWORD_ENV} "
                    "before the first start"
                )
            import bcrypt

            password_hash = bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()
            await db.execute(
                """INSERT INTO users (username, password_hash, role, full_name)
                   VALUES (?, ?, ?, ?)""",
                (
                    DEFAULT_ADMIN["username"],
                    password_hash,
                    DEFAULT_ADMIN["role"],
                    DEFAULT_ADMIN["full_name"],
                ),
            )

        await db.commit()


async def get_db():
    """Get a WAL-safe database connection with bounded lock waiting."""
    db = await aiosqlite.connect(DATABASE_PATH, timeout=5)
    db.row_factory = aiosqlite.Row
    await db.execute("PRAGMA busy_timeout = 5000")
    await db.execute("PRAGMA foreign_keys = ON")
    return db
