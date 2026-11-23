"""Cost evidence never submits orders, invents a request quote or alters PAPER history."""
from datetime import UTC,datetime,timedelta
from types import SimpleNamespace as NS
from unittest.mock import Mock
import json,sqlite3
import pytest
from market_analyst.execution_costs import (
    build_demo_receipts,import_receipt_file,receipt_summary,commission_schedule)
from market_analyst.paper_costs import normalize_quote
from test_independent_family_strategies import snapshot,NOW

def terminal(side="BUY",mode=0,commission=-.3):
    at=NOW-timedelta(seconds=1)
    deal=NS(ticket=101,order=201,type=0 if side=="BUY" else 1,symbol="NAS100",
        time_msc=int(NOW.timestamp()*1000),price=101.02 if side=="BUY" else 100.98,
        volume=.1,commission=commission,fee=-.02,swap=-.01)
    order=NS(ticket=201,type=deal.type,time_setup_msc=int(at.timestamp()*1000))
    return NS(ACCOUNT_TRADE_MODE_DEMO=0,DEAL_TYPE_BUY=0,DEAL_TYPE_SELL=1,
        ORDER_TYPE_BUY=0,ORDER_TYPE_SELL=1,account_info=Mock(return_value=NS(
        trade_mode=mode,currency="USD",server="IG-Demo",login=123)),
        history_deals_get=Mock(return_value=[deal]),history_orders_get=Mock(return_value=[order]),
        order_send=Mock(side_effect=AssertionError("must not submit orders")))

def request(side="BUY"):
    return dict(order=201,symbol="NAS100",side=side,
        at=(NOW-timedelta(seconds=1.5)).isoformat(),bid=100.99,ask=101.01)

def export(mt5,requests=()):
    return build_demo_receipts(mt5,NOW-timedelta(days=1),NOW,requests)

def test_live_account_refused_before_reading_history():
    mt5=terminal(mode=2)
    with pytest.raises(ValueError,match="DEMO_ACCOUNT"):
        export(mt5)
    mt5.history_deals_get.assert_not_called()
    mt5.order_send.assert_not_called()

@pytest.mark.parametrize("side",["BUY","SELL"])
def test_signed_slippage_requires_matching_request_and_fill(side):
    mt5=terminal(side);data=export(mt5,[request(side)])
    row=data["records"][0]
    assert row["slippage_status"]=="OBSERVED_REQUEST_TO_FILL_DIFFERENCE"
    assert row["slippage_price_units"]==pytest.approx(.01)
    assert row["commission"]==-.3 and row["fee"]==-.02
    assert "login" not in row and "server" not in row
    mt5.order_send.assert_not_called()

def test_missing_request_does_not_manufacture_zero_slippage():
    row=export(terminal())["records"][0]
    assert row["slippage_status"]=="REQUEST_QUOTE_MISSING"
    assert "slippage_price_units" not in row

@pytest.mark.parametrize("changes",[
    dict(symbol="US30"),dict(side="SELL"),dict(order=999),dict(ask=100),
    dict(at=(NOW-timedelta(seconds=10)).isoformat()),
    dict(at=(NOW+timedelta(seconds=1)).isoformat())])
def test_wrong_or_stale_quote_is_not_slippage_evidence(changes):
    q=dict(request(),**changes)
    row=export(terminal(),[q])["records"][0]
    assert row["slippage_status"]!="OBSERVED_REQUEST_TO_FILL_DIFFERENCE"

def write(tmp_path,data):
    path=tmp_path/"mt5_demo_execution_receipts.json"
    path.write_text(json.dumps(data),encoding="utf-8")
    return path

def test_import_is_idempotent_and_does_not_touch_paper_history(tmp_path):
    db=sqlite3.connect(":memory:")
    db.execute("CREATE TABLE v3_paper_trades(id INTEGER,net_r REAL)")
    db.execute("INSERT INTO v3_paper_trades VALUES(1,-1)")
    path=write(tmp_path,export(terminal(),[request()]))
    assert import_receipt_file(db,path,NOW)==dict(status="IMPORTED",imported=1)
    assert import_receipt_file(db,path,NOW)==dict(status="IMPORTED",imported=0)
    summary=receipt_summary(db)
    assert summary["fill_records"]==1
    g=summary["groups"][0]
    assert g["commission"]==-.3 and g["slippage_samples"]==1
    assert g["mean_slippage_price_units"]==pytest.approx(.01)
    assert db.execute("SELECT * FROM v3_paper_trades").fetchall()==[(1,-1.)]

