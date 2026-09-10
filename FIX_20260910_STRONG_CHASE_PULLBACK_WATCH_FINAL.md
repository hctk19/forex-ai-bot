# 2026-09-10 Strong CHASE Pullback Watch Final

## Amaç
WTI/BRENT/XAU/XAG/NATGAS ve ana endekslerde STRICT + STRONG_CONFIRMATION kurulumlarının CHASE_GATE nedeniyle tamamen kaybolmasını önlemek; chase korumasını kaldırmadan daha iyi entry için persistent pullback watch açmak.

## Davranış
- CHASE_GATE hala hard signal blocker'dır; mevcut fiyattan zorla BUY/SELL üretilmez.
- Yalnız seçili metal/energy/index marketlerinde, trend_path=STRICT, confirmation_tier=STRONG_CONFIRMATION, price_action_contradiction=false, trend opposing weight <= 5 ve confidence >= 68 ise watch açılır.
- Varsayılan pullback tetik mesafesi 0.35 ATR'dir.
- BUY için fiyat M5 low ile trigger seviyesine geri çekilirse; SELL için M5 high ile trigger seviyesine geri dönerse watch tek seferlik TRIGGERED olur.
- Tetik anında normal full pipeline aynı scan içinde yeniden çalışır. Trend, structure, manipulation, stop, target, minimum RR, AI ve live execution kuralları aynen zorunludur.
- Watch sinyal değildir ve hiçbir gate'i bypass etmez.

## ENV
CHASE_PULLBACK_WATCH_ENABLED=true
CHASE_PULLBACK_MIN_CONFIDENCE=68
CHASE_PULLBACK_MAX_OPPOSING_WEIGHT=5
CHASE_PULLBACK_TRIGGER_ATR=0.35
CHASE_PULLBACK_WATCH_TTL_MINUTES=180

## Test
810/810 pytest passed.
