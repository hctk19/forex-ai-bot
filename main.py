from config import *
import os
import time
import traceback
from gpt_engine import analyze_signal
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import requests

from trade_logger import (
    log_trade,
    has_open_trade,
)
from news_engine import (
    analyze_news,
    fetch_general_market_news,
    build_market_theme_state,
    apply_news_bias_to_signal
)
from analytics_engine import (
    calculate_statistics,
    symbol_statistics
)
from risk_engine import calculate_risk
from trade_planner import build_trade_plan
from utils import format_price, log
from trade_filter import validate_signal
from telegram_engine import send_telegram, build_message
from calendar_engine import (
    fetch_economic_calendar,
    news_block_for_symbol,
)
from trade_monitor import check_trade_results
from signal_engine import analyze_symbol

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

    global signals_sent_today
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

                # Haber etkisini uygula
                # signal = apply_news_bias_to_signal(signal, theme_state)

                # Trade planı oluştur (Money Manager)
                signal = build_trade_plan(signal)

                if signal is None:
                    continue

                # Skor kontrolü
                if signal["score"] >= SCORE_THRESHOLD:
                    candidates.append(signal)

                else:
                    log(
                        f"{symbol} skor düşük | "
                        f"skor={signal['score']} | "
                        f"news_bias={signal.get('news_bias', 0)}"
                    )

        except Exception as e:
            log(f"{symbol} analiz hatası: {e}")
            log(traceback.format_exc())

    candidates.sort(key=lambda x: x["score"], reverse=True)

    for signal in candidates:

        if has_open_trade(signal["symbol"]):

            log(
                f"{signal['symbol']} açık işlem var. Yeni sinyal gönderilmiyor."
            )

            continue

        if not cooldown_ok(signal["symbol"]):

            log(
                f"{signal['symbol']} cooldown aktif."
            )

            continue

        valid, reason = validate_signal(signal)

        if not valid:

            log(
                f"{signal['symbol']} filtre reddetti: {reason}"
            )

            continue

        news_comment = analyze_news(
            signal["symbol"],
            theme_state,
            matched_headlines
        )

        risk_score, confidence = calculate_risk(signal)

        signal["news_comment"] = news_comment
        signal["risk_score"] = risk_score
        signal["confidence"] = min(confidence, 100)

        # GPT Analizi (sadece kaliteli sinyaller için)
        signal["gpt"] = None

        if signal["score"] >= 75:

            try:

                signal["gpt"] = analyze_signal(signal)

            except Exception as e:

                log(f"GPT analiz hatası: {e}")

        print(
            "FINAL SIGNAL:",
            signal["symbol"],
            signal["direction"],
            signal["price"],
            signal["sl"],
            signal["tp1"],
            signal["tp2"]
        )

        send_telegram(
            build_message(signal)
        )

        log_trade(signal)

        last_signal_times[signal["symbol"]] = datetime.now(UTC_TZ)
        signals_sent_today += 1

        log(
            f"{signal['symbol']} Telegram'a gönderildi. "
            f"Günlük adet: {signals_sent_today}"
        )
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






