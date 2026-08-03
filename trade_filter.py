from trade_logger import has_open_trade


def validate_signal(signal):

    # Aynı sembolde açık işlem
    if has_open_trade(signal["symbol"]):
        return False, "Open trade"

    # Minimum skor
    if signal["score"] < 70:
        return False, "Score düşük"

    # Minimum RR
    if signal["rr"] < 2.0:
        return False, "RR düşük"

    # ATR çok düşük
    if signal["atr_ratio"] < 0.0025:
        return False, "ATR düşük"

    # Sebep sayısı
    if len(signal["reasons"]) < 5:
        return False, "Yetersiz konfluens"

    return True, "OK"