@pytest.mark.parametrize("change",[
    {"account_mode":"LIVE"},{"schema_version":9},{"records":[{}]},{"records":"bad"}])
def test_invalid_file_is_rejected_atomically(tmp_path,change):
    db=sqlite3.connect(":memory:")
    data=dict(export(terminal()),**change)
    assert import_receipt_file(db,write(tmp_path,data),NOW)["status"]=="INVALID_RECEIPT_FILE"
    assert receipt_summary(db)["fill_records"]==0

def test_changed_receipt_does_not_overwrite_original(tmp_path):
    db=sqlite3.connect(":memory:")
    path=write(tmp_path,export(terminal()))
    import_receipt_file(db,path,NOW)
    path=write(tmp_path,export(terminal(commission=-999)))
    assert import_receipt_file(db,path,NOW)["status"]=="INVALID_RECEIPT_FILE"
    assert receipt_summary(db)["groups"][0]["commission"]==-.3

def test_forged_slippage_without_request_is_rejected(tmp_path):
    db=sqlite3.connect(":memory:")
    data=export(terminal())
    data["records"][0].update(slippage_status="OBSERVED_REQUEST_TO_FILL_DIFFERENCE",
        slippage_price_units=0)
    assert import_receipt_file(db,write(tmp_path,data),NOW)["status"]=="INVALID_RECEIPT_FILE"

def test_currency_and_symbols_are_not_combined_into_misleading_slippage_average(tmp_path):
    db=sqlite3.connect(":memory:")
    data=export(terminal(),[request()])
    other=dict(data["records"][0],deal=102,symbol="EURUSD",
               slippage_status="REQUEST_QUOTE_MISSING")
    data["records"].append(other)
    assert import_receipt_file(db,write(tmp_path,data),NOW)["status"]=="IMPORTED"
    summary=receipt_summary(db)
    assert len(summary["groups"])==2

def test_public_schedule_is_not_a_claim_of_settled_commission():
    raw=dict(provider="ig_market_batch",environment="DEMO",account_type="CFD")
    row=commission_schedule(raw,"NAS100")
    assert row["commission_status"]=="PUBLIC_OTC_CFD_SCHEDULE_ZERO"
    assert row["commission_price_units"]==0
    assert row["commission_settlement_verified"] is False

@pytest.mark.parametrize("change",[dict(account_type="UNKNOWN"),dict(environment="LIVE"),
                                  dict(provider="other"),dict(account_type="SPREADBET")])
def test_unverified_account_does_not_inherit_public_cfd_schedule(change):
    raw=dict(provider="ig_market_batch",environment="DEMO",account_type="CFD")
    assert commission_schedule(dict(raw,**change),"NAS100")["commission_status"]=="UNKNOWN"

def test_quote_mismatch_exposes_prices_for_diagnosis_instead_of_weakening_gate():
    q=normalize_quote(dict(bid=150,ask=151,timestamp=NOW,
        new_entry_allowed=True),snapshot(),NOW)
    assert not q["available"] and q["reason"]=="QUOTE_PRICE_FAMILY_MISMATCH"
    assert q["raw_bid"]==150 and q["reference_close"]>0

def test_official_v4_price_ladder_is_parsed_without_inventing_quotes():
    from market_analyst.ig_provider import IGMarketDataProvider,IGMarket
    ig=IGMarketDataProvider.__new__(IGMarketDataProvider)
    ig.stream=NS(dealing_status=Mock(return_value=None),reference=Mock(return_value=None))
    ig.discover_market=Mock(return_value=IGMarket("EUR/USD","EUR/USD","FX.TEST","EURUSD"))
    ig._request=Mock(return_value=dict(snapshot=dict(marketStatus="TRADEABLE",delayTime=0,
        updateTimestampUTC=NOW.timestamp()*1000,priceLadder=[dict(bid="100.79",ask="100.81")])))
    quality=ig.execution_quality(snapshot())
    assert quality.bid==100.79 and quality.ask==100.81
    assert quality.quote_timestamp==NOW and quality.delayed_price is False
    assert quality.market_open is True
    assert ig._request.call_args.kwargs["version"]=="4"

def test_receipt_diagnostics_accept_journal_string_path(tmp_path,caplog):
    import logging
    from market_analyst.agents.runtime import PaperJournal
    j=PaperJournal(str(tmp_path/"main.db"),team_lab=False)
    with caplog.at_level(logging.INFO):
        j.log_diagnostics()
    assert "V3_EXECUTION_RECEIPTS" in caplog.text
