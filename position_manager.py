def build_position_plan(entry, sl, direction, rr=2.2):

    risk = abs(entry - sl)

    if direction == "BUY":

        tp1 = entry + risk
        tp2 = entry + risk * rr

    else:

        tp1 = entry - risk
        tp2 = entry - risk * rr

    return {
        "entry": entry,
        "sl": sl,
        "tp1": tp1,
        "tp2": tp2,
        "break_even_after_tp1": True,
        "close_percent_tp1": 50,
        "trail_after_tp1": True
    }
