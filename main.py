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


    # ===== SPREAD FILTER =====
    current_spread = last["high"] - last["low"]
    regime = market_regime(candles)

    if regime == "UNKNOWN":
        return None, f"{symbol} regime belirlenemedi"
        
    spread_ratio = current_spread / price

    if spread_ratio > 0.0015:
        return None, f"{symbol} spread pahalı"

    candles_1h = fetch_ohlc_tf(symbol)

    if candles_1h and len(candles_1h) > 50:
        closes_1h = [c["close"] for c in candles_1h]
        trend_1h = trend_direction(closes_1h)
    else:
        trend_1h = "NEUTRAL"

    # ===== İNDİCATORLAR =====
    rsi_val = rsi(closes, 14)
    lower, mid, upper = bollinger_bands(closes, 20, 2)
    ema20 = ema(closes, 20)
    ema50 = ema(closes, 50)

    # ===== MACD ve ATR =====
    macd_line, signal_line, histogram = macd(closes)
    atr_val = atr(candles, 14)
    
    # ===== SPREAD vs ATR FILTER =====
    current_spread = last["high"] - last["low"]

    if atr_val and atr_val > 0:
        spread_atr_ratio = current_spread / atr_val

        if spread_atr_ratio > 0.48:
            return None, f"{symbol} spread ATR'e göre pahalı"
            
    # ATR güvenlik kontrolü
    if atr_val is None:
        return None, f"{symbol} ATR hesaplanamadı"
