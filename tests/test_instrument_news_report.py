"""All 48 symbols remain visible even when many headlines share long URLs."""
import json,sqlite3
from contextlib import closing
from datetime import UTC,datetime
from market_analyst.assets import PROFILES
from market_analyst.instrument_journal import initialize,record_news
from market_analyst.instrument_news import report,route
from market_analyst.specialty_feeds import Feed,SpecialtyBatch
from market_analyst.news_macro import SourceArticle

def test_all_48_news_summaries_fit_telegram_budget_with_deduplicated_references():
    now=datetime(2026,11,24,18,0,tzinfo=UTC)
    feed=Feed("Official bank","https://official.test/rss",
              ("USD","EUR","GBP","JPY","CHF","CAD","AUD","NZD","NOK","SEK","HKD"))
    articles=[SourceArticle("Official announcement "*30,"Official bank",
        "https://official.test/"+str(i)+"/"+"a"*1000,now) for i in range(12)]
    batch=SpecialtyBatch(tuple(articles),tuple(dict(feed_id=feed.key,article=a) for a in articles),
        {feed.key:dict(available=True,validated_at=now.isoformat())},{feed.key:feed},now)
    with closing(sqlite3.connect(":memory:")) as db:
        initialize(db)
        for symbol in PROFILES:record_news(db,route(symbol,batch,now),now)
        text="\n".join(report(db))
    # Leave space for the 17 feed-health rows and Telegram's status header.
    assert len(text)<10500
    for symbol in PROFILES:assert symbol+":" in text
    assert text.count("Official announcement")<=8*6
    assert "Uzun kaynak URL" in text
