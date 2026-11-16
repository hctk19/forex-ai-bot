"""Read-only DEMO account exporter. No order_send/login/password operations.

Run on the Windows machine with an already connected MT5 DEMO terminal.
MetaQuotes API docs: https://www.mql5.com/en/docs/python_metatrader5/mt5ordercalcprofit_py
Local private config: {"symbols": {"EUR/USD": {"broker_symbol": "EURUSD",
"price_family_verified": true, "costs_verified": true,
"estimated_slippage": <verified price-unit estimate>,
"extra_cost_price_units": <verified price-unit estimate>}}}
"""
import argparse
from datetime import UTC, datetime
import json
from math import isfinite
import os
from pathlib import Path


def build_snapshot(mt5, config, now):
    account = mt5.account_info()
    if account is None or account.trade_mode != mt5.ACCOUNT_TRADE_MODE_DEMO:
        raise ValueError('A connected MT5 DEMO account is required; no account was changed.')
    if not isfinite(account.equity) or account.equity <= 0 or not account.currency:
        raise ValueError('Account equity/currency unavailable')
    instruments = {}
    for symbol, settings in config['symbols'].items():
        if settings.get('costs_verified') is not True or settings.get('price_family_verified') is not True:
            raise ValueError('Explicit cost and price-family verification required')
        name = settings['broker_symbol']
        info, tick = mt5.symbol_info(name), mt5.symbol_info_tick(name)
        if info is None or tick is None:
            raise ValueError('Instrument data unavailable; select the exact symbol in Market Watch')
        if not 0 <= now.timestamp()-tick.time <= 60:
            raise ValueError('Fresh broker quote required')
        volume, step = info.volume_min, info.trade_tick_size
        if not all(isfinite(v) and v > 0 for v in
                   (volume, step, tick.bid, tick.ask, info.volume_max, info.volume_step)) or tick.ask < tick.bid:
            raise ValueError('Invalid contract data')
        # Calculate account-currency losses for a valid minimum volume, then
        # normalize to one MT5 lot and one price unit. No order is submitted.
        buy = mt5.order_calc_profit(mt5.ORDER_TYPE_BUY, name, volume, tick.ask, tick.ask-step)
        sell = mt5.order_calc_profit(mt5.ORDER_TYPE_SELL, name, volume, tick.bid, tick.bid+step)
        if any(v is None or not isfinite(v) or v >= 0 for v in (buy, sell)):
            raise ValueError('Broker profit calculation unavailable')
        costs = {k: float(settings[k]) for k in ('estimated_slippage', 'extra_cost_price_units')}
        if not all(isfinite(v) and v >= 0 for v in costs.values()):
            raise ValueError('Invalid cost estimates')
        instruments[symbol] = dict(verified=True, source='MT5 DEMO read-only contract calculation',
            observed_at=now.isoformat(), value_currency=account.currency,
            value_per_price_unit=max(abs(buy), abs(sell))/(volume*step),
            quantity_unit='MT5_LOT', quantity_step=info.volume_step,
            minimum_quantity=volume, maximum_quantity=info.volume_max,
            reference_bid=tick.bid, reference_ask=tick.ask,
            price_family_verified=True, costs_verified=True, **costs)
    if not instruments:
        raise ValueError('No verified symbol mappings')
    return dict(verified=True, source='MT5 DEMO account read-only', observed_at=now.isoformat(),
                equity=account.equity, account_currency=account.currency, instruments=instruments)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True)
    parser.add_argument('--output', required=True)
    args = parser.parse_args()
    import MetaTrader5 as mt5  # Optional Windows dependency; not installed on Render.
    if not mt5.initialize():
        raise SystemExit('MT5 connection unavailable')
    try:
        config = json.loads(Path(args.config).read_text(encoding='utf-8'))
        data = build_snapshot(mt5, config, datetime.now(UTC))
        output = Path(args.output).resolve()
        output.parent.mkdir(parents=True, exist_ok=True)
        temporary = output.with_suffix(output.suffix+'.tmp')
        temporary.write_text(json.dumps(data, allow_nan=False), encoding='utf-8')
        os.replace(temporary, output)
        print('DEMO risk snapshot written; no broker order submitted.')
    finally:
        mt5.shutdown()


if __name__ == '__main__':
    main()
