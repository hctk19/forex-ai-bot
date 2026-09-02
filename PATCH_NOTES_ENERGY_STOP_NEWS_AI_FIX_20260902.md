# Enerji Stop ve Haber AI Düzeltmesi — 2026-09-02

## Düzeltilenler

- İşlem planı ile son sıkı güvenlik kapısı aynı varlık-sınıfı ATR stop tabanını kullanır.
- FX 1,00 ATR, endeks 1,00 ATR, metal/enerji 1,10 ATR ve kripto 1,20 ATR tabanları plan aşamasında uygulanır.
- Stop yalnız mevcut yapısal geçersizlik seviyesinin dışına genişletilir; hedefler taşınmaz ve bütün RR değerleri yeni gerçek risk üzerinden yeniden hesaplanır.
- Böylece Brent örneğindeki `0,77 ATR plan PASS -> STOP_TOO_TIGHT` çelişkisi giderildi.
- `NEWS_AI_MAX_CALLS_PER_SCAN=1` ile haber analizi yeniden açıldı.
- Haber, web araştırması ve işlem son kontrolünün aynı taramada çalışabilmesi için toplam tarama limiti 3 oldu.
- Günlük toplam OpenAI sınırı 10 çağrı olarak korunur.
- Eski dağıtımlarda kalan `OPENAI_MAX_CALLS_PER_SCAN=2` ve
  `NEWS_AI_MAX_CALLS_PER_SCAN=0` değerleri çalışma anında sırasıyla 3 ve 1
  tabanına geçirilir; böylece eski `.env` dosyası düzeltmeyi etkisiz bırakamaz.

## Güvenlik notu

Bu değişiklik kalite veya güven eşiğini düşürmez. Stop genişletilince minimum RR bozulursa aday yine elenir. Adayın Telegram sinyaline dönüşmesi için sermaye-koruma kalite ve güven koşullarını ayrıca geçmesi gerekir.
