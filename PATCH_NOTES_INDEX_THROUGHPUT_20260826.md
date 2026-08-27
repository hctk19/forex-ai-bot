# Index Freshness + Universe Throughput Fix — 26 Ağustos 2026

Bu paket önceki `SIGNAL_STARVATION_FRESHNESS_RR_TRUTH_FIX` sürümünün tamamını
içerir.

## Düzeltmeler

1. Native Yahoo/IG mumlarında tazelik yaşı mum kapanışından hesaplanır.
2. Yahoo geçerli fakat eski veri döndürürse yenileme sonucu artık sahte
   `SUCCESS` değil `STALE_AFTER_REFRESH` olur.
3. GER40, UK100, US30, NAS100 ve SPX500 intraday verileri için taze ve yeterli
   IG canonical seri önceliklidir; IG kullanılamazsa Yahoo güvenli fallback'tir.
4. Bu beş endeks PRICE + CHART Lightstreamer kapsamına alınmıştır.
5. BTC/USD ve ETH/USD aktif evrenden çıkarılmış, EUR/NOK ve GBP/SEK eklenmiştir.
6. Yalnız tek bir karşıt `rejection_wick`, bütün MTF yönü güçlü biçimde aynıysa,
   teknik yön aynıysa ve ADX teyitliyse zorunlu AI incelemesine ulaşabilir.
   Karşıt BOS/CHOCH, displacement ve false-breakout kesin engel kalır.

## Sinyal sayısı yaklaşımı

Son logda 22 yönlü adayın 19'u trend kapısını geçmişti; gerçek darboğaz bayat
endeks verisi ve düşük gerçek TP1 RR idi. Bu nedenle trend, minimum RR veya dar
stop güvenliği gevşetilmedi. Kapasite, sahte veri engellerini kaldırarak, iki
uyumlu FX çifti ekleyerek ve yalnız izole fitil çatışmasını AI'ya taşıyarak
artırıldı. Kod günlük sabit sinyal sayısını garanti etmez ve işlem zorlamaz.

## Ortam

Yeni zorunlu değişken yoktur. Varsayılan `IG_INDEX_INTRADAY_ENABLED=true`.
Ek index stream aboneliği istenmezse `false` yapılabilir; Yahoo fallback kalır.
