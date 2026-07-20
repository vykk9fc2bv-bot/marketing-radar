#!/usr/bin/env python3
"""
Marketing Radar — Startup Script
Initializes database and starts the web server.
"""
import sys
import os
import asyncio
from pathlib import Path

# Ensure we're in the project root
os.chdir(Path(__file__).parent)

# Add project to path
sys.path.insert(0, str(Path(__file__).parent))

from app.database import init_db
from app.services.parser import create_sample_catalog, save_products_to_db
from app.config import APP_PORT


async def bootstrap():
    """Initialize database with sample data."""
    print("🚀 Инициализация Маркетинговый радар...")
    
    # Initialize database
    await init_db()
    print("✅ База данных инициализирована")
    
    # Load sample catalog if empty
    import aiosqlite
    from app.config import DATABASE_PATH
    
    async with aiosqlite.connect(DATABASE_PATH) as db:
        cursor = await db.execute("SELECT COUNT(*) FROM products")
        count = (await cursor.fetchone())[0]
        
        if count == 0:
            print("📦 Загрузка каталога Сбербанка (демо-данные)...")
            catalog = create_sample_catalog()
            all_products = catalog["retail"] + catalog["smb"]
            await save_products_to_db(all_products)
            print(f"✅ Загружено {len(all_products)} продуктов")
        else:
            print(f"📦 В базе уже {count} продуктов")


def main():
    """Main entry point."""
    # Run bootstrap
    asyncio.run(bootstrap())
    
    print("\n" + "="*50)
    print("📊 Маркетинговый радар готов к запуску!")
    print("="*50)
    print("\n🌐 Запускаю сервер на http://localhost:8800")
    print("   Для остановки нажмите Ctrl+C")
    print("="*50 + "\n")
    
    # Start server
    import uvicorn
    from app.main import app
    
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=APP_PORT,
        log_level="info",
        reload=False
    )


if __name__ == "__main__":
    main()