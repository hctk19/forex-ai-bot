from config import *
import os
import time
import math
import traceback
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import requests
import yfinance as yf

from trade_logger import log_trade, update_trade_result
from news_engine import (
    analyze_news,
    fetch_general_market_news,
    build_market_theme_state,
    apply_news_bias_to_signal
)
from risk_engine import calculate_risk

from utils import format_price
from telegram_engine import send_telegram, build_message
from price_action import (
    liquidity_sweep_long,
    liquidity_sweep_short,
    displacement_bullish,
    displacement_bearish,
)
from smart_money import (
    false_breakout_bullish,
    false_breakout_bearish,
    volatility_expansion,
    atr_squeeze,
)
from indicators import (
    sma,
    ema,
    stddev,
    bollinger_bands,
    rsi,
    macd,
    atr,
    trend_direction,
)
from calendar_engine import (
    fetch_economic_calendar,
    news_block_for_symbol,
)
from trade_monitor import check_trade_results
from data_provider import fetch_ohlc, fetch_ohlc_tf
from signal_engine import analyze_symbol
def log_trade_result(symbol, result):
    with open("trade_results.csv", "a", newline="") as f:
        writer = csv.writer(f)
        writer.writerow([
            datetime.now().strftime("%Y-%m-%d %H:%M"),
            symbol,
            result
        ])

# =========================
# ENV
# =========================

TR_TZ = ZoneInfo("Europe/Istanbul")
UTC_TZ = ZoneInfo("UTC")

last_signal_times = {}
signals_sent_today = 0
signals_day = None
forex_was_closed = False

# =========================
# HELPERS
# =========================
def log(msg: str):
    now = datetime.now(TR_TZ).strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{now} TRT] {msg}", flush=True)


def format_price(p):
    if p >= 1000:
        return f"{p:.2f}"
    if p >= 100:
        return f"{p:.3f}"
    if p >= 1:
        return f"{p:.5f}"
    return f"{p:.6f}"


def validate_env():
    missing = []
    if not TG_BOT_TOKEN:
        missing.append("TG_BOT_TOKEN")
    if not TG_CHAT_ID:
        missing.append("TG_CHAT_ID")
    if not TWELVE_KEY:
        missing.append("TWELVE_KEY")
    if missing:
        raise RuntimeError(f"Eksik environment değişkenleri: {', '.join(missing)}")


def reset_daily_counter_if_needed():
    global signals_sent_today, signals_day
    today = datetime.now(TR_TZ).date()
    if signals_day != today:
        signals_day = today
        signals_sent_today = 0
        log("Günlük sinyal sayacı sıfırlandı.")


def cooldown_ok(symbol: str):
    if symbol not in last_signal_times:
        return True
    return datetime.now(UTC_TZ) - last_signal_times[symbol] >= timedelta(minutes=COOLDOWN_MIN)
    
def is_forex_closed():
    now = datetime.now(UTC_TZ)
    weekday = now.weekday()  # 0=Mon ... 6=Sun

    # Cumartesi tamamen kapalı
    if weekday == 5:
        return True

    # Pazar 22:00 UTC'e kadar kapalı
    if weekday == 6 and now.hour < 22:
        return True

    return False

# =========================
# MARKET DATA
# =========================

# =========================
# INDICATORS
# =========================

# =========================
# PRICE ACTION FILTERS
# =========================

# =========================
# SMART MONEY FILTERS
# =========================

# =========================
# NEWS FILTER
# =========================

# =========================
# MAIN SCAN
# =========================

def fetch_forex_news():
    try:
        url = "https://api.tradingeconomics.com/calendar?c=guest:guest&f=json"
        r = requests.get(url, timeout=20)

        if r.status_code != 200:
            log(f"Haber API hata: {r.status_code}")
            return []

        data = r.json()
        events = []

        for event in data:

            title = str(event.get("Event", "")).lower()
            importance = str(event.get("Importance", "")).lower()
            country = str(event.get("Country", "")).upper()
            date = event.get("Date")

            if not date:
                continue

            try:
                ev_time = datetime.fromisoformat(date.replace("Z", "+00:00"))
            except:
                continue

            if "high" in importance or any(word in title for word in [
                "interest rate",
                "cpi",
                "inflation",
                "non farm",
                "fomc",
                "fed",
                "powell",
                "gdp",
                "ppi",
                "employment"
            ]):

                events.append({
                    "title": title,
                    "country": country,
                    "time": ev_time
                })

        return events

    except Exception as e:
        log(f"Haber alınamadı: {e}")
        return []
