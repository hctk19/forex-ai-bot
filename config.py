import os
from dotenv import load_dotenv
from zoneinfo import ZoneInfo

load_dotenv()

UTC_TZ = ZoneInfo("UTC")
TR_TZ = ZoneInfo("Europe/Istanbul")

# =========================
# API KEYS
# =========================

TG_BOT_TOKEN = os.getenv("TG_BOT_TOKEN", "").strip()
TG_CHAT_ID = os.getenv("TG_CHAT_ID", "").strip()

TWELVE_KEY = os.getenv("TWELVE_KEY", "").strip()
FMP_API_KEY = os.getenv("FMP_API_KEY", "").strip()

OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "").strip()

# =========================
# SYMBOLS
# =========================

SYMBOLS = [
    s.strip()
    for s in os.getenv(
        "SYMBOLS",
        (
            "XAU/USD,XAG/USD,"
            "BTC/USD,ETH/USD,"
            "EUR/USD,GBP/USD,USD/JPY,USD/CHF,USD/CAD,"
            "AUD/USD,NZD/USD,"
            "EUR/JPY,GBP/JPY,EUR/GBP,"
            "AUD/JPY,NZD/JPY,"
            "EUR/AUD,EUR/CAD,EUR/CHF,"
            "GBP/AUD,GBP/CAD,GBP/CHF,"
            "AUD/CAD,AUD/CHF,CAD/JPY,CHF/JPY,"
            "US30,NAS100,SPX,GER40,UK100,"
            "USOIL,UKOIL,NATGAS"
        )
    ).split(",")
    if s.strip()
]

# =========================
# BOT SETTINGS
# =========================

SCORE_THRESHOLD = int(os.getenv("SCORE_THRESHOLD", "66"))
COOLDOWN_MIN = int(os.getenv("COOLDOWN_MIN", "180"))
SCAN_INTERVAL_SEC = int(os.getenv("SCAN_INTERVAL_SEC", "300"))
MAX_SIGNALS_PER_DAY = int(os.getenv("MAX_SIGNALS_PER_DAY", "5"))

# =========================
# NEWS FILTER
# =========================

NEWS_BLOCK_BEFORE_MIN = int(os.getenv("NEWS_BLOCK_BEFORE_MIN", "45"))
NEWS_BLOCK_AFTER_MIN = int(os.getenv("NEWS_BLOCK_AFTER_MIN", "30"))
# =========================
# AI SETTINGS
# =========================

OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-5.5")
AI_TEMPERATURE = float(os.getenv("AI_TEMPERATURE", "0.2"))
AI_MAX_TOKENS = int(os.getenv("AI_MAX_TOKENS", "600"))
AI_MIN_CONFIDENCE = int(os.getenv("AI_MIN_CONFIDENCE", "85"))
