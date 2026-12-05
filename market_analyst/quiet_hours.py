"""Istanbul paper worker rest periods."""
from datetime import timedelta
from zoneinfo import ZoneInfo


def quiet_seconds(now):
    local = now.astimezone(ZoneInfo("Europe/Istanbul"))
    if local.weekday() < 5 and local.hour >= 2:
        return 0
    wake = local.replace(hour=2, minute=0, second=0, microsecond=0)
    if local.weekday() >= 5:
        wake += timedelta(days=7-local.weekday())
    return (wake-local).total_seconds()
