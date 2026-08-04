from indicators import atr


def calculate_stop(signal, candles):

    direction = signal["direction"]

    atr_value = atr(candles, 14)

    if atr_value is None:
        return signal["sl"]

    if direction == "BUY":

        swing = min(
            c["low"]
            for c in candles[-10:]
        )

        swing_stop = swing - atr_value * 0.30

        # Swing stop en fazla ATR'nin %25'i kadar daha geniş olabilir
        max_allowed = signal["sl"] - atr_value * 0.25

        stop = max(
            swing_stop,
            max_allowed
        )
    else:

        swing = max(
            c["high"]
            for c in candles[-10:]
        )

        swing_stop = swing + atr_value * 0.30

        # Swing stop en fazla ATR'nin %25'i kadar daha geniş olabilir
        max_allowed = signal["sl"] + atr_value * 0.25

        stop = min(
            swing_stop,
            max_allowed
        )
    return round(stop, 5)