# spread filtresi
    spread = last["high"] - last["low"]

    if atr_val and spread > atr_val * 2:
        return None, f"{symbol} spread çok yüksek"

    # displacement kontrolü
    current_range = candles[-1]["high"] - candles[-1]["low"]
    strong_move = current_range > atr_val * 0.8

    if current_range > atr_val * 2.5:
        return None, f"{symbol} news spike volatility"
    # candle range kontrolü
    last_range = candles[-1]["high"] - candles[-1]["low"]
    prev_range = candles[-2]["high"] - candles[-2]["low"]

    # Liquidity Sweep
    prev_high = candles[-2]["high"]
    prev_low = candles[-2]["low"]

    last_high = candles[-1]["high"]
    last_low = candles[-1]["low"]
    last_close = candles[-1]["close"]

    # düşük volatilite filtresi
    if last_range < atr_val * 0.20 and prev_range < atr_val * 0.20:
        return None, f"{symbol} volatilite düşük"

    if upper is None or lower is None:
        return None, f"{symbol} bollinger hesaplanamadı"

    score_long = 0
    score_short = 0

    reasons_long = []
    reasons_short = []

    # TREND REGIME FILTER
    bb_range = (upper - lower)
    bb_pos = (price - lower) / bb_range if bb_range != 0 else 0.5
    atr_ratio = atr_val / price if price != 0 else 0

    momentum_up = closes[-1] > closes[-2] and closes[-2] > closes[-3]
    momentum_down = closes[-1] < closes[-2] and closes[-2] < closes[-3]

    pd_zone = premium_discount_zone(candles)
    squeeze = atr_squeeze(candles, atr_val)
    
    # ================= LONG =================

    if rsi_val <= 32:
        score_long += 18
    elif rsi_val <= 36:
        score_long += 12

    if price <= lower * 1.003:
        score_long += 12
    elif bb_pos <= 0.20:
        score_long += 8
        reasons_long.append("Band altına yakın")

    if ema20 > ema50:
        score_long += 8
        reasons_long.append("EMA trend yukarı")

    if histogram is not None and histogram > 0:
        score_long += 6
        reasons_long.append("MACD pozitif")

    if atr_ratio >= 0.0025:
        score_long += 10
        reasons_long.append("Volatilite yeterli")

    if atr_ratio >= 0.0040:
        score_long += 5
        reasons_long.append("Volatilite güçlü")

    if closes[-1] > closes[-2]:
        score_long += 4
        reasons_long.append("Son mum toparlanıyor")

    if momentum_up:
        score_long += 8
        reasons_long.append("Momentum yukarı")

    if liquidity_sweep_long(candles):
        score_long += 18
        reasons_long.append("Likidite sweep long")

    if false_breakout_bearish(candles):
        score_long += 10
        reasons_long.append("Fake breakout aşağı")

    if volatility_expansion(candles, atr_val):
        score_long += 8
        reasons_long.append("Volatilite patlaması")

    if squeeze:
        score_long += 6
        reasons_long.append("ATR squeeze breakout")

    if displacement_bullish(candles):
        score_long += 16
        reasons_long.append("Bullish displacement")

    if pd_zone == "DISCOUNT":
        score_long += 12
        reasons_long.append("Discount zone")

    if trend_1h == "UP":
        score_long += 10
        reasons_long.append("1H trend yukarı")

    # ================= SHORT =================

    if rsi_val >= 68:
        score_short += 18
        reasons_short.append("RSI güçlü tepe")
    elif rsi_val >= 64:
        score_short += 12
        reasons_short.append("RSI tepe bölgesi")

    if price >= upper * 0.997:
        score_short += 12
        reasons_short.append("Üst Bollinger teması")
    elif bb_pos >= 0.80:
        score_short += 8
        reasons_short.append("Band üstüne yakın")

    if ema20 < ema50:
        score_short += 8
        reasons_short.append("EMA trend aşağı")

    if histogram is not None and histogram < 0:
        score_short += 6
        reasons_short.append("MACD negatif")

    if atr_ratio >= 0.0025:
        score_short += 10
        reasons_short.append("Volatilite yeterli")

    if atr_ratio >= 0.0040:
        score_short += 5
        reasons_short.append("Volatilite güçlü")

    if closes[-1] < closes[-2]:
        score_short += 4
        reasons_short.append("Son mum zayıf")

    if momentum_down:
        score_short += 8
        reasons_short.append("Momentum aşağı")

    if liquidity_sweep_short(candles):
        score_short += 18
        reasons_short.append("Likidite sweep short")

    if false_breakout_bullish(candles):
        score_short += 10
        reasons_short.append("Fake breakout yukarı")

    if volatility_expansion(candles, atr_val):
        score_short += 8
        reasons_short.append("Volatilite patlaması")

    if squeeze:
        score_short += 6
        reasons_short.append("ATR squeeze breakout")

    if displacement_bearish(candles):
        score_short += 16
        reasons_short.append("Bearish displacement")

    if pd_zone == "PREMIUM":
        score_short += 12
        reasons_short.append("Premium zone")

    if trend_1h == "DOWN":
        score_short += 10
        reasons_short.append("1H trend aşağı")

    direction = None
    score = 0
    reasons = []
    if regime == "RANGE" and abs(score_long - score_short) < 10:
        return None, f"{symbol} range market kararsız"

    if score_long >= SCORE_THRESHOLD and score_long > score_short:
        direction = "BUY"
        score = score_long
        reasons = reasons_long

    elif score_short >= SCORE_THRESHOLD and score_short > score_long:
        direction = "SELL"
        score = score_short
        reasons = reasons_short

    else:
        debug = (
            f"{symbol} setup yok | "
            f"LONG={score_long} SHORT={score_short} "
            f"RSI={rsi_val:.2f} ATR%={(atr_ratio * 100):.2f} "
            f"Price={format_price(price)}"
        )
        return None, debug

    # =========================
    # CANDLE MANIPULATION FILTER
    # =========================

    open_p = last["open"]
    close_p = last["close"]
    high_p = last["high"]
    low_p = last["low"]

    body = abs(close_p - open_p)
    range_candle = high_p - low_p

    if range_candle == 0:
        return None, f"{symbol} candle range sıfır"

    wick = range_candle - body

    if wick > body * 1.5:
        return None, f"{symbol} wick manipulation"

    candle_strength = body / range_candle

    if candle_strength < 0.35:
        return None, f"{symbol} weak candle"

    if direction == "BUY":
        sl = price - atr_val * 1.5
        tp = price + atr_val * 3.0
    else:
        sl = price + atr_val * 1.5
        tp = price - atr_val * 3.0
        
    # ===== TP DISTANCE FILTER =====
    tp_distance = abs(tp - price)

    current_spread = last["high"] - last["low"]

    if tp_distance < current_spread * 3:
        return None, f"{symbol} TP mesafesi spread'e göre çok dar"
        
    signal = {
        "symbol": symbol,
        "direction": direction,
        "regime": regime,
        "score": score,
        "price": price,
        "sl": sl,
        "tp": tp,
        "rsi": rsi_val,
        "atr_ratio": atr_ratio,
        "reasons": reasons,
    }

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