def market_status_check():
    global signals_sent_today
    global forex_was_closed

    reset_daily_counter_if_needed()

    if signals_sent_today >= MAX_SIGNALS_PER_DAY:
        log("Günlük sinyal limiti doldu.")
        return

    log("Tarama başladı.")

    if is_forex_closed():

        if not forex_was_closed:
            log("Forex piyasası kapalı.")
            send_telegram("🔴 Forex piyasası kapalı (hafta sonu). Bot çalışıyor.")
            forex_was_closed = True

    else:

        if forex_was_closed:
            send_telegram("🟢 Forex piyasası açıldı. Bot taramaya başladı.")
            forex_was_closed = False

def run_scan():

    events = fetch_economic_calendar()

    if not events:
        log("Ekonomik takvim verisi alınamadı.")

    general_news = fetch_general_market_news()
    theme_state, matched_headlines = build_market_theme_state(general_news)

    log(f"Genel haber sayısı: {len(general_news)}")
    log(f"Theme state: {theme_state}")

    candidates = []

    for symbol in SYMBOLS:

        blocked, reason = news_block_for_symbol(symbol, events)

        if blocked:
            log(reason)
            continue

        try:

            signal, info = analyze_symbol(symbol)
            log(info)
            time.sleep(0.3)

            if signal:

                signal = apply_news_bias_to_signal(signal, theme_state)

                if signal["score"] >= SCORE_THRESHOLD:
                    candidates.append(signal)

                else:
                    log(
                        f"{symbol} haber bias sonrası elendi | "
                        f"skor={signal['score']} | "
                        f"news_bias={signal.get('news_bias', 0)}"
                    )

        except Exception as e:
            log(f"{symbol} analiz hatası: {e}")
            log(traceback.format_exc())

    candidates.sort(key=lambda x: x["score"], reverse=True)

    for signal in candidates:

        send_telegram(build_message(signal))

        news_comment = analyze_news(
            signal["symbol"],
            theme_state,
            matched_headlines
        )

        risk_score, confidence = calculate_risk(signal)

        confidence = min(confidence, 100)

        extra = f"""
📰 Haber Yorumu
{news_comment}

⚠️ Risk Skoru: {risk_score}/10

🎯 Güven Puanı: {confidence}%
"""

        send_telegram(extra)

        log_trade(signal)

        last_signal_times[signal["symbol"]] = datetime.now(UTC_TZ)
        signals_sent_today += 1
        log(f"{signal['symbol']} Telegram'a gönderildi. Günlük adet: {signals_sent_today}")

def check_trade_results():

    if not os.path.isfile("trade_log.csv"):
        return

    with open("trade_log.csv") as f:
        rows = list(csv.reader(f))

    for row in rows[1:]:

        symbol = row[1]
        direction = row[2]
        tp = float(row[4])
        sl = float(row[5])
        result = row[-1]

        if result != "OPEN":
            continue

        candles = fetch_ohlc(symbol)

        if not candles:
            continue

        price = candles[-1]["close"]

        if direction == "BUY":

            if price >= tp:
                update_trade_result(symbol, "TP")
                send_telegram(f"🎯 TP HIT\n{symbol}\nTP: {format_price(tp)}")

            elif price <= sl:
                update_trade_result(symbol, "SL")
                send_telegram(f"⛔ SL HIT\n{symbol}\nSL: {format_price(sl)}")

        elif direction == "SELL":

            if price <= tp:
                update_trade_result(symbol, "TP")
                send_telegram(f"🎯 TP HIT\n{symbol}\nTP: {format_price(tp)}")

            elif price >= sl:
                update_trade_result(symbol, "SL")
                send_telegram(f"⛔ SL HIT\n{symbol}\nSL: {format_price(sl)}")

# =========================
# ENTRY
# =========================
if __name__ == "__main__":

    validate_env()
    log("Forex Deep Analyzer PRO başlıyor.")
    send_telegram("✅ Forex Deep Analyzer PRO aktif. Güçlü setup gelirse yazacağım.")

    while True:

        try:
            market_status_check()
            run_scan()
            check_trade_results()

        except Exception as e:
            log(f"Ana döngü hatası: {e}")
            log(traceback.format_exc())

        log(f"{SCAN_INTERVAL_SEC} saniye bekleniyor.")
        time.sleep(SCAN_INTERVAL_SEC)






