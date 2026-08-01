from money_manager import calculate_position_size


def build_trade_plan(signal):

    if signal is None:
        return None

    money = calculate_position_size(
        symbol=signal["symbol"],
        entry=signal["price"],
        sl=signal["sl"]
    )

    if money is None:
        return None

    signal["money"] = money

    return signal
