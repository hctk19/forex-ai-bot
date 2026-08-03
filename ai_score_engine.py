AI_SCORES = {

    "TREND": {

        "RSI": 8,
        "EMA": 15,
        "MACD": 12,
        "ATR": 8,
        "MOMENTUM": 12,
        "LIQUIDITY": 18,
        "DISPLACEMENT": 16,
        "FALSE_BREAKOUT": 10,
        "VOLATILITY": 10,
        "SQUEEZE": 8,
        "PD_ZONE": 12,
        "TREND_1H": 8,
        "TREND_4H": 15,
        "TREND_STRENGTH": 12
    },

    "RANGE": {

        "RSI": 18,
        "EMA": 4,
        "MACD": 5,
        "ATR": 6,
        "MOMENTUM": 5,
        "LIQUIDITY": 18,
        "DISPLACEMENT": 10,
        "FALSE_BREAKOUT": 14,
        "VOLATILITY": 5,
        "SQUEEZE": 10,
        "PD_ZONE": 18,
        "TREND_1H": 4,
        "TREND_4H": 6,
        "TREND_STRENGTH": 4
    }

}


def ai_score(feature, regime):

    regime = regime.upper()

    if regime not in AI_SCORES:
        regime = "TREND"

    return AI_SCORES[regime].get(feature, 0)
