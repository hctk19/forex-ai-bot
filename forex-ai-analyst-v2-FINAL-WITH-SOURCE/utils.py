from datetime import datetime
from zoneinfo import ZoneInfo

TR_TZ = ZoneInfo("Europe/Istanbul")


def log(msg: str):
    now = datetime.now(TR_TZ).strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{now} TRT] {msg}", flush=True)


def format_price(p):
    if p >= 1000:
        return f"{p:.2f}"
    if p >= 100:
        return f"{p:.3f}"
    if p >= 1:
        return f"{p:.5f}"
    return f"{p:.6f}"
