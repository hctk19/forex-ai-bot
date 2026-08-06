from trend_engine import get_market_trend
from stop_engine import calculate_stop
from ai_score_engine import ai_score
from position_manager import build_position_plan
from utils import format_price, log
from money_manager import calculate_position_size
from indicators import (
    ema,
    bollinger_bands,
    rsi,
    macd,
    atr,
)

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

from config import *
from data_provider import fetch_ohlc

def market_regime(candles):

    if len(candles) < 60:
        return "UNKNOWN"

    closes = [c["close"] for c in candles]

    ema50_val = ema(closes, 50)
    ema200_val = ema(closes, 200)

    if ema50_val is None or ema200_val is None:
        return "UNKNOWN"

    diff = abs(ema50_val - ema200_val) / ema200_val

    if diff > 0.0025:
        return "TREND"
    else:
        return "RANGE"

    
def premium_discount_zone(candles, lookback=50):

    if len(candles) < lookback:
        return None

    highs = [c["high"] for c in candles[-lookback:]]
    lows = [c["low"] for c in candles[-lookback:]]

    range_high = max(highs)
    range_low = min(lows)

    equilibrium = (range_high + range_low) / 2

    price = candles[-1]["close"]

    if price < equilibrium:
        return "DISCOUNT"
    else:
        return "PREMIUM"
def analyze_symbol(symbol: str):
    candles = fetch_ohlc(symbol)
    trend = get_market_trend(symbol)
    trend_strength = trend.get("strength", 0)
    
    if not candles or len(candles) < 50:
        return None, f"{symbol} veri yetersiz"

    closes = [c["close"] for c in candles]

    last = candles[-2]
    
    price = last["close"]
    log(
        f"{symbol} | "
        f"Last Close={candles[-2]['close']:.5f} | "
        f"Current Close={candles[-1]['close']:.5f}"
    )
    # ===== MARKET REGIME =====
    regime = market_regime(candles)

    if regime == "UNKNOWN":
        return None, f"{symbol} regime belirlenemedi"

    
    trend_1h = trend.get("1h", "neutral")
    trend_4h = trend.get("4h", "neutral")

    # ===== İNDİCATORLAR =====
    rsi_val = rsi(closes, 14)
    lower, mid, upper = bollinger_bands(closes, 20, 2)
    ema20 = ema(closes, 20)
    ema50 = ema(closes, 50)

    # ===== MACD ve ATR =====
    _, _, histogram = macd(closes)
    atr_val = atr(candles, 14)
    
    # ===== CANDLE RANGE FILTER =====
    current_range = last["high"] - last["low"]

    if atr_val and atr_val > 0:

        range_atr_ratio = current_range / atr_val

        if regime == "TREND":
            max_range_ratio = 1.80
        else:
            max_range_ratio = 1.50

        log(
            f"{symbol} | "
            f"Range={current_range:.5f} | "
            f"ATR={atr_val:.5f} | "
            f"Ratio={range_atr_ratio:.2f} | "
            f"Limit={max_range_ratio:.2f} | "
            f"Regime={regime}"
        )

        if range_atr_ratio > max_range_ratio:
            return None, (
                f"{symbol} mum aralığı aşırı yüksek "
                f"({range_atr_ratio:.2f} ATR)"
            )
    # ATR güvenlik kontrolü
    if atr_val is None:
        return None, f"{symbol} ATR hesaplanamadı"
