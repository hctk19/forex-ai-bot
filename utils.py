def format_price(p):
    if p >= 1000:
        return f"{p:.2f}"
    if p >= 100:
        return f"{p:.3f}"
    if p >= 1:
        return f"{p:.5f}"
    return f"{p:.6f}"
