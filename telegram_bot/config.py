"""Configuration loader for Canva Telegram Bot."""

import os
from pathlib import Path
from dotenv import load_dotenv

# Search for .env in current directory or parent directories
_current_dir = Path(__file__).resolve().parent
_env_candidates = [
    _current_dir / ".env",
    _current_dir.parent / ".env",
]
for p in _env_candidates:
    if p.exists():
        load_dotenv(p)
        break

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
CANVA_API_URL = os.environ.get("CANVA_API_URL", "http://127.0.0.1:8080/v1").strip().rstrip("/")
CANVA_API_KEY = os.environ.get("CANVA_API_KEY", os.environ.get("CANVA_API_SECRET", "6cd0cfb00a79bb63af6cc9d2a0e5e3b4908eab31064158c751c03b3a39451d72")).strip()

# Admin IDs who can use /admin command
_admin_raw = os.environ.get("ADMIN_TELEGRAM_IDS", "")
ADMIN_TELEGRAM_IDS: set[int] = set()
for item in _admin_raw.replace(",", " ").split():
    try:
        ADMIN_TELEGRAM_IDS.add(int(item.strip()))
    except ValueError:
        pass

