"""
Parser for Sberbank product catalog.
Extracts retail and SMB products from sberbank.ru.
"""
import requests
from bs4 import BeautifulSoup
from datetime import datetime
import re
import json


# Categories to parse
RETAIL_CATEGORIES = [
    {"name": "Вклады", "url": "https://www.sberbank.ru/ru/person/contributions"},
    {"name": "Кредиты", "url": "https://www.sberbank.ru/ru/person/credits"},
    {"name": "Ипотека", "url": "https://www.sberbank.ru/ru/person/homeloans"},
    {"name": "Карты", "url": "https://www.sberbank.ru/ru/person/bank_cards"},
]

SMB_CATEGORIES = [
    {"name": "РКО", "url": "https://www.sberbank.ru/ru/s_m_business/rko"},
    {"name": "Кредиты для бизнеса", "url": "https://www.sberbank.ru/ru/s_m_business/credits"},
    {"name": "Эквайринг", "url": "https://www.sberbank.ru/ru/s_m_business/acquiring"},
]


def parse_sber_page(url: str, category: str) -> list:
    """Parse a single Sber page for product information."""
    products = []
    
    try:
        headers = {
            'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
            'Accept-Language': 'ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7',
        }
        
        response = requests.get(url, headers=headers, timeout=30)
        response.raise_for_status()
        
        soup = BeautifulSoup(response.text, 'html.parser')
        
        # Try to find product cards/items
        # Sber uses various selectors - we'll try common patterns
        product_elements = soup.find_all(['div', 'article'], class_=lambda x: x and any(
            keyword in str(x).lower() for keyword in ['product', 'card', 'item', 'tariff', 'proposal']
        ))
        
        if not product_elements:
            # Fallback: look for rate patterns
            product_elements = soup.find_all(['div', 'section'], string=re.compile(r'\d+[.,]\d+\s*%'))
        
        for elem in product_elements:
            text = elem.get_text(separator=' ', strip=True)
            
            # Extract rate if present
            rate_match = re.search(r'(\d+[.,]\d+)\s*%', text)
            rate = float(rate_match.group(1).replace(',', '.')) if rate_match else None
            
            # Extract product name (first meaningful text)
            name_elem = elem.find(['h2', 'h3', 'h4', 'a'])
            name = name_elem.get_text(strip=True) if name_elem else None
            
            if name and len(name) > 5 and len(name) < 200:
                products.append({
                    "bank_name": "Сбербанк",
                    "category": category,
                    "product_name": name,
                    "rate": rate,
                    "conditions": text[:500] if len(text) > 500 else text,
                    "source": "parsed",
                    "external_url": url,
                    "parsed_at": datetime.utcnow().isoformat()
                })
        
        # If no products found, create a generic entry from the page
        if not products:
            # Look for main heading
            h1 = soup.find('h1')
            if h1:
                products.append({
                    "bank_name": "Сбербанк",
                    "category": category,
                    "product_name": h1.get_text(strip=True),
                    "rate": None,
                    "conditions": "Требуется ручная корректировка",
                    "source": "parsed",
                    "external_url": url,
                    "parsed_at": datetime.utcnow().isoformat()
                })
        
    except Exception as e:
        print(f"Error parsing {url}: {e}")
        products.append({
            "bank_name": "Сбербанк",
            "category": category,
            "product_name": f"[Ошибка парсинга] {category}",
            "rate": None,
            "conditions": f"Не удалось распарсить: {str(e)}",
            "source": "error",
            "external_url": url,
            "parsed_at": datetime.utcnow().isoformat()
        })
    
    return products


def parse_all_sber_products() -> dict:
    """Parse all Sber product categories."""
    all_products = {
        "retail": [],
        "smb": [],
        "parsed_at": datetime.utcnow().isoformat(),
        "status": "success"
    }
    
    print("🏦 Парсинг каталога Сбербанка...")
    
    # Parse retail
    print("  📦 Розничные продукты:")
    for cat in RETAIL_CATEGORIES:
        print(f"    → {cat['name']}...")
        products = parse_sber_page(cat['url'], cat['name'])
        all_products["retail"].extend(products)
        print(f"      Найдено: {len(products)} продуктов")
    
    # Parse SMB
    print("  🏢 Продукты для бизнеса:")
    for cat in SMB_CATEGORIES:
        print(f"    → {cat['name']}...")
        products = parse_sber_page(cat['url'], cat['name'])
        all_products["smb"].extend(products)
        print(f"      Найдено: {len(products)} продуктов")
    
    total = len(all_products["retail"]) + len(all_products["smb"])
    print(f"\n✅ Всего найдено: {total} продуктов")
    
    return all_products


