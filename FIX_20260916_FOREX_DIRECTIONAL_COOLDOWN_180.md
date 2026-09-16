# 16 Eylül 2026 — Forex aynı sinyal tekrar engeli

- `SYMBOL_SIGNAL_COOLDOWN_MINUTES` varsayılanı 60 → **180 dakika**.
- SQLite'da `(symbol, decision)` başına bağımsız son bildirim tutularak BUY → SELL → BUY döngüsünde ilk BUY'ın cooldown geçmişi kaybolmaz.
- Eski tek-satırlık 60 dakikalık kayıtlar mevcut timestamp üzerinden 180 dakikaya yükseltilir; eski daha uzun süre asla kısaltılmaz.
- Atomic `claim` ve başarısız Telegram gönderiminde yalnız ilgili claim'i geri alma korunur. Farklı semboller ayrı değerlendirilir. Karşı yöndeki gerçek setup diğer tüm safety ve final execution kontrollerinden tekrar geçmek zorundadır.
- Render ENV'de önceden `SYMBOL_SIGNAL_COOLDOWN_MINUTES=60` tanımlıysa bunu **180** yapın; ENV kod varsayılanını geçersiz kılar. `/var/data` persistent disk ve `V2_STATE_DIR=/var/data` ayarlı olmalıdır; ephemeral storage deploy sonrası geçmişi sıfırlar.

## Önemli sınır

XAU, XAG, NATGAS, BRENT, HK50, NAS100, GER40 için son 16 Eylül deploy logu bu istekte yok. Bu ailelerin bugün neden sinyal vermediği kanıtlanmadan trend/PA/RR/market/safety gate'leri gevşetilmedi. Bu paket yalnızca ispatlanmış Forex tekrar/cooldown sorununu düzeltir ve önceden uygulanan aile düzeltmelerini taşır. Güncel `CANDIDATE_TRACE`, `TREND_PATH`, `SIGNAL_GATE_AUDIT`, `SIGNAL_PIPELINE` ve `IG_STREAM_STATUS` kayıtlarıyla her ailenin güncel eleme sebebi doğrulanmalı.

Test: `PYTHONPATH=. pytest -q --ignore=tests/test_52_asset_budget_runtime.py` → 822 passed. Ağır 52-asset budget testi çalıştırılmadı.
