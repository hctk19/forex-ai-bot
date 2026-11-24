"""Forex AI Analyst V2 entry point — analysis only, never order execution."""

from scanner import main


if __name__ == "__main__":
    import os
    os.environ.setdefault("V3_INSTRUMENT_STRATEGIES_ENABLED","true")
    main()
