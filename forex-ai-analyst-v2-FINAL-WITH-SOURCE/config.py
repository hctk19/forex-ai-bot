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

# ===========================
# FOREX
# ===========================

FOREX_SYMBOLS = [

    "EUR/USD",
    "GBP/USD",
    "USD/JPY",
    "USD/CHF",
    "USD/CAD",
    "AUD/USD",
    "NZD/USD",

    "EUR/JPY",
    "GBP/JPY",
    "AUD/JPY",
    "NZD/JPY",
    "CAD/JPY",
    "CHF/JPY",

    "EUR/GBP",
    "EUR/AUD",
    "EUR/CAD",
    "EUR/CHF",
    "EUR/NZD",

    "GBP/AUD",
    "GBP/CAD",
    "GBP/CHF",
    "GBP/NZD",

    "AUD/CAD",
    "AUD/CHF",
    "AUD/NZD",

    "NZD/CAD",
    "NZD/CHF",

    "CAD/CHF"

]

# ===========================
# METALS
# ===========================

METAL_SYMBOLS = [

    "XAU/USD",
    "XAG/USD"

]

# ===========================
# INDICES
# ===========================

INDEX_SYMBOLS = [

    "GER40",
    "US30",
    "NAS100",
    "SPX500",
    "UK100",
    "JPN225"

]

# ===========================
# ENERGY
# ===========================

ENERGY_SYMBOLS = [

    "BRENT",
    "WTI"

]

# ===========================
# FINAL
# ===========================

SYMBOLS = (

    FOREX_SYMBOLS
    + METAL_SYMBOLS
    + INDEX_SYMBOLS
    + ENERGY_SYMBOLS

)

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
