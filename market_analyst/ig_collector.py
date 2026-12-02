"""Independent, demo-only IG candle collector for the shared PostgreSQL archive."""
import logging
import os
import signal
import threading

from .ig_provider import IGMarketDataProvider


def collect(provider, stop):
    if provider.environment != "DEMO" or not provider.configured:
        raise RuntimeError("IG demo credentials required")
    if not provider.candle_store.database_url or provider.candle_store.backend != "postgres":
        raise RuntimeError("Collector requires a reachable shared PostgreSQL archive")
    try:
        if not provider.stream.start():
            raise RuntimeError("IG demo stream failed to start")
        stop.wait()
    finally:
        provider.shutdown()


def main():
    logging.basicConfig(level=logging.INFO)
    if os.getenv("IG_ENVIRONMENT", "DEMO").strip().upper() != "DEMO":
        raise RuntimeError("Collector requires IG_ENVIRONMENT=DEMO")
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    collect(IGMarketDataProvider(environment="DEMO"), stop)


if __name__ == "__main__":
    main()
