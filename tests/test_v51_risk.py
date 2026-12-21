import json

import pytest

from market_analyst.v51_risk import SPEC_KEY, assess


# Synthetic contract fixtures. No fallback price or tick assumptions.
SPEC = dict(tick_size=.01, usd_loss_per_tick_one_lot=10,
            usd_profit_per_tick_one_lot=9, minimum_lot=.01, lot_step=.01)


def configure(monkeypatch, spec):
    monkeypatch.setenv(SPEC_KEY, json.dumps({"USD/JPY": spec}))


def run(**kwargs):
    params = dict(symbol="USD/JPY", side="BUY", entry=160, stop=159.52,
                  target=161.02, friction=.02, equity=1000)
    result = assess(**dict(params, **kwargs))
    json.dumps(result, allow_nan=False)
    return result


@pytest.mark.parametrize("override", [{}, dict(side="SELL", stop=160.48, target=158.98)])
def test_cap_inclusive_friction_once_distinct_profit_ticks(monkeypatch, override):
    configure(monkeypatch, SPEC)
    r = run(**override)
    assert r["status"] == "PASS"
    assert r["stop_usd"] == r["budget_usd"] == 5
    assert r["target_usd"] == 9
    assert not r["costs_verified"]


def test_cap_checked_before_rounding(monkeypatch):
    configure(monkeypatch, SPEC)
    r = run(equity=999.99)
    assert r["reason"] == "USD_RISK_CAP_EXCEEDED"
    assert r["status"] == "REJECT"
    assert r["stop_usd"] > r["budget_usd"]


def test_same_quote_different_contract_changes_dollar_risk(monkeypatch):
    index = dict(SPEC, usd_loss_per_tick_one_lot=240)
    monkeypatch.setenv(SPEC_KEY, json.dumps({"NAS100": index, "USD/JPY": SPEC}))
    assert run()["stop_usd"] == 5
    r = run(symbol="NAS100")
    assert r["stop_usd"] == 120
    assert r["status"] == "REJECT"


@pytest.mark.parametrize("symbol", ["USD/JPY", "EUR/USD", "NAS100", "XAU/USD"])
def test_no_inferred_contract(monkeypatch, symbol):
    monkeypatch.delenv(SPEC_KEY, raising=False)
    r = run(symbol=symbol)
    assert r["status"] == "UNKNOWN"
    assert r["stop_usd"] is r["target_usd"] is None


@pytest.mark.parametrize("field", list(SPEC))
def test_missing_field_is_unverified(monkeypatch, field):
    configure(monkeypatch, {k: v for k, v in SPEC.items() if k != field})
    r = run()
    assert r["status"] == "UNKNOWN"
    assert r["missing_fields"] == [field]


@pytest.mark.parametrize("raw", ["invalid", "null", "[]", '{"USD/JPY":1}'])
def test_invalid_spec_document(monkeypatch, raw):
    monkeypatch.setenv(SPEC_KEY, raw)
    assert run()["status"] == "UNKNOWN"


@pytest.mark.parametrize("value", [0, -1, True, "1", float("nan"), float("inf"), 1e-320])
def test_invalid_tick_or_overflow_is_json_safe(monkeypatch, value):
    configure(monkeypatch, dict(SPEC, tick_size=value))
    assert run()["status"] == "UNKNOWN"


@pytest.mark.parametrize("minimum,step,status", [(.02, .01, "REJECT"), (.003, .002, "REJECT"),
                                                (.004, .002, "PASS")])
def test_minimum_and_grid(monkeypatch, minimum, step, status):
    configure(monkeypatch, dict(SPEC, minimum_lot=minimum, lot_step=step))
    assert run()["status"] == status


@pytest.mark.parametrize("override", [dict(side="WAIT"), dict(side="SELL"), dict(stop=160),
                                      dict(target=160.01), dict(friction=-.02), dict(equity=True),
                                      dict(entry=float("inf")), dict(stop=float("nan"))])
def test_bad_input_cannot_pass(monkeypatch, override):
    configure(monkeypatch, SPEC)
    assert run(**override)["status"] == "REJECT"
