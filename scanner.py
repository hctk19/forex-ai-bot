from telegram_utils import send_telegram, build_message
from utils import log
from calendar_engine import fetch_economic_calendar, news_block_for_symbol
import time
import traceback
from datetime import datetime

from config import *
from signal_engine import analyze_symbol
from news_engine import (
    analyze_news,
    fetch_general_market_news,
    build_market_theme_state,
    apply_news_bias_to_signal,
)
from risk_engine import calculate_risk
from trade_logger import log_trade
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

                # signal = apply_news_bias_to_signal(signal, theme_state)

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
