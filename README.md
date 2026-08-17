# Forex AI Analyst V2

İnsan tarafından uygulanacak işlemler için analiz üreten, otomatik emir açmayan V2 piyasa tarayıcısıdır. Aktif evren 48 enstrümandır. `COPPER`, `PALLADIUM`, `PLATINUM` ve `RUS2000` aktif tarayıcıdan çıkarılmıştır.

## Çalıştırma

1. `.env.example` dosyasını `.env` olarak kopyalayın.
2. `pip install -r requirements.txt`
3. Tek tarama: `RUN_ONCE=true python main.py`
4. Sürekli çalışma: `python main.py`

Render başlangıç komutu: `python main.py`

## Kalıcı durum

Signal memory, rolling signal rate, realized winrate ve cooldown aynı SQLite durum
dizinini kullanır. Render üzerinde deploy/restart sonrasında bu kayıtların korunması
için persistent disk bağlayın, `V2_STATE_DIR` değerini diskin mutlak mount yoluna
(örneğin `/var/data`) ayarlayın ve `V2_PERSISTENT_STORAGE=true` kullanın. Persistent
disk olmadan Render'ın yerel dosya sistemi geçicidir; kod mevcut olmayan geçmiş
kayıtları yeniden üretmez.

## Piyasa verisi

`XAU/USD`, `XAG/USD`, `WTI`, `BRENT` ve `NATGAS` için öncelikli kaynak, geçerli market discovery sonucu varsa IG REST API'dir. IG entegrasyonu yalnızca oturum, market arama, market snapshot ve tarihsel fiyat endpointlerini kullanır; emir/pozisyon/dealing endpointi içermez. IG kullanılamazsa mevcut TwelveData rotaları, ardından açıkça `proxy_type=futures` olarak işaretlenen Yahoo vadeli kontratları devreye girer.

IG ayarları yalnızca ortam değişkenlerinden okunur: `IG_API_KEY`, `IG_IDENTIFIER`, `IG_PASSWORD`, `IG_ENVIRONMENT=DEMO|LIVE`. MT5 sembolü ile IG REST EPIC aynı kabul edilmez; EPIC authenticated market search ile bulunur ve kalıcı cache'e yazılır.

## Haber ve son kontrol

Dokuz doğrulanmış resmî RSS/Atom kaynağı varsayılan olarak etkindir. `NEWS_RSS_URLS` bunları genişletebilir; `NEWS_RSS_MODE=override` ile tamamen değiştirebilir. 24 saatten eski içerikler varsayılan olarak güncel kanıt sayılmaz.

OpenAI web araştırması yalnızca tüm deterministik kapıları geçmiş A/A+ BUY/SELL adaylarında çalışır. Responses API'nin yerleşik `web_search` aracı kullanılır; sonuç ve gerçek kaynaklar kalıcı cache/memory içinde tutulur. Varsayılan olarak web araştırması ve nihai AI incelemesi zorunludur. Actionable Telegram sinyali için AI kararı `APPROVE`, `levels_plausible=true` ve `risk_acceptable=true` olmalıdır.

Telegram varsayılan olarak kapalıdır. Çıktıyı doğruladıktan sonra `V2_TELEGRAM_ENABLED=true` kullanın. Reddedilmiş adaylar actionable BUY/SELL olarak gönderilmez.
