"""Forex AI Analyst V2 entry point â€” analysis only, never order execution."""

from scanner import main


if __name__ == "__main__":
    import os
    previous_mode=os.environ.get("V3_INSTRUMENT_STRATEGIES_ENABLED")
    split_defaults={"ANALYSIS_PROVIDER_SPLIT_ENABLED":"true",
                    "YFINANCE_MAX_WORKERS":"2","YFINANCE_BATCH_SIZE":"6",
                    "YF_RATE_LIMIT_CIRCUIT_SECONDS":"900"}
    previous_split={key:os.environ.get(key) for key in split_defaults}
    for key,value in split_defaults.items():os.environ.setdefault(key,value)
    os.environ.setdefault("V3_INSTRUMENT_STRATEGIES_ENABLED","true")
    try:
        main()
    finally:
        for key,value in previous_split.items():
            if value is None:os.environ.pop(key,None)
            else:os.environ[key]=value
        if previous_mode is None:
            os.environ.pop("V3_INSTRUMENT_STRATEGIES_ENABLED",None)
        else:
            os.environ["V3_INSTRUMENT_STRATEGIES_ENABLED"]=previous_mode

