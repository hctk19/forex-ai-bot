# Quality-Aware AI Throughput Patch — 2026-09-03

## Amaç
Günlük sinyal kapasitesini artırırken AI APPROVE standardını ve gerçek hard safety gate'leri korumak.

## Değişiklikler
- RR near-miss AI bridge: profil RR'sinin yalnızca küçük sapmaları AI/web incelemesine taşınır.
  - Varsayılan oran: %95.
  - Mutlak RR tabanı: 1.50.
  - Örnek: 1.56 / 1.60 AI review'a gidebilir; 0.10 / 1.80 gidemez.
  - Normal 1.50 forex minimumu 1.50 altına düşmez.
- Güçlü intraday trend AI bridge: yalnız geçerli trade plan + STRONG_CONFIRMATION + M15/H1 aynı yön + H4 aynı/neutral ise trend near-miss AI review'a taşınabilir.
- AI rejection dedup: yakın zamanda aynı sembol+yön ve benzer referans fiyat bölgesinde AI tarafından reddedilmiş setup tekrar web/Trade AI maliyeti üretmez.
  - Varsayılan cooldown: 90 dakika.
  - Fiyat anlamlı ölçüde (varsayılan 0.75 ATR) değişirse yeni review tekrar açılır.
- Hiçbir bridge doğrudan Telegram onayı değildir. Web/Trade AI, live execution, cooldown ve delivery kontrolleri aynen zorunludur.

## Varsayılan env'ler
QUALITY_AWARE_AI_BRIDGE_ENABLED=true
AI_RR_NEAR_MISS_RATIO=0.95
AI_RR_NEAR_MISS_ABSOLUTE_FLOOR=1.50
AI_RR_NEAR_MISS_MIN_CONFIDENCE=72
AI_INTRADAY_TREND_BRIDGE_MIN_CONFIDENCE=70
AI_REJECTION_DEDUP_ENABLED=true
AI_REJECTION_DEDUP_MINUTES=90
AI_REJECTION_DEDUP_ATR=0.75

## Test
744/744 pytest passed.
