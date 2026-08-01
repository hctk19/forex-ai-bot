import requests

from datetime import datetime, timedelta

from config import *

from utils import log
USD_SENSITIVE = {
    "XAU/USD",
    "XAG/USD",
    "BTC/USD",
    "ETH/USD"
}

COUNTRY_TO_CCY = {
    "united states": "USD",
    "usa": "USD",
    "us": "USD",
    "euro area": "EUR",
    "european union": "EUR",
    "germany": "EUR",
    "france": "EUR",
    "united kingdom": "GBP",
    "uk": "GBP",
    "japan": "JPY",
    "canada": "CAD",
    "switzerland": "CHF",
    "australia": "AUD",
    "new zealand": "NZD",
}
def fetch_economic_calendar():
    if not FMP_API_KEY:
        log("FMP API key yok. Haber filtresi devre dışı.")
        return []

    today = datetime.now(UTC_TZ).date()
    start_date = today.isoformat()
    end_date = (today + timedelta(days=1)).isoformat()

    url = "https://financialmodelingprep.com/stable/economic-calendar"
    params = {
        "from": start_date,
        "to": end_date,
        "apikey": FMP_API_KEY
    }

    try:
        r = requests.get(url, params=params, timeout=20)

        if r.status_code in (401, 402, 403):
            log(f"FMP yetki/plan hatası ({r.status_code}). Haber filtresi devre dışı.")
            return []

        r.raise_for_status()

        try:
            data = r.json()
        except Exception:
            log(f"FMP JSON parse hatası. Cevap: {r.text[:300]}")
            return []

        if isinstance(data, dict):
            if data.get("status") == "error" or data.get("message"):
                log(f"FMP hata cevabı: {data}")
                return []

        if not isinstance(data, list):
            log(f"FMP beklenmeyen veri tipi döndürdü: {type(data)}")
            return []

        return data

    except requests.RequestException as e:
        log(f"FMP request hatası: {e}")
        return []
    except Exception as e:
        log(f"Haber verisi alınamadı: {e}")
        return []


def symbol_currencies(symbol: str):
    if symbol in USD_SENSITIVE:
        return {"USD"}

    raw = symbol.replace("/", "").upper()
    if len(raw) >= 6:
        return {raw[:3], raw[3:6]}
    return set()


def is_high_impact_event(event: dict):
    text = " ".join([
        str(event.get("event", "")),
        str(event.get("name", "")),
        str(event.get("impact", "")),
        str(event.get("importance", "")),
        str(event.get("economicImpact", "")),
    ]).lower()

    strong_keywords = [
        "cpi", "consumer price", "inflation", "nfp", "non-farm",
        "fomc", "fed", "interest rate", "rate decision", "powell",
        "ecb", "boe", "boj", "employment change", "unemployment rate",
        "gdp", "ppi", "core pce", "retail sales"
    ]

    if "high" in text:
        return True

    return any(k in text for k in strong_keywords)


def parse_event_datetime(event: dict):
    candidates = [
        event.get("date"),
        event.get("datetime"),
        event.get("releaseDate"),
        event.get("publicationDate"),
    ]

    for raw in candidates:
        if not raw:
            continue

        raw = str(raw).replace("T", " ").replace("Z", "").strip()

        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
            try:
                dt = datetime.strptime(raw, fmt)
                return dt.replace(tzinfo=UTC_TZ)
            except ValueError:
                pass

    return None


def event_currency(event: dict):
    raw_country = str(event.get("country", "") or event.get("countryLabel", "")).strip().lower()
    raw_currency = str(event.get("currency", "")).strip().upper()

    if raw_currency in {"USD", "EUR", "GBP", "JPY", "CAD", "CHF", "AUD", "NZD"}:
        return raw_currency

    for key, val in COUNTRY_TO_CCY.items():
        if key in raw_country:
            return val

    text = " ".join([
        str(event.get("event", "")),
        str(event.get("name", "")),
    ]).lower()

    if "fed" in text or "fomc" in text or "powell" in text:
        return "USD"
    if "ecb" in text:
        return "EUR"
    if "boe" in text:
        return "GBP"
    if "boj" in text:
        return "JPY"

    return None


def news_block_for_symbol(symbol: str, events: list):
    now_utc = datetime.now(UTC_TZ)
    affected_ccys = symbol_currencies(symbol)

    for ev in events:
        ccy = event_currency(ev)
        if not ccy or ccy not in affected_ccys:
            continue

        if not is_high_impact_event(ev):
            continue

        ev_time = parse_event_datetime(ev)
        if not ev_time:
            continue

        block_start = ev_time - timedelta(minutes=NEWS_BLOCK_BEFORE_MIN)
        block_end = ev_time + timedelta(minutes=NEWS_BLOCK_AFTER_MIN)

        if block_start <= now_utc <= block_end:
            event_name = ev.get("event") or ev.get("name") or "High impact news"
            return True, f"{symbol} haber engeli: {ccy} | {event_name}"

    return False, None
