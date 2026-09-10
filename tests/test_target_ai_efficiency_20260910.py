from market_analyst.trade_ai import _compact_review_value, build_trade_review_prompt


def test_review_context_compaction_bounds_nested_payload():
    payload = {
        "technical": {f"k{i}": "x" * 1000 for i in range(30)},
        "events": [{"headline": "y" * 1000, "extra": list(range(30))} for _ in range(20)],
    }
    compact = _compact_review_value(payload)
    assert len(compact["technical"]) <= 14
    assert len(compact["events"]) <= 6
    assert max(len(v) for v in compact["technical"].values()) <= 260


def test_compact_prompt_keeps_safety_contract_and_is_short():
    prompt = build_trade_review_prompt({"symbol": "WTI", "review_scope": "MACRO_EXECUTION_ONLY"})
    assert "Do not invent or infer unnamed support/resistance levels." in prompt
    assert "Görevin kusursuz setup aramak değildir" in prompt
    assert "MACRO_EXECUTION_ONLY" in prompt
    assert len(prompt) < 5000
