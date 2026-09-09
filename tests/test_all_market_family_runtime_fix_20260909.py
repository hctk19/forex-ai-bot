from market_analyst.decision import _is_m5_reference_source


def test_m5_reference_source_accepts_provider_label_variants():
    assert _is_m5_reference_source("M5 kapanmış mum")
    assert _is_m5_reference_source("5m kapanmış mum")
    assert _is_m5_reference_source("5M completed close")
    assert _is_m5_reference_source("m5 completed close")
    assert not _is_m5_reference_source("M15 kapanmış mum")
    assert not _is_m5_reference_source("1h kapanmış mum")
