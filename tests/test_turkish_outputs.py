"""Kullanıcıya görünen metinlerin Türkçe, iç sözleşmelerin sabit kaldığını doğrular."""

import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from market_analyst.market_data import CandleSeries, MultiTimeframeData
from market_analyst.models import (
    AnalysisReason, Candle, ConfidenceBreakdown, Decision, MarketAnalysis, MarketRegime, Timeframe,
)
from market_analyst.news_macro import Direction, OpenAISemanticInterpreter, SourceArticle, build_semantic_prompt
from market_analyst.reporting import render_telegram_analysis
from market_analyst.yfinance_provider import YFinanceProvider


def test_openai_prompt_requires_concise_turkish_without_translating_symbols():
    article = SourceArticle("Fed kararı", "Test", "https://example.com/fed", datetime.now(UTC))
    prompt = build_semantic_prompt(article, ("XAU/USD", "DXY"))
    assert "Respond in Turkish." in prompt
    assert "Use concise, professional trading language." in prompt
    assert "Do not translate instrument symbols" in prompt
    assert "XAU/USD" in prompt


def test_mocked_ai_turkish_values_are_processed_and_schema_keys_stay_english():
    captured = {}
    payload = {
        "event_type": "merkez_bankası",
        "summary": "Dolar üzerinde baskı oluşuyor.",
        "confidence": 82,
        "impacts": [{
            "asset": "XAU/USD", "direction": "bullish", "strength": 70,
            "rationale": "DXY zayıfladığı için altın destekleniyor.",
        }],
    }

    class Responses:
        def create(self, **kwargs):
            captured.update(kwargs)
            return SimpleNamespace(output_text=json.dumps(payload, ensure_ascii=False))

    class FakeOpenAI:
        def __init__(self, api_key):
            self.responses = Responses()

    article = SourceArticle("Fed kararı", "Test", "https://example.com/fed", datetime.now(UTC))
    with patch.dict(sys.modules, {"openai": SimpleNamespace(OpenAI=FakeOpenAI)}):
        result = OpenAISemanticInterpreter("test-key").assess(article, ("XAU/USD", "DXY"))

    assert result.summary == "Dolar üzerinde baskı oluşuyor."
    assert result.impacts[0].rationale == "DXY zayıfladığı için altın destekleniyor."
    assert result.impacts[0].direction == Direction.BULLISH
    schema = captured["text"]["format"]["schema"]
    assert {"event_type", "summary", "confidence", "impacts"}.issubset(schema["required"])
    assert "Respond in Turkish." in captured["input"]


def test_execution_spread_warning_is_turkish():
    now = datetime.now(UTC)
    candle = Candle(now, 100, 101, 99, 100.5)
    snapshot = MultiTimeframeData(
        "EUR/USD", {Timeframe.H1: CandleSeries("EUR/USD", Timeframe.H1, (candle,), "test", now)}, now,
    )
    with TemporaryDirectory() as directory:
        provider = YFinanceProvider(cache_path=Path(directory) / "yf.db")
        quality = provider.execution_quality(snapshot)
    assert any("spread" in note and "manuel" in note for note in quality.notes)


def test_telegram_headings_and_explanations_are_turkish_while_decision_enum_is_stable():
    analysis = MarketAnalysis(
        "XAU/USD", datetime.now(UTC), Decision.WAIT, 72, MarketRegime.RANGE,
        ConfidenceBreakdown(70, 60, 55, 65, 50, 50),
        "WAIT: Teknik teyit bekleniyor.",
        reasons_for=(AnalysisReason("trend", "H1 trend yapısı yükseliş yönünde.", 15, "test"),),
        waiting_conditions=("Yeni kapanmış mum beklenmeli.",),
        data_quality_notes=("Broker spreadi manuel kontrol edilmeli.",),
    )
    message = render_telegram_analysis(analysis)
    assert "Güven: %72" in message
    assert "NEDEN BEKLE?" in message
    assert "BEKLEME / GEÇERSİZLİK" in message
    assert "VERİ / UYGULAMA" in message
    assert "Yeni kapanmış mum beklenmeli." in message
    assert Decision.WAIT.value == "WAIT"
    assert Direction.BULLISH.value == "bullish"