# spread filtresi
    
    # displacement kontrolü
    current_range = last["high"] - last["low"]

    if current_range > atr_val * 2.5:
        log(f"{symbol} ELENDI -> news spike volatility")
        return None, f"{symbol} news spike volatility"
    # candle range kontrolü
    last_range = last["high"] - last["low"]
    prev_range = candles[-3]["high"] - candles[-3]["low"]


    # düşük volatilite filtresi
    if last_range < atr_val * 0.20 and prev_range < atr_val * 0.20:
        log(f"{symbol} ELENDI -> volatilite düşük")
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

    if rsi_val <= 34:
        score_long += ai_score("RSI", regime)

    elif rsi_val <= 40:
        score_long += ai_score("RSI", regime) - 3

    if price <= lower * 1.003:
        score_long += 12

    elif bb_pos <= 0.20:
        score_long += 8
        reasons_long.append("Band altına yakın")

    if ema20 > ema50:
        score_long += ai_score("EMA", regime)
        reasons_long.append("EMA trend yukarı")

    if histogram is not None and histogram > 0:
        score_long += ai_score("MACD", regime)
        reasons_long.append("MACD pozitif")

    if atr_ratio >= 0.0025:
        score_long += ai_score("ATR", regime)
        reasons_long.append("Volatilite yeterli")

    if atr_ratio >= 0.0040:
        score_long += 5
        reasons_long.append("Volatilite güçlü")

    if closes[-1] > closes[-2]:
        score_long += 4
        reasons_long.append("Son mum toparlanıyor")

    if momentum_up:
        score_long += ai_score("MOMENTUM", regime)
        reasons_long.append("Momentum yukarı")

    if liquidity_sweep_long(candles):
        score_long += ai_score("LIQUIDITY", regime)
        reasons_long.append("Likidite sweep long")

    if false_breakout_bearish(candles):
        score_long += ai_score("FALSE_BREAKOUT", regime)
        reasons_long.append("Fake breakout aşağı")

    if volatility_expansion(candles, atr_val):
        score_long += ai_score("VOLATILITY", regime)
        reasons_long.append("Volatilite patlaması")

    if squeeze:
        score_long += ai_score("SQUEEZE", regime)
        reasons_long.append("ATR squeeze breakout")

    if displacement_bullish(candles):
        score_long += ai_score("DISPLACEMENT", regime)
        reasons_long.append("Bullish displacement")

    if pd_zone == "DISCOUNT":
        score_long += ai_score("PD_ZONE", regime)
        reasons_long.append("Discount zone")

    if trend_1h == "bullish":
        score_long += ai_score("TREND_1H", regime)
        reasons_long.append("1H Bullish")

    if trend_4h == "bullish":
        score_long += ai_score("TREND_4H", regime)
        reasons_long.append("4H Bullish")

    if trend_strength >= 70:
        score_long += ai_score("TREND_STRENGTH", regime)
        reasons_long.append("Güçlü ana trend")
        
    # ================= SHORT =================

    if rsi_val >= 66:
        score_short += ai_score("RSI", regime)
        reasons_short.append("RSI güçlü tepe")

    elif rsi_val >= 60:
        score_short += ai_score("RSI", regime) - 3
        reasons_short.append("RSI tepe bölgesi")

    if price >= upper * 0.997:
        score_short += 12
        reasons_short.append("Üst Bollinger teması")

    elif bb_pos >= 0.80:
        score_short += 8
        reasons_short.append("Band üstüne yakın")

    if ema20 < ema50:
        score_short += ai_score("EMA", regime)
        reasons_short.append("EMA trend aşağı")

    if histogram is not None and histogram < 0:
        score_short += ai_score("MACD", regime)
        reasons_short.append("MACD negatif")

    if atr_ratio >= 0.0025:
        score_short += ai_score("ATR", regime)
        reasons_short.append("Volatilite yeterli")

    if atr_ratio >= 0.0040:
        score_short += 5
        reasons_short.append("Volatilite güçlü")

    if closes[-1] < closes[-2]:
        score_short += 4
        reasons_short.append("Son mum zayıf")

    if momentum_down:
        score_short += ai_score("MOMENTUM", regime)
        reasons_short.append("Momentum aşağı")

    if liquidity_sweep_short(candles):
        score_short += ai_score("LIQUIDITY", regime)
        reasons_short.append("Likidite sweep short")

    if false_breakout_bullish(candles):
        score_short += ai_score("FALSE_BREAKOUT", regime)
        reasons_short.append("Fake breakout yukarı")

    if volatility_expansion(candles, atr_val):
        score_short += ai_score("VOLATILITY", regime)
        reasons_short.append("Volatilite patlaması")

    if squeeze:
        score_short += ai_score("SQUEEZE", regime)
        reasons_short.append("ATR squeeze breakout")

    if displacement_bearish(candles):
        score_short += ai_score("DISPLACEMENT", regime)
        reasons_short.append("Bearish displacement")

    if pd_zone == "PREMIUM":
        score_short += ai_score("PD_ZONE", regime)
        reasons_short.append("Premium zone")

    if trend_1h == "bearish":
        score_short += ai_score("TREND_1H", regime)
        reasons_short.append("1H Bearish")

    if trend_4h == "bearish":
        score_short += ai_score("TREND_4H", regime)
        reasons_short.append("4H Bearish")

    if trend_strength >= 70:
        score_short += ai_score("TREND_STRENGTH", regime)
        reasons_short.append("Güçlü ana trend")

    log(
        f"{symbol} | "
        f"LONG={score_long} -> {reasons_long} | "
        f"SHORT={score_short} -> {reasons_short}"
    )
    direction = None
    score = 0
    reasons = []

    if regime == "RANGE" and abs(score_long - score_short) < 10:
        log(f"{symbol} ELENDI -> range market kararsız")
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
        log(f"ELENDI -> {debug}")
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

    upper_wick = high_p - max(open_p, close_p)
    lower_wick = min(open_p, close_p) - low_p

    # Manipülasyon filtresi
    if direction == "BUY":
        if upper_wick > body * 3.5:
            return None, (
                f"{symbol} üst fitil manipülasyonu"
            )

    else:
        if lower_wick > body * 3.5:
            return None, (
                f"{symbol} alt fitil manipülasyonu"
            )

    candle_strength = body / range_candle

    if regime == "TREND":
        min_body_ratio = 0.25
    else:
        min_body_ratio = 0.20

    if candle_strength < min_body_ratio:
        return None, (
            f"{symbol} weak candle "
            f"({candle_strength:.2f})"
        )

    # =========================
    # DYNAMIC ATR MULTIPLIER
    # =========================

    if "XAU" in symbol or "XAG" in symbol:
        atr_multiplier = 1.3

    elif symbol in ["WTI", "BRENT"]:
        atr_multiplier = 1.2

    elif any(x in symbol for x in [
        "US30",
        "NAS100",
        "SPX500",
        "GER40",
        "UK100",
        "JPN225"
    ]):
        atr_multiplier = 1.8

    elif regime == "TREND":
        atr_multiplier = 1.2

    else:
        atr_multiplier = 1.0


    if direction == "BUY":
        sl = price - atr_val * atr_multiplier
    else:
        sl = price + atr_val * atr_multiplier

    log(
        f"{symbol} | "
        f"ATR={atr_val:.5f} | "
        f"ATRx={atr_multiplier:.2f} | "
        f"SL Distance={abs(price-sl):.5f}"
    )

    signal_tmp = {
        "direction": direction,
        "sl": sl
    }

    sl = calculate_stop(signal_tmp, candles)

    risk = abs(price - sl)

    RR = 2.2

    if direction == "BUY":
        tp = price + risk * RR
    else:
        tp = price - risk * RR
        
    # ===== TP DISTANCE FILTER =====
    tp_distance = abs(tp - price)

    current_range = last["high"] - last["low"]

    # TP en az ATR'nin %60'ı kadar uzakta olmalı
    min_tp_distance = max(current_range * 2.0, atr_val * 0.60)

    if tp_distance < min_tp_distance:
        log(f"{symbol} ELENDI -> TP çok yakın")
        return None, (
            f"{symbol} TP çok yakın "
            f"(TP={tp_distance:.5f} Min={min_tp_distance:.5f})"
        )

    lot_info = calculate_position_size(
        symbol,
        price,
        sl
    )
    position = build_position_plan(
        price,
        sl,
        direction
    )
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

        "lot": lot_info["lot"],
        "risk_amount": lot_info["risk_amount"],
        "reward_amount": lot_info["reward_amount"],
        "rr": lot_info["rr"],

        "tp1": position["tp1"],
        "tp2": position["tp2"],
        "break_even": position["break_even_after_tp1"],
        "close_percent": position["close_percent_tp1"],
        "trailing": position["trail_after_tp1"]
    }

    return signal, (
        f"{symbol} sinyal bulundu | "
        f"{direction} | skor={score}"
    )
