from trade_logger import has_open_trade
from config import SCORE_THRESHOLD


def validate_signal(signal):

    # Aynı sembolde açık işlem
    if has_open_trade(signal["symbol"]):
        return False, "Open trade"

    # Minimum skor
    if signal["score"] < SCORE_THRESHOLD:
        return False, "Score düşük"

    # Minimum RR
    if signal["rr"] < 1.5:
        return False, "RR düşük"

    # ATR çok düşük
    print(
        f"DEBUG ATR FILTER -> "
        f"{signal['symbol']} | "
        f"ATR%={signal['atr_ratio'] * 100:.3f}%"
    )

    if signal["atr_ratio"] < 0.0025:
        return False, "ATR düşük"

    # Sebep sayısı
    if len(signal["reasons"]) < 4:
        return False, "Yetersiz konfluens"

    return True, "OK"
