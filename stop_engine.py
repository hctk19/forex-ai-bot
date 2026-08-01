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

        stop = min(
            signal["sl"],
            swing - atr_value * 0.30
        )

    else:

        swing = max(
            c["high"]
            for c in candles[-10:]
        )

        stop = max(
            signal["sl"],
            swing + atr_value * 0.30
        )

    return round(stop, 5)
