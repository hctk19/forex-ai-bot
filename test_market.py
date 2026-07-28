from market_data import MarketData

market = MarketData()

print(market.get_current_price("US100"))
print(market.get_current_price("XAUUSD"))
print(market.get_current_price("EURUSD"))
