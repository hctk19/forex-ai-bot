# Signal Starvation Truth Fix — 26 Ağustos 2026

Bu paket bir önceki `IG_DELAYED_PRICE_SAFE_M5_FALLBACK` sürümünün tamamını içerir.

## Düzeltilenler

1. `M5_RESAMPLE_SUCCESS` ile üretilen M15/H1 mumlarının yaşı, mum açılışından
   değil kapanışından ölçülür. Provider'ın doğruladığı close-age değeri execution
   ve telemetri tarafından aynen kullanılır.
2. Aynı fiyat aralığında iki kapanış + ayrı retest ile doğrulanmış rol değişimi
   varsa eski pivot hedef listesinden çıkarılır. Eşleşmeyen gerçek bölge, M15/H1/H4
   engeli veya yalnız wick ile aşılmış seviye atlanmaz.
3. Minimum RR kayıtları, aday sıralaması ve denetim logları `max(TP1..TP3)` yerine
   yayımlanan `TP1` RR değerini kullanır.

## Değişmeyen güvenlikler

- Minimum RR eşikleri
- Stop/TP mesafe tabanları
- Trend, fiyat hareketi ve korelasyon hard-block koşulları
- AI/web zorunluluğu ve maliyet limitleri
- IG gecikmeli fiyat uyarısı ve manuel doğrulama şartı
- Günlük sinyal kotası için işlem zorlama yasağı

## Deploy

Yeni ortam değişkeni gerekmez. ZIP'i önceki sürümün yerine deploy edin.

Beklenen yeni doğrulama:

- Resampled M15 tazeyse `CANDIDATE_TRACE` içinde aynı mum için
  `data_fresh=true` görülmeli.
- Doğrulanmış rol değişimi oluşursa `TARGET_CANDIDATE_AUDIT` içinde
  `decision_reason=CONFIRMED_BREAKOUT_RETEST_INVALIDATED` görülebilir.
- `SIGNAL_GATE_AUDIT ... gate=MIN_RR` satırındaki `actual`, TP1 RR ile aynı olmalı.
