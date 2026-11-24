"""Forex AI Analyst V2 entry point — analysis only, never order execution."""

from scanner import main


if __name__ == "__main__":
    import os
    previous_mode=os.environ.get("V3_INSTRUMENT_STRATEGIES_ENABLED")
    os.environ.setdefault("V3_INSTRUMENT_STRATEGIES_ENABLED","true")
    try:
        main()
    finally:
        if previous_mode is None:
            os.environ.pop("V3_INSTRUMENT_STRATEGIES_ENABLED",None)
        else:
            os.environ["V3_INSTRUMENT_STRATEGIES_ENABLED"]=previous_mode
