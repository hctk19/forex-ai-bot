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
}


def _forex_profile(symbol: str) -> AssetProfile:
    base, quote = symbol.split("/")
    base_bank, base_events, base_session = _CURRENCY_CONTEXT[base]
    quote_bank, quote_events, quote_session = _CURRENCY_CONTEXT[quote]
    sessions = tuple(dict.fromkeys((base_session, quote_session, "London", "New York")))
    is_yen_pair = "JPY" in (base, quote)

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
    )


_FOREX_SYMBOLS = (
    "EUR/USD", "GBP/USD", "USD/JPY", "USD/CHF", "USD/CAD", "AUD/USD", "NZD/USD",
    "EUR/JPY", "GBP/JPY", "AUD/JPY", "NZD/JPY", "CAD/JPY", "CHF/JPY",
    "EUR/GBP", "EUR/AUD", "EUR/CAD", "EUR/CHF", "EUR/NZD",
    "GBP/AUD", "GBP/CAD", "GBP/CHF", "GBP/NZD",
    "AUD/CAD", "AUD/CHF", "AUD/NZD", "NZD/CAD", "NZD/CHF", "CAD/CHF",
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
    ),
}


_INDEX_DETAILS: Mapping[str, tuple[str, str, tuple[str, ...], tuple[str, ...], int]] = {
    "GER40": ("Germany 40", "Eurozone growth, ECB, industrial demand", ("ECB", "Eurozone CPI", "German PMI"), ("EUR/USD", "UK100"), 1),
    "US30": ("Dow Jones 30", "US yields, cyclical growth, risk sentiment", ("FOMC", "CPI", "NFP", "major earnings"), ("SPX500", "US10Y"), 1),
    "NAS100": ("Nasdaq 100", "US rates, risk sentiment, technology earnings, liquidity", ("FOMC", "CPI", "NFP", "major earnings"), ("US10Y", "DXY", "SPX500"), 1),
    "SPX500": ("S&P 500", "US growth, earnings, US rates, risk sentiment", ("FOMC", "CPI", "NFP", "major earnings"), ("US30", "NAS100", "US10Y"), 1),
    "UK100": ("UK 100", "GBP, energy and financial sectors, Bank of England", ("BoE", "UK CPI", "UK labour data"), ("GBP/USD", "BRENT"), 1),
    "JPN225": ("Japan 225", "JPY, Bank of Japan, export demand, global risk sentiment", ("BoJ", "Japan CPI", "US equity session"), ("USD/JPY", "NAS100"), 1),
}


def _index_profile(symbol: str) -> AssetProfile:
    display_name, drivers, events, related, precision = _INDEX_DETAILS[symbol]
    is_japan = symbol == "JPN225"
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
    )


PROFILES: Mapping[str, AssetProfile] = {
    **{symbol: _forex_profile(symbol) for symbol in _FOREX_SYMBOLS},
    **_SPECIAL_PROFILES,
    **{symbol: _index_profile(symbol) for symbol in _INDEX_DETAILS},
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
