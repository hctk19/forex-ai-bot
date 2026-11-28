"""Final IG, official-news, conditional-web and concise Telegram regressions."""

from __future__ import annotations

import io
import json
import logging
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlparse

import pytest

from market_analyst.app import _ai_block_code, _source_articles_with_health, scan_once
from market_analyst.assets import list_asset_profiles
from market_analyst.decision import ExecutionQuality
from market_analyst.ig_provider import (
    IG_BASE_URLS, IG_MT5_SYMBOLS, IG_SEARCH_ALIASES, IGMarket,
    IGMarketDataProvider, IGUnavailable, _parse_prices,
)
from market_analyst.market_data import CandleSeries, MultiTimeframeData, _classify_twelvedata_error
from market_analyst.memory import AnalysisMemory
from market_analyst.models import (
    Candle, Decision, SetupQuality, Timeframe, TradeAIReview, TradeAIVerdict,
    TradeWebBias, TradeWebResearch, TradeWebResearchStatus, TradeWebSourceItem,
    TradeWebStance,
)
from market_analyst.news_macro import (
    DEFAULT_NEWS_FEEDS, NewsHealthState, NewsMacroIntelligence,
    configured_news_feeds, parse_feed,
)
from market_analyst.provider_router import HybridMarketDataProvider, TWELVEDATA_ASSETS
from market_analyst.reporting import render_telegram_analysis
from market_analyst.trade_ai import OpenAITradeReviewer
from market_analyst.web_research import OpenAITradeWebResearcher
from market_analyst.yfinance_provider import YFINANCE_COMMODITY_PROXIES, YFinanceProvider

from test_trade_plan_and_final_ai_review import (
    _Provider, _candidate, _client, _non_actionable, _single_asset_runtime, _snapshot,
)


REMOVED = {"COPPER", "PALLADIUM", "PLATINUM", "RUS2000"}


class _Response:
    def __init__(self, payload, headers=None):
        self.payload = payload
        self.headers = headers or {}

    def read(self):
        return json.dumps(self.payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class _IGTransport:
    names = {
        "XAU/USD": ("Spot Gold", "CS.D.CFDGOLD.CFDGC.IP"),
        "XAG/USD": ("Spot Silver", "CS.D.CFDSILVER.CFDSI.IP"),
        "WTI": ("Oil - US Crude", "CC.D.CL.USS.IP"),
        "BRENT": ("Oil - Brent Crude", "CC.D.LCO.USS.IP"),
        "NATGAS": ("Natural Gas", "CC.D.NG.USS.IP"),
    }

    def __init__(self, *, expire_once=False):
        self.calls = []
        self.session_calls = 0
        self.expire_once = expire_once

    def __call__(self, request, timeout):
        self.calls.append(request)
        url = request.full_url
        if url.endswith("/session"):
            self.session_calls += 1
            return _Response({}, {
                "CST": f"cst-secret-{self.session_calls}",
                "X-SECURITY-TOKEN": f"security-secret-{self.session_calls}",
            })
        if self.expire_once:
            self.expire_once = False
            raise HTTPError(
                url, 401, "unauthorized", {},
                io.BytesIO(b'{"errorCode":"error.security.client-token-invalid"}'),
            )
        if "/markets?" in url:
            search = parse_qs(urlparse(url).query)["searchTerm"][0].casefold()
            match = next((value for value in self.names.values() if all(
                word in value[0].casefold() for word in search.replace("-", " ").split()
            )), None)
            markets = [] if match is None else [{
                "instrumentName": match[0], "epic": match[1],
                "instrumentType": "COMMODITIES",
            }]
            return _Response({"markets": markets})
        if "/markets/" in url:
            return _Response({"snapshot": {
                "bid": 2499.8, "offer": 2500.2,
                "updateTimestampUTC": 1786708800,
            }})
        if "/prices/" in url:
            now = datetime.now(UTC).replace(second=0, microsecond=0)
            return _Response({"prices": [
                _ig_price(now - timedelta(minutes=10), 2499.0),
                _ig_price(now - timedelta(minutes=5), 2500.0),
                _ig_price(now, 2501.0),
            ]})
        raise AssertionError(f"Unexpected IG endpoint: {url}")


def _ig_provider(directory, *, environment="DEMO", transport=None):
    values = {
        "IG_API_KEY": "api-secret", "IG_IDENTIFIER": "identifier-secret",
        "IG_PASSWORD": "password-secret", "IG_ENVIRONMENT": environment,
    }
    context = patch.dict("os.environ", values)
    context.start()
    try:
        return IGMarketDataProvider(
            cache_path=Path(directory) / "ig.db", transport=transport or _IGTransport(),
        )
    finally:
        context.stop()


def _ig_price(timestamp, close):
    def price(value):
        return {"bid": value - .1, "ask": value + .1}
    return {
        "snapshotTimeUTC": timestamp.isoformat().replace("+00:00", "Z"),
        "openPrice": price(close - .2), "highPrice": price(close + .3),
        "lowPrice": price(close - .4), "closePrice": price(close),
        "lastTradedVolume": 12,
    }


def _research(*, bias=TradeWebBias.SUPPORTS, status=TradeWebResearchStatus.RESEARCHED, source_count=3):
    stance = TradeWebStance.CONTRADICTS if bias == TradeWebBias.CONTRADICTS else TradeWebStance.SUPPORTS
    sources = tuple(TradeWebSourceItem(
        f"Güncel piyasa gelişmesi {index}", f"Resmî Kaynak {index}",
        f"https://example.org/source-{index}", datetime.now(UTC) - timedelta(minutes=index),
        "İşlem için doğrudan ilgili.", stance,
    ) for index in range(source_count))
    return TradeWebResearch(
        status,
        "Güncel ve yüksek kaliteli kaynaklar işlem bağlamında kontrol edildi.",
        ("Güncel temel görünüm teknik yönü destekliyor.",) if bias != TradeWebBias.CONTRADICTS else (),
        ("Yeni politika açıklaması işlem yönüyle güçlü biçimde çelişiyor.",) if bias == TradeWebBias.CONTRADICTS else (),
        ("Yaklaşan veri öncesi oynaklık artabilir.",), ("Yüksek etkili veri takvimi izlenmeli.",),
        sources, "Kaynaklar güncel işlem günü içinden.", bias, 82, datetime.now(UTC),
    )


def _review(verdict=TradeAIVerdict.APPROVE, *, levels=True, risk=True, research=None):
    return TradeAIReview(
        verdict, 79,
        "Teknik yapı güçlü ve güncel bağlam işlem yönüyle uyumlu. Girişte yine de teyit beklerdim.",
        "Mevcut kanıtlarla plan kontrollü biçimde uygulanabilir.",
        "Trend ve ADX uyumlu.", "M15 BOS korunuyor.", "Seviyeler piyasa yapısıyla uyumlu.",
        "Güncel kaynaklar sert bir çelişki göstermiyor.", "Risk mesafesi kabul edilebilir.",
        ("Broker spreadi girişten önce kontrol edilmeli.",), levels, risk,
        "mock-review-model", datetime.now(UTC), True, research,
    )


def _web_client(payload=None, *, sources=None, error=None):
    if error is not None:
        create = Mock(side_effect=error)
    else:
        sources = sources or [{"title": "Fed açıklaması", "url": "https://example.org/fed"}]
        payload = payload or {
            "status": "RESEARCHED", "summary": "Güncel kaynaklar kontrol edildi.",
            "supports_trade": ["Faiz görünümü teknik yönü destekliyor."],
            "contradicts_trade": [], "critical_risks": ["Veri riski sürüyor."],
            "upcoming_events": ["Takvim yakından izlenmeli."],
            "source_items": [{
                "title": item["title"], "publisher": "Federal Reserve",
                "url": item["url"], "published_at": None,
                "relevance": "USD görünümüyle doğrudan ilgili.", "stance": "SUPPORTS",
            } for item in sources],
            "freshness_assessment": "Kaynaklar güncel.",
            "overall_web_bias": "SUPPORTS", "confidence": 78,
        }
        response = SimpleNamespace(
            output_text=json.dumps(payload, ensure_ascii=False),
            output=[{"type": "web_search_call", "action": {"sources": sources}}],
        )
        create = Mock(return_value=response)
    return SimpleNamespace(responses=SimpleNamespace(create=create))


def test_active_universe_is_48_and_removed_assets_are_absent_everywhere():
    symbols = {profile.symbol for profile in list_asset_profiles()}
    assert len(symbols) == 48
    assert symbols.isdisjoint(REMOVED)
    assert TWELVEDATA_ASSETS.isdisjoint(REMOVED)
    assert set(YFINANCE_COMMODITY_PROXIES).isdisjoint(REMOVED)


def test_ig_credentials_are_environment_only_and_demo_live_urls_work():
    with TemporaryDirectory() as directory:
        demo = _ig_provider(directory, environment="DEMO")
        live = _ig_provider(directory, environment="LIVE")
    assert demo.base_url == IG_BASE_URLS["DEMO"]
    assert live.base_url == IG_BASE_URLS["LIVE"]
    assert (demo.api_key, demo.identifier, demo.password) == (
        "api-secret", "identifier-secret", "password-secret",
    )


def test_ig_authentication_reuses_session_and_logs_no_credentials_or_tokens(caplog):
    transport = _IGTransport()
    with TemporaryDirectory() as directory, caplog.at_level(logging.INFO):
        provider = _ig_provider(directory, transport=transport)
        assert provider.authenticate()
        assert provider.authenticate()
        provider.discover_market("XAU/USD")
    assert transport.session_calls == 1
    for secret in ("api-secret", "identifier-secret", "password-secret", "cst-secret", "security-secret"):
        assert secret not in caplog.text


def test_ig_session_expiry_performs_exactly_one_controlled_reauthentication():
    transport = _IGTransport(expire_once=True)
    with TemporaryDirectory() as directory:
        provider = _ig_provider(directory, transport=transport)
        market = provider.discover_market("XAU/USD")
    assert market is not None
    assert transport.session_calls == 2
    assert provider.scan_metrics()["reauth"] == 1


@pytest.mark.parametrize("symbol", ("XAU/USD", "XAG/USD", "WTI", "BRENT", "NATGAS"))
def test_ig_authenticated_market_discovery_and_mt5_mapping(symbol):
    transport = _IGTransport()
    with TemporaryDirectory() as directory:
        provider = _ig_provider(directory, transport=transport)
        market = provider.discover_market(symbol)
    assert market and market.canonical_symbol == symbol
    assert market.mt5_symbol == IG_MT5_SYMBOLS[symbol]
    assert market.ig_epic
    assert tuple(IG_SEARCH_ALIASES[symbol])


def test_ig_discovery_cache_survives_provider_restart_without_search_call():
    first_transport = _IGTransport()
    with TemporaryDirectory() as directory:
        first = _ig_provider(directory, transport=first_transport)
        expected = first.discover_market("BRENT")
        second_transport = _IGTransport()
        second = _ig_provider(directory, transport=second_transport)
        actual = second.discover_market("BRENT")
    assert actual == expected
    assert second_transport.calls == []


def test_ig_market_data_endpoints_are_read_only_and_live_midpoint_populates_execution():
    transport = _IGTransport()
    with TemporaryDirectory() as directory:
        provider = _ig_provider(directory, transport=transport)
        provider._markets["XAU/USD"] = IGMarket("XAU/USD", "Spot Gold", "EPIC.GOLD", "XAUUSD")
        quality = provider.execution_quality(_snapshot("XAU/USD"), allow_http=True)
    assert quality.provider == "IG"
    assert quality.bid == 2499.8 and quality.ask == 2500.2
    assert quality.reference_price == 2500.0
    assert quality.spread == pytest.approx(.4)
    assert quality.spread_bps == pytest.approx(1.6)
    assert quality.quote_timestamp is not None
    endpoints = " ".join(request.full_url.casefold() for request in transport.calls)
    assert not any(token in endpoints for token in ("/positions", "/workingorders", "/confirms"))


def test_ig_incomplete_latest_candle_is_excluded():
    now = datetime.now(UTC).replace(second=0, microsecond=0)
    prices = [_ig_price(now - timedelta(minutes=5), 100), _ig_price(now, 101)]
    parsed = _parse_prices(prices, 300, now)
    assert len(parsed) == 1
    assert parsed[0].close == 100


def test_ig_failure_falls_back_to_twelvedata_then_yahoo_proxy_is_explicit():
    ig = Mock(configured=True)
    ig.discover_market.return_value = IGMarket("XAU/USD", "Spot Gold", "EPIC", "XAUUSD")
    ig.get_completed_candles.side_effect = IGUnavailable("temporary")
    twelve = Mock()
    twelve.get_completed_candles.return_value = ("td-candle",)
    yahoo = Mock()
    router = HybridMarketDataProvider(twelve, yahoo, ig)
    assert router.get_completed_candles("XAU/USD", Timeframe.H1, 2) == ("td-candle",)
    twelve.get_completed_candles.assert_called_once_with("XAU/USD", Timeframe.H1, 2)

    with TemporaryDirectory() as directory:
        real_yahoo = YFinanceProvider(cache_path=Path(directory) / "yf.db")
        quality = real_yahoo.execution_quality(_snapshot("NATGAS"))
    assert quality.provider == "yfinance" and quality.proxy_type == "futures"
    assert YFINANCE_COMMODITY_PROXIES["NATGAS"] == "NG=F"


@pytest.mark.parametrize("symbol", ("XAU/USD", "XAG/USD", "WTI", "BRENT", "NATGAS"))
def test_router_prefers_discovered_ig_market_for_five_commodities(symbol):
    ig = Mock(configured=True)
    ig.discover_market.return_value = IGMarket(symbol, "Found", "EPIC", IG_MT5_SYMBOLS[symbol])
    router = HybridMarketDataProvider(Mock(), Mock(), ig)
    assert router.provider_for(symbol) is ig
    assert router.provider_name(symbol) == "ig"


@pytest.mark.parametrize("message,expected", (
    ("symbol is not found", "TWELVEDATA_SYMBOL_NOT_FOUND"),
    ("interval is not supported", "TWELVEDATA_INTERVAL_UNSUPPORTED"),
    ("access is not available", "TWELVEDATA_ACCESS_NOT_AVAILABLE"),
    ("premium plan required", "TWELVEDATA_PLAN_RESTRICTION"),
    ("no data values", "TWELVEDATA_EMPTY_DATA"),
    ("unexpected", "TWELVEDATA_UNKNOWN_PROVIDER_ERROR"),
))
def test_twelvedata_diagnostics_are_specific(message, expected):
    assert _classify_twelvedata_error(message) == expected


def test_official_default_feeds_exist_and_environment_feeds_deduplicate_or_override():
    assert len(DEFAULT_NEWS_FEEDS) == 9
    assert configured_news_feeds("") == DEFAULT_NEWS_FEEDS
    duplicate_url = DEFAULT_NEWS_FEEDS[0][1]
    extended = configured_news_feeds(f"Duplicate|{duplicate_url},Custom|https://example.org/feed")
    assert len(extended) == 10
    assert sum(url == duplicate_url for _, url in extended) == 1
    assert configured_news_feeds("Custom|https://example.org/feed", mode="override") == (
        ("Custom", "https://example.org/feed"),
    )


@pytest.mark.parametrize("format_name,payload", (
    ("RSS2", b'<rss><channel><item><title>Fed</title><link>https://example.org/a</link><pubDate>Fri, 14 Aug 2026 10:00:00 GMT</pubDate><description>Policy</description></item></channel></rss>'),
    ("Atom", b'<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>ECB</title><link href="https://example.org/b"/><updated>2026-08-14T10:00:00Z</updated><summary>Policy</summary></entry></feed>'),
    ("RDF", b'<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" xmlns:dc="http://purl.org/dc/elements/1.1/"><item><title>BoE</title><link>https://example.org/c</link><dc:date>2026-08-14T10:00:00Z</dc:date><description>Policy</description></item></rdf:RDF>'),
))
def test_rss_atom_rdf_and_namespaces_parse_without_invented_timestamp(format_name, payload):
    articles, failed = parse_feed(payload, format_name)
    assert failed == 0 and len(articles) == 1
    assert articles[0].published_at.tzinfo is not None
    missing, failed = parse_feed(b'<rss><channel><item><title>No date</title><link>https://example.org/x</link></item></channel></rss>', format_name)
    assert missing == () and failed == 1


def test_news_freshness_metrics_and_health_states_are_distinct():
    now = datetime(2026, 8, 14, 12, tzinfo=UTC)
    fresh = SimpleNamespace(fetch_with_metrics=Mock(return_value=((
        SimpleNamespace(published_at=now - timedelta(hours=1)),
        SimpleNamespace(published_at=now - timedelta(hours=30)),
    ), 2)))
    with patch("market_analyst.app.configured_news_feeds", return_value=(("one", "u1"),)), \
         patch("market_analyst.app.RssNewsSource", return_value=fresh):
        batch = _source_articles_with_health(now)
    assert batch.health == NewsHealthState.CURRENT_NEWS_FOUND
    assert (batch.metrics.articles_fetched, batch.metrics.articles_fresh, batch.metrics.articles_expired, batch.metrics.articles_parse_failed) == (2, 1, 1, 2)

    with patch("market_analyst.app.configured_news_feeds", return_value=(("one", "u1"),)), \
         patch("market_analyst.app.RssNewsSource", side_effect=TimeoutError):
        unavailable = _source_articles_with_health(now)
    assert unavailable.health == NewsHealthState.SOURCES_UNAVAILABLE
    unavailable_context = NewsMacroIntelligence().build(
        "EUR/USD", (), (), (), None, now=now, source_health=unavailable.health,
    )
    no_news_context = NewsMacroIntelligence().build(
        "EUR/USD", (), (), (), None, now=now, source_health=NewsHealthState.NO_RELEVANT_NEWS,
    )
    assert "erişilemedi" in unavailable_context.data_quality_notes[0]
    assert "ilgili güncel haber bulunmadı" in no_news_context.data_quality_notes[0]


@pytest.mark.parametrize("decision,quality,expected", (
    (Decision.WAIT, SetupQuality.A_PLUS, False),
    (Decision.NO_TRADE, SetupQuality.A_PLUS, False),
    (Decision.BUY, SetupQuality.B, False),
    (Decision.BUY, SetupQuality.A, True),
    (Decision.SELL, SetupQuality.A_PLUS, True),
))
def test_web_research_only_runs_for_actionable_a_or_a_plus(decision, quality, expected):
    candidate = _candidate(Decision.BUY) if decision in {Decision.BUY, Decision.SELL} else _non_actionable(decision)
    candidate = replace(candidate, decision=decision, setup_quality=quality)
    with TemporaryDirectory() as directory, patch.dict("os.environ", {"AI_WEB_RESEARCH_ENABLED": "true"}):
        researcher = OpenAITradeWebResearcher(Path(directory) / "db.sqlite", api_key="key", client=_web_client())
    assert researcher.should_research(candidate) is expected


def test_responses_web_search_contract_instrument_scope_source_validation_and_cache():
    candidate = _candidate(Decision.BUY)
    client = _web_client()
    with TemporaryDirectory() as directory, patch.dict("os.environ", {
        "AI_WEB_RESEARCH_ENABLED": "true", "AI_WEB_RESEARCH_CACHE_SEC": "600",
    }):
        path = Path(directory) / "research.db"
        first_researcher = OpenAITradeWebResearcher(path, api_key="key", client=client)
        first = first_researcher.research_candidate(candidate)
        restarted = OpenAITradeWebResearcher(path, api_key="key", client=client)
        second = restarted.research_candidate(candidate)
    kwargs = client.responses.create.call_args.kwargs
    assert kwargs["tools"] == [{"type": "web_search", "search_context_size": "low"}]
    assert kwargs["include"] == ["web_search_call.action.sources"]
    assert "NAS100" in kwargs["input"] and "Fed" in kwargs["input"]
    assert first.research.source_items[0].url == "https://example.org/fed"
    assert second.cache_hit and not second.api_called
    assert client.responses.create.call_count == 1


def test_expired_web_cache_researches_again_and_unreturned_sources_are_discarded():
    candidate = _candidate(Decision.BUY)
    client = _web_client()
    with TemporaryDirectory() as directory, patch.dict("os.environ", {"AI_WEB_RESEARCH_CACHE_SEC": "600"}):
        path = Path(directory) / "research.db"
        researcher = OpenAITradeWebResearcher(path, api_key="key", client=client)
        first = researcher.research_candidate(candidate)
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.execute("UPDATE trade_web_research_cache SET expires_at=?", ((datetime.now(UTC) - timedelta(seconds=1)).isoformat(),))
        second = researcher.research_candidate(candidate)
    assert first.research.status == TradeWebResearchStatus.RESEARCHED
    assert not second.cache_hit and client.responses.create.call_count == 2


def test_no_current_info_is_distinct_from_unavailable_and_failure_isolated():
    candidate = _candidate(Decision.BUY)
    no_info_payload = {
        "status": "NO_RELEVANT_CURRENT_INFO", "summary": "Anlamlı güncel bilgi bulunmadı.",
        "supports_trade": [], "contradicts_trade": [], "critical_risks": [],
        "upcoming_events": [], "source_items": [],
        "freshness_assessment": "Güncel arama tamamlandı.",
        "overall_web_bias": "INSUFFICIENT", "confidence": 35,
    }
    with TemporaryDirectory() as directory:
        no_info = OpenAITradeWebResearcher(
            Path(directory) / "a.db", api_key="key", client=_web_client(no_info_payload, sources=[]),
        ).research_candidate(candidate).research
        unavailable = OpenAITradeWebResearcher(
            Path(directory) / "b.db", api_key="key", client=_web_client(error=TimeoutError()),
        ).research_candidate(candidate).research
    assert no_info.status == TradeWebResearchStatus.NO_RELEVANT_CURRENT_INFO
    assert unavailable.status == TradeWebResearchStatus.UNAVAILABLE


def test_web_research_reaches_reviewer_and_persists_sources_with_full_review():
    candidate = replace(_candidate(Decision.BUY), web_research=_research())
    client = _client("APPROVE", "Güncel kaynaklar teknik planla çelişmiyor.")
    with TemporaryDirectory() as directory:
        path = Path(directory) / "memory.db"
        reviewer = OpenAITradeReviewer(path, api_key="key", client=client)
        result = reviewer.review_candidate(candidate)
        memory = AnalysisMemory(path)
        memory.record_ai_review(candidate, result.review, final_decision="BUY")
        with closing(sqlite3.connect(path)) as connection:
            row = connection.execute(
                "SELECT web_research_status,web_research_bias,web_research_sources_json,payload FROM trade_ai_reviews"
            ).fetchone()
    assert "web_research" in client.responses.create.call_args.kwargs["input"]
    assert row[0:2] == ("RESEARCHED", "SUPPORTS")
    assert "https://example.org/source-0" in row[2]
    from market_analyst.storage_codec import loads as stored_json_loads
    stored_payload = stored_json_loads(row[3])
    assert stored_payload["review"]["summary"] == "Güncel kaynaklar teknik planla çelişmiyor."


def test_supportive_web_research_then_approve_sends_compact_actionable_message():
    candidate = _candidate(Decision.BUY)
    with TemporaryDirectory() as directory, patch.dict("os.environ", {
        "V2_STATE_DIR": directory, "OPENAI_API_KEY": "key",
        "AI_WEB_RESEARCH_REQUIRED": "true", "AI_TRADE_REVIEW_REQUIRED": "true",
    }), _single_asset_runtime(candidate), patch("market_analyst.app._notify", return_value=True) as notify:
        path = Path(directory) / "market_analyst.db"
        researcher = OpenAITradeWebResearcher(path, api_key="key", client=_web_client())
        reviewer = OpenAITradeReviewer(
            path, api_key="key", client=_client("APPROVE", "Teknik plan güçlü; güncel kanıt sert bir çelişki göstermiyor."),
        )
        counts = scan_once(
            provider=_Provider(), articles=(), calendar=(), observations=(),
            trade_reviewer=reviewer, web_researcher=researcher,
        )
    assert counts["BUY"] == 1
    message = notify.call_args.args[0]
    assert "AI: ✅ APPROVE" in message
    assert "Federal Reserve — Fed açıklaması" not in message
    assert "KAYNAKLAR" not in message


def test_contradictory_web_research_then_reject_never_sends_actionable_message(caplog):
    candidate = _candidate(Decision.BUY)
    payload = {
        "status": "RESEARCHED", "summary": "Yeni ve doğrudan ilgili kanıt BUY yönüyle çelişiyor.",
        "supports_trade": [], "contradicts_trade": ["BoJ açıklaması JPY lehine güçlü bir risk oluşturuyor."],
        "critical_risks": ["Müdahale riski arttı."], "upcoming_events": [],
        "source_items": [{
            "title": "Policy statement", "publisher": "Bank of Japan",
            "url": "https://example.org/boj", "published_at": None,
            "relevance": "Doğrudan ilgili.", "stance": "CONTRADICTS",
        }],
        "freshness_assessment": "Aynı işlem gününden.",
        "overall_web_bias": "CONTRADICTS", "confidence": 91,
    }
    sources = [{"title": "Policy statement", "url": "https://example.org/boj"}]
    with TemporaryDirectory() as directory, patch.dict("os.environ", {
        "V2_STATE_DIR": directory, "OPENAI_API_KEY": "key",
        "AI_WEB_RESEARCH_REQUIRED": "true", "AI_TRADE_REVIEW_REQUIRED": "true",
    }), _single_asset_runtime(candidate), patch("market_analyst.app._notify") as notify, \
         caplog.at_level(logging.INFO):
        path = Path(directory) / "market_analyst.db"
        researcher = OpenAITradeWebResearcher(path, api_key="key", client=_web_client(payload, sources=sources))
        reviewer = OpenAITradeReviewer(
            path, api_key="key", client=_client("REJECT", "Teknik yapı güçlü olsa da güncel temel kanıt ters yönde."),
        )
        counts = scan_once(
            provider=_Provider(), articles=(), calendar=(), observations=(),
            trade_reviewer=reviewer, web_researcher=researcher,
        )
    assert counts["WAIT"] == 1 and counts["AI_REJECTED"] == 1
    notify.assert_not_called()
    assert "reason=FRESH_WEB_EVIDENCE_CONTRADICTS" in caplog.text


@pytest.mark.parametrize("levels,risk", ((False, True), (True, False)))
def test_approve_requires_plausible_levels_and_acceptable_risk(levels, risk):
    assert _ai_block_code(_review(levels=levels, risk=risk), required=True) == "AI_REJECTED"


def test_required_web_failure_blocks_actionable_pipeline_but_optional_failure_is_disclosed():
    candidate = _candidate(Decision.BUY)
    with TemporaryDirectory() as directory, patch.dict("os.environ", {
        "V2_STATE_DIR": directory, "OPENAI_API_KEY": "key",
        "AI_WEB_RESEARCH_REQUIRED": "true", "AI_TRADE_REVIEW_REQUIRED": "true",
    }), _single_asset_runtime(candidate), patch("market_analyst.app._notify") as notify:
        researcher = OpenAITradeWebResearcher(
            Path(directory) / "market_analyst.db", api_key="key",
            client=_web_client(error=TimeoutError()),
        )
        reviewer = OpenAITradeReviewer(
            Path(directory) / "market_analyst.db", api_key="key", client=_client("APPROVE", "Teknik plan uygun."),
        )
        counts = scan_once(
            provider=_Provider(), articles=(), calendar=(), observations=(),
            trade_reviewer=reviewer, web_researcher=researcher,
        )
    assert counts["WAIT"] == 1 and counts["WEB_RESEARCH_UNAVAILABLE"] == 1
    notify.assert_not_called()

    optional = replace(candidate, ai_review=_review(research=None), web_research=TradeWebResearch(
        TradeWebResearchStatus.UNAVAILABLE, "Araştırma kullanılamadı.", (), (), (), (), (),
        "Tazelik doğrulanamadı.", TradeWebBias.INSUFFICIENT, 0, datetime.now(UTC),
    ))
    assert "Güncel web araştırmasına erişilemedi" not in render_telegram_analysis(optional)


def test_contradictory_reject_cannot_be_actionable_and_telegram_is_concise_source_aware():
    research = _research(bias=TradeWebBias.CONTRADICTS, source_count=7)
    rejected = replace(
        _candidate(Decision.SELL), web_research=research,
        ai_review=_review(TradeAIVerdict.REJECT, levels=True, risk=True, research=research),
    )
    assert _ai_block_code(rejected.ai_review, required=True) == "AI_REJECTED"
    message = render_telegram_analysis(rejected)
    assert "ADAYI (AKSİYON ALMA)" in message and "❌ REDDEDİLDİ" in message
    assert "🌐 GÜNCEL ARAŞTIRMA" in message and "KAYNAKLAR" in message
    source_section = message.split("KAYNAKLAR", 1)[1].split("AI SONUÇ", 1)[0]
    assert source_section.count("•") == 5
    support_section = message.split("ANA DESTEKLER", 1)[1].split("ANA RİSKLER", 1)[0]
    risk_section = message.split("ANA RİSKLER", 1)[1].split("KAYNAKLAR", 1)[0]
    assert support_section.count("•") <= 3
    assert risk_section.count("•") <= 4
    assert "93.5147376811" not in message
