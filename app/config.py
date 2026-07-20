"""Application configuration."""
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
DATA_DIR.mkdir(exist_ok=True)

DATABASE_PATH = DATA_DIR / "marketing_radar.db"

# Security
SECRET_KEY = "marketing-radar-dev-key-change-in-production"
SESSION_COOKIE = "mr_session"

# App
APP_NAME = "Маркетинговый радар"
APP_VERSION = "4.4.0"
APP_PORT = 8800

# Roles
ROLES = {
    "admin": "Администратор",
    "product": "Продуктовая команда",
    "sales": "Продажи",
    "marketing": "Маркетинг"
}

# Bank-direct gap closure — Sprint 35 (D1+D2+D3+D4)
# Single source of truth for the "our products" side of side-by-side compare.
# D4 spec: side-by-side treats OUR_BANK as the bank's own products vs competitor banks.
OUR_BANK = "СберБанк"

# Canonical source IDs (SSOT — referenced from sber_retail_playwright,
# aggregator_monitor, compare_provenance). One canonical spelling per source
# so registry lookups / provenance badges / idempotency grouping stay aligned.
SOURCE_SBER_PLAYWRIGHT = "parsed-sber-playwright"  # D1: live Sber retail via headless browser
SOURCE_SRAVNI_RTK = "sravni.ru-rtk"               # D2/D3: live sravni.ru credits/mortgage via headless browser
SOURCE_SRAVNI_HTML = "sravni.ru"                  # legacy: deposits via __NEXT_DATA__ HTML scrape (Sprint 2.8)
SOURCE_BANK_DIRECT = "bank-direct"                # legacy: PDF/XLSX bank-direct parser
SOURCE_MANUAL = "manual"                          # operator-entered records (Sber retail baseline)
SOURCE_AGGREGATOR = "aggregator"                  # alias for legacy product_changes.source
SOURCE_BANKI_PLAYWRIGHT = "parsed-banki-playwright"  # Sprint 37 Phase 2: banki.ru aggregator via headless browser (5th cross-validation source)

ACTIVE_BANK_SCOPE = ("СберБанк", "Альфа-Банк", "ВТБ", "Т-Банк")
