"""Asset Intelligence profiles for the V2 analysis universe.

An AssetProfile is deliberately descriptive rather than predictive.  It gives
later analysis modules the context they need to treat a Tokyo-sensitive yen
pair, a news-sensitive metal, and an inventory-driven energy product
differently.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Mapping, Sequence

from .models import Timeframe


class AssetClass(str, Enum):
    FOREX = "forex"
    INDEX = "index"
    METAL = "metal"
    ENERGY = "energy"
    CRYPTO = "crypto"


@dataclass(frozen=True)
class CorrelationRule:
    related_symbol: str
    relationship: str
    weight: int
    rationale: str


@dataclass(frozen=True)
class AssetProfile:
    """Instrument-specific market behaviour used to contextualize analysis."""

    symbol: str
    asset_class: AssetClass
    display_name: str
    active_sessions: Sequence[str]
    primary_drivers: Sequence[str]
    event_drivers: Sequence[str]
    related_assets: Sequence[str]
    preferred_timeframes: Sequence[Timeframe]
    precision: int
    news_sensitivity: str
    analysis_priorities: Sequence[str]
    risk_flags: Sequence[str]
    notes: str
    correlation_rules: Sequence[CorrelationRule] = ()
    confidence_weights: Mapping[str, float] = None
    minimum_rr: float = 1.5


ALL_TIMEFRAMES = (
    Timeframe.WEEKLY,
    Timeframe.DAILY,
    Timeframe.H4,
    Timeframe.H1,
    Timeframe.M15,
    Timeframe.M5,
)


_CURRENCY_CONTEXT: Mapping[str, tuple[str, str, str]] = {
    "USD": ("Federal Reserve", "FOMC, CPI, PCE, NFP, US yields", "New York"),
    "EUR": ("European Central Bank", "ECB, Eurozone CPI, GDP, PMI", "London"),
    "GBP": ("Bank of England", "BoE, UK CPI, labour data, GDP", "London"),
    "JPY": ("Bank of Japan", "BoJ, intervention headlines, US-Japan yields", "Tokyo"),
    "CHF": ("Swiss National Bank", "SNB, Swiss CPI, risk sentiment", "London"),
    "CAD": ("Bank of Canada and crude oil", "BoC, Canadian CPI/jobs, EIA/API", "New York"),
    "AUD": ("Reserve Bank of Australia and China", "RBA, China data, commodity demand", "Sydney"),
    "NZD": ("Reserve Bank of New Zealand and risk sentiment", "RBNZ, China data, dairy data", "Sydney"),
    "NOK": ("Norges Bank and crude oil", "Norges Bank, Norway CPI, crude oil", "London"),
    "SEK": ("Riksbank and European growth", "Riksbank, Sweden CPI, Eurozone growth", "London"),
}


def _forex_profile(symbol: str) -> AssetProfile:
    base, quote = symbol.split("/")
    base_bank, base_events, base_session = _CURRENCY_CONTEXT[base]
    quote_bank, quote_events, quote_session = _CURRENCY_CONTEXT[quote]
    sessions = tuple(dict.fromkeys((base_session, quote_session, "London", "New York")))
    is_yen_pair = "JPY" in (base, quote)
    rules = []
    if "USD" in (base, quote):
        rules.append(CorrelationRule("DXY", "positive" if base == "USD" else "inverse", 20, "DXY direction is mapped to the USD side of the pair."))
    if symbol == "USD/JPY":
        rules.append(CorrelationRule("US10Y", "positive", 25, "Higher US yields often support USD/JPY through the yield differential."))

    return AssetProfile(
        symbol=symbol,
        asset_class=AssetClass.FOREX,
        display_name=f"{base} / {quote}",
        active_sessions=sessions,
        primary_drivers=(
            f"{base} monetary policy ({base_bank})",
            f"{quote} monetary policy ({quote_bank})",
            "relative yield expectations",
            "risk sentiment",
        ),
        event_drivers=(base_events, quote_events),
        related_assets=("DXY", "US10Y") if "USD" in (base, quote) else (f"{base}/USD", f"{quote}/USD"),
        preferred_timeframes=ALL_TIMEFRAMES,
        precision=3 if is_yen_pair else 5,
        news_sensitivity="high" if is_yen_pair or "USD" in (base, quote) else "medium",
        analysis_priorities=(
            "higher-timeframe market structure",
            "session liquidity",
            "central-bank divergence",
            "support and resistance confluence",
        ),
        risk_flags=(
            "Do not treat a high-impact currency release as a normal technical setup.",
            "Require a closed candle after a session liquidity sweep.",
        ) + (("Explicitly assess Bank of Japan intervention risk.",) if is_yen_pair else ()),
        notes="Forex analysis must compare both currencies rather than score one side in isolation.",
        correlation_rules=tuple(rules),
        confidence_weights={"technical": 1.1, "macro": 1.1, "session": 1.1},
        minimum_rr=1.5,
    )


_FOREX_SYMBOLS = (
    "EUR/USD", "GBP/USD", "USD/JPY", "USD/CHF", "USD/CAD", "AUD/USD", "NZD/USD",
    "EUR/JPY", "GBP/JPY", "AUD/JPY", "NZD/JPY", "CAD/JPY", "CHF/JPY",
    "EUR/GBP", "EUR/AUD", "EUR/CAD", "EUR/CHF", "EUR/NZD",
    "GBP/AUD", "GBP/CAD", "GBP/CHF", "GBP/NZD",
    "AUD/CAD", "AUD/CHF", "AUD/NZD", "NZD/CAD", "NZD/CHF", "CAD/CHF",
    "USD/NOK", "USD/SEK", "EUR/SEK",
)


_SPECIAL_PROFILES: Mapping[str, AssetProfile] = {
    "XAU/USD": AssetProfile(
        symbol="XAU/USD",
        asset_class=AssetClass.METAL,
        display_name="Gold",
        active_sessions=("London", "New York"),
        primary_drivers=("US dollar", "real yields", "risk sentiment", "geopolitics"),
        event_drivers=("FOMC", "CPI", "PCE", "NFP", "US yields"),
        related_assets=("DXY", "US10Y", "XAG/USD"),
        preferred_timeframes=ALL_TIMEFRAMES,
        precision=2,
        news_sensitivity="very high",
        analysis_priorities=("real yields", "daily support/resistance", "London/New York liquidity", "news-risk gate"),
        risk_flags=("High-impact US news can invalidate technical entries.", "Watch aggressive London and New York fake breakouts."),
        notes="Sensitive to news shocks and aggressive London/New York liquidity moves.",
        correlation_rules=(CorrelationRule("DXY", "inverse", 30, "Gold typically responds inversely to USD strength."), CorrelationRule("US10Y", "inverse", 25, "Higher US yields tend to pressure non-yielding gold.")),
        confidence_weights={"technical": 1.1, "macro": 1.3, "news": 1.2, "volatility": 1.2}, minimum_rr=1.7,
    ),
    "XAG/USD": AssetProfile(
        symbol="XAG/USD",
        asset_class=AssetClass.METAL,
        display_name="Silver",
        active_sessions=("London", "New York"),
        primary_drivers=("US dollar", "real yields", "industrial demand", "gold direction"),
        event_drivers=("FOMC", "CPI", "PCE", "NFP", "industrial demand data"),
        related_assets=("XAU/USD", "DXY", "US10Y"),
        preferred_timeframes=ALL_TIMEFRAMES,
        precision=3,
        news_sensitivity="high",
        analysis_priorities=("gold correlation", "volatility", "daily support/resistance", "liquidity"),
        risk_flags=("Silver can be materially more volatile than gold.",),
        notes="Gold direction is useful context but must not replace silver-specific structure analysis.",
        correlation_rules=(CorrelationRule("DXY", "inverse", 25, "Silver often reacts inversely to USD strength."), CorrelationRule("XAU/USD", "positive", 20, "Gold direction can confirm silver.")),
        confidence_weights={"technical": 1.1, "macro": 1.2, "volatility": 1.3}, minimum_rr=1.8,
    ),
    "WTI": AssetProfile(
        symbol="WTI",
        asset_class=AssetClass.ENERGY,
        display_name="West Texas Intermediate Crude Oil",
        active_sessions=("London", "New York"),
        primary_drivers=("supply", "demand", "inventory", "geopolitics"),
        event_drivers=("API inventory", "EIA inventory", "OPEC", "production disruptions"),
        related_assets=("BRENT", "USD/CAD"),
        preferred_timeframes=ALL_TIMEFRAMES[:-1],
        precision=2,
        news_sensitivity="very high",
        analysis_priorities=("inventory schedule", "Brent confirmation", "supply headlines", "New York liquidity"),
        risk_flags=("Do not issue a directional call immediately before API/EIA releases.", "Investigate material Brent-WTI divergence."),
        notes="Inventory data and Brent divergence must be treated as first-class context.",
        correlation_rules=(CorrelationRule("BRENT", "positive", 25, "Brent direction should broadly confirm WTI."), CorrelationRule("DXY", "inverse", 15, "USD strength can pressure crude.")),
        confidence_weights={"technical": 1.0, "news": 1.3, "macro": 1.2, "volatility": 1.3}, minimum_rr=1.8,
    ),
    "BRENT": AssetProfile(
        symbol="BRENT",
        asset_class=AssetClass.ENERGY,
        display_name="Brent Crude Oil",
        active_sessions=("London", "New York"),
        primary_drivers=("global supply", "OPEC", "geopolitics", "global demand"),
        event_drivers=("OPEC", "API inventory", "EIA inventory", "shipping disruptions"),
        related_assets=("WTI", "USD/CAD"),
        preferred_timeframes=ALL_TIMEFRAMES[:-1],
        precision=2,
        news_sensitivity="very high",
        analysis_priorities=("OPEC headlines", "WTI confirmation", "supply disruptions", "London liquidity"),
        risk_flags=("Geopolitical headlines can gap or reverse price without technical warning.",),
        notes="Global supply risk and the WTI spread are required analytical context.",
        correlation_rules=(CorrelationRule("WTI", "positive", 25, "WTI direction should broadly confirm Brent."), CorrelationRule("DXY", "inverse", 15, "USD strength can pressure crude.")),
        confidence_weights={"technical": 1.0, "news": 1.3, "macro": 1.2, "volatility": 1.3}, minimum_rr=1.8,
    ),
}


_INDEX_DETAILS: Mapping[str, tuple[str, str, tuple[str, ...], tuple[str, ...], int]] = {
    "GER40": ("Germany 40", "Eurozone growth, ECB, industrial demand", ("ECB", "Eurozone CPI", "German PMI"), ("EUR/USD", "UK100"), 1),
    "US30": ("Dow Jones 30", "US yields, cyclical growth, risk sentiment", ("FOMC", "CPI", "NFP", "major earnings"), ("SPX500", "US10Y"), 1),
    "NAS100": ("Nasdaq 100", "US rates, risk sentiment, technology earnings, liquidity", ("FOMC", "CPI", "NFP", "major earnings"), ("US10Y", "DXY", "SPX500"), 1),
    "SPX500": ("S&P 500", "US growth, earnings, US rates, risk sentiment", ("FOMC", "CPI", "NFP", "major earnings"), ("US30", "NAS100", "US10Y"), 1),
    "UK100": ("UK 100", "GBP, energy and financial sectors, Bank of England", ("BoE", "UK CPI", "UK labour data"), ("GBP/USD", "BRENT"), 1),
    "JPN225": ("Japan 225", "JPY, Bank of Japan, export demand, global risk sentiment", ("BoJ", "Japan CPI", "US equity session"), ("USD/JPY", "NAS100"), 1),
    "FRA40": ("France 40", "Eurozone growth, ECB, luxury and industrial sectors", ("ECB", "France CPI", "Eurozone PMI"), ("EUR/USD", "EU50"), 1),
    "EU50": ("Euro Stoxx 50", "ECB, Eurozone growth and risk sentiment", ("ECB", "Eurozone CPI", "PMI"), ("EUR/USD", "GER40"), 1),
    "AUS200": ("Australia 200", "China demand, commodities and RBA policy", ("RBA", "Australia CPI", "China PMI"), ("AUD/USD", "COPPER"), 1),
    "HK50": ("Hong Kong 50", "China growth, liquidity and geopolitical risk", ("China PMI", "PBoC", "Hong Kong session"), ("AUD/USD", "AUS200"), 1),
    "RUS2000": ("Russell 2000", "US yields, domestic growth and risk appetite", ("FOMC", "CPI", "NFP"), ("SPX500", "US10Y"), 1),
}


def _commodity_profile(symbol: str, display: str, asset_class: AssetClass, related: Sequence[str], drivers: Sequence[str]) -> AssetProfile:
    return AssetProfile(
        symbol=symbol, asset_class=asset_class, display_name=display,
        active_sessions=("London", "New York"), primary_drivers=tuple(drivers),
        event_drivers=("Fed", "USD", "global supply/demand", "geopolitics"), related_assets=tuple(related),
        preferred_timeframes=ALL_TIMEFRAMES[:-1] if asset_class == AssetClass.ENERGY else ALL_TIMEFRAMES,
        precision=3 if symbol in {"COPPER", "NATGAS"} else 2, news_sensitivity="high",
        analysis_priorities=("higher-timeframe structure", "USD context", "supply/demand", "volatility anomaly gate"),
        risk_flags=("Rollover and isolated data spikes require anomaly validation.",),
        notes="Selected commodity uses TwelveData and closed-candle anomaly screening.",
        correlation_rules=tuple(CorrelationRule(item, "positive", 15, f"{item} is catalogue correlation context.") for item in related),
        minimum_rr=1.7,
    )


def _crypto_profile(symbol: str, display: str) -> AssetProfile:
    return AssetProfile(
        symbol=symbol, asset_class=AssetClass.CRYPTO, display_name=display,
        active_sessions=("Crypto 24/7",), primary_drivers=("global liquidity", "risk sentiment", "USD", "crypto adoption"),
        event_drivers=("regulation", "ETF flows", "exchange/security headlines", "Fed liquidity"),
        related_assets=("DXY", "VIX", "NAS100"), preferred_timeframes=ALL_TIMEFRAMES,
        precision=2, news_sensitivity="very high",
        analysis_priorities=("24/7 liquidity", "weekend volatility", "risk sentiment", "crypto-specific headline risk"),
        risk_flags=("Weekend liquidity and exchange-specific dislocations can increase slippage.",),
        notes="Crypto is evaluated as a 24/7 high-volatility market.",
        correlation_rules=(
            CorrelationRule("DXY", "inverse", 20, "USD strength often pressures crypto liquidity."),
            CorrelationRule("VIX", "inverse", 15, "Risk-off volatility can pressure crypto."),
        ), minimum_rr=2.0,
    )


def _index_profile(symbol: str) -> AssetProfile:
    display_name, drivers, events, related, precision = _INDEX_DETAILS[symbol]
    is_japan = symbol == "JPN225"
    rules = []
    if symbol in {"NAS100", "US30", "SPX500", "RUS2000"}:
        rules.append(CorrelationRule("VIX", "inverse", 25, "Higher VIX contradicts long equity-index setups."))
    if symbol == "NAS100":
        rules.extend((CorrelationRule("US10Y", "inverse", 25, "Higher yields can pressure duration-sensitive technology shares."), CorrelationRule("SPX500", "positive", 15, "Broad US equity direction can confirm Nasdaq.")))
    return AssetProfile(
        symbol=symbol,
        asset_class=AssetClass.INDEX,
        display_name=display_name,
        active_sessions=("Tokyo", "London") if is_japan else ("London", "New York"),
        primary_drivers=(drivers, "risk sentiment", "opening-session liquidity"),
        event_drivers=events,
        related_assets=related,
        preferred_timeframes=ALL_TIMEFRAMES,
        precision=precision,
        news_sensitivity="high",
        analysis_priorities=("cash-session open", "higher-timeframe structure", "index correlation", "rate sensitivity"),
        risk_flags=("Opening-session volatility can invalidate a premature breakout.", "High-impact macro data requires a news-risk gate."),
        notes="Index analysis should distinguish cash-session behaviour from overnight futures movement.",
        correlation_rules=tuple(rules),
        confidence_weights={"technical": 1.1, "macro": 1.2, "session": 1.2, "correlation": 1.1},
        minimum_rr=1.6,
    )


PROFILES: Mapping[str, AssetProfile] = {
    **{symbol: _forex_profile(symbol) for symbol in _FOREX_SYMBOLS},
    **_SPECIAL_PROFILES,
    **{symbol: _index_profile(symbol) for symbol in _INDEX_DETAILS},
    "NATGAS": _commodity_profile("NATGAS", "Natural Gas", AssetClass.ENERGY, ("WTI",), ("weather", "storage", "supply")),
    "COPPER": _commodity_profile("COPPER", "Copper", AssetClass.METAL, ("AUD/USD", "AUS200"), ("China demand", "industrial cycle", "USD")),
    "PLATINUM": _commodity_profile("PLATINUM", "Platinum", AssetClass.METAL, ("XAU/USD", "XAG/USD"), ("USD", "auto demand", "South African supply")),
    "PALLADIUM": _commodity_profile("PALLADIUM", "Palladium", AssetClass.METAL, ("PLATINUM",), ("USD", "auto demand", "Russian supply")),
    "BTC/USD": _crypto_profile("BTC/USD", "Bitcoin"),
    "ETH/USD": _crypto_profile("ETH/USD", "Ethereum"),
}


def get_asset_profile(symbol: str) -> AssetProfile:
    """Return the V2 profile or fail clearly for an unprofiled instrument."""

    try:
        return PROFILES[symbol]
    except KeyError as exc:
        raise ValueError(f"No Asset Intelligence profile exists for {symbol!r}.") from exc


def list_asset_profiles(asset_class: AssetClass | None = None) -> tuple[AssetProfile, ...]:
    """Return profiles in a stable order, optionally filtered by asset class."""

    profiles = tuple(PROFILES[symbol] for symbol in sorted(PROFILES))
    if asset_class is None:
        return profiles
    return tuple(profile for profile in profiles if profile.asset_class == asset_class)