def create_sample_catalog() -> dict:
    """Create a sample catalog with typical Sber products for demo."""
    return {
        "retail": [
            {
                "bank_name": "Сбербанк",
                "category": "Вклады",
                "product_name": "Вклад «Управляй»",
                "rate": 16.0,
                "conditions": "От 100 000 ₽, срок от 1 месяца, капитализация процентов",
                "segment": "retail",
                "source": "parsed"
            },
            {
                "bank_name": "Сбербанк",
                "category": "Вклады",
                "product_name": "Вклад «Пополняй»",
                "rate": 15.5,
                "conditions": "От 1 000 ₽, пополнение без ограничений",
                "segment": "retail",
                "source": "parsed"
            },
            {
                "bank_name": "Сбербанк",
                "category": "Вклады",
                "product_name": "Вклад «Сохраняй»",
                "rate": 16.5,
                "conditions": "От 100 000 ₽, без пополнения и снятия",
                "segment": "retail",
                "source": "parsed"
            },
            {
                "bank_name": "Сбербанк",
                "category": "Кредиты",
                "product_name": "Потребительский кредит",
                "rate": 19.9,
                "conditions": "От 30 000 до 30 000 000 ₽, срок до 5 лет",
                "segment": "retail",
                "source": "parsed"
            },
            {
                "bank_name": "Сбербанк",
                "category": "Кредиты",
                "product_name": "Кредитная карта «Молодёжная»",
                "rate": 23.9,
                "conditions": "Лимит до 600 000 ₽, льготный период 50 дней",
                "segment": "retail",
                "source": "parsed"
            },
            {
                "bank_name": "Сбербанк",
                "category": "Ипотека",
                "product_name": "Ипотека на готовое жильё",
                "rate": 21.4,
                "conditions": "Первоначальный взнос от 15%, срок до 30 лет",
                "segment": "retail",
                "source": "parsed"
            },
            {
                "bank_name": "Сбербанк",
                "category": "Ипотека",
                "product_name": "Ипотека на новостройки",
                "rate": 20.9,
                "conditions": "Первоначальный взнос от 15%, аккредитованные объекты",
                "segment": "retail",
                "source": "parsed"
            },
            {
                "bank_name": "Сбербанк",
                "category": "Карты",
                "product_name": "Карта «Мир»",
                "rate": None,
                "conditions": "Бесплатное обслуживание, кэшбэк до 5%",
                "segment": "retail",
                "source": "parsed"
            },
            {
                "bank_name": "Сбербанк",
                "category": "Карты",
                "product_name": "Карта Visa Gold",
                "rate": None,
                "conditions": "Обслуживание 900 ₽/мес, премиальные привилегии",
                "segment": "retail",
                "source": "parsed"
            },
        ],
        "smb": [
            {
                "bank_name": "Сбербанк",
                "category": "РКО",
                "product_name": "Расчётный счёт «Лёгкий старт»",
                "rate": None,
                "conditions": "Бесплатное открытие, обслуживание от 0 ₽/мес",
                "segment": "smb",
                "source": "parsed"
            },
            {
                "bank_name": "Сбербанк",
                "category": "РКО",
                "product_name": "Расчётный счёт «Бизнес»",
                "rate": None,
                "conditions": "Обслуживание 2 490 ₽/мес, 1000 бесплатных платежей",
                "segment": "smb",
                "source": "parsed"
            },
            {
                "bank_name": "Сбербанк",
                "category": "Кредиты для бизнеса",
                "product_name": "Бизнес-кредит",
                "rate": 16.8,
                "conditions": "От 500 000 до 30 000 000 ₽, срок до 5 лет",
                "segment": "smb",
                "source": "parsed"
            },
            {
                "bank_name": "Сбербанк",
                "category": "Кредиты для бизнеса",
                "product_name": "Кредитная линия",
                "rate": 15.9,
                "conditions": "Возобновляемая линия, от 1 000 000 ₽",
                "segment": "smb",
                "source": "parsed"
            },
            {
                "bank_name": "Сбербанк",
                "category": "Эквайринг",
                "product_name": "Торговый эквайринг",
                "rate": 2.1,
                "conditions": "Комиссия от 1.6%, бесплатный терминал",
                "segment": "smb",
                "source": "parsed"
            },
        ],
        "parsed_at": datetime.utcnow().isoformat(),
        "status": "sample"
    }


async def save_products_to_db(products: list):
    """Save parsed products to database."""
    import aiosqlite
    from app.config import DATABASE_PATH
    
    async with aiosqlite.connect(DATABASE_PATH) as db:
        for p in products:
            await db.execute(
                """INSERT INTO products (bank_name, category, product_name, rate, conditions, segment, source, external_url, parsed_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (p["bank_name"], p["category"], p["product_name"], p.get("rate"),
                 p.get("conditions"), p.get("segment", "retail"), p["source"],
                 p.get("external_url"), p.get("parsed_at"))
            )
        await db.commit()


if __name__ == "__main__":
    # Test parsing
    result = parse_all_sber_products()
    print(json.dumps(result, ensure_ascii=False, indent=2))