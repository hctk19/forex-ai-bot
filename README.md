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

## Piyasa verisi ve son fiyat

`XAU/USD`, `XAG/USD`, `WTI`, `BRENT` ve `NATGAS` tarihsel mumlarında IG kalıcı CHART/REST ailesi, ardından açıkça `proxy_type=futures` olarak işaretlenen Yahoo kontratları kullanılır. TwelveData emtia rotası varsayılan olarak kapalıdır. Yahoo'nun native M15 serisi güncel değilse yalnız tam ve bitişik üç M5 mumundan güvenli M15 üretilir; M5 de güncel değilse sistem toleransı genişletmez ve sinyali engeller.

Actionable bir aday Telegram'a gönderilmeden hemen önce bütün 48 enstrüman için IG'den tek bir güncel market snapshot'ı alınır. BUY işlem fiyatı ask, SELL işlem fiyatı bid kabul edilir; spread, fiyat yaşı, giriş bandı ve bu gerçek fiyatla yeniden hesaplanan RR geçmezse aday `SETUP_WATCH` olur. Emtialarda kullanılabilir Lightstreamer fiyatı varsa REST yerine o kullanılır. Gecikmeli (`DELAY`) fiyat canlı yürütme fiyatı olarak kullanılamaz. Entegrasyon emir/pozisyon/dealing endpointi içermez.

IG hem PRICE hem REST fiyatını gecikmeli işaretlerse yalnız beş denetlenmiş emtiada (`XAU/USD`, `XAG/USD`, `WTI`, `BRENT`, `NATGAS`) taze ve tamamlanmış IG M5 kapanışı manuel-doğrulama referansı olabilir. Bu mod canlı bid/ask üretmez, spreadi doğrulanmış saymaz ve Telegram'da belirgin gecikmeli-fiyat uyarısı gösterir; kullanıcı güncel IG fiyatının hâlâ giriş bandında olduğunu ve spreadi işlemden önce kontrol etmelidir. M5 eskiyse, IG kaynağı değilse, piyasa yeni işleme açık değilse veya planın giriş/RR kontrolleri geçmiyorsa aday yine engellenir. Mod `IG_DELAYED_COMMODITY_M5_FALLBACK_ENABLED=false` ile kapatılabilir; varsayılan M5 kapanış yaşı sınırı `IG_DELAYED_COMMODITY_M5_MAX_AGE_SEC=900` değeridir.

IG ayarları yalnızca ortam değişkenlerinden okunur: `IG_API_KEY`, `IG_IDENTIFIER`, `IG_PASSWORD`, `IG_ENVIRONMENT=DEMO|LIVE`. MT5 sembolü ile IG REST EPIC aynı kabul edilmez; EPIC authenticated market search ile bulunur ve kalıcı cache'e yazılır.

## Hard güvenlik ve bütünsel AI incelemesi

Dokuz doğrulanmış resmî RSS/Atom kaynağı varsayılan olarak etkindir. `NEWS_RSS_URLS` bunları genişletebilir; `NEWS_RSS_MODE=override` ile tamamen değiştirebilir. 24 saatten eski içerikler varsayılan olarak güncel kanıt sayılmaz.

`OPENAI_FEATURES_ENABLED=false` varsayılandır; haber AI, web araştırması ve nihai AI incelemesi hiç çağrılmaz. Bu mod AI'sız gevşek fallback değildir. Geçersiz veya fazla dar SL, karşıt bölge içinde giriş, eksik trend kanıtı, mutlak güven tabanı altı ve emtialarda zaman dilimleri arası fiyat ölçeği uyumsuzluğu hard-block olarak kalır. Bollinger/RSI uzaması, ılımlı düşük güven, MTF çatışması, zayıf rejim ve momentum çelişkisi AI kapalıyken yine `SETUP_WATCH` olur.

OpenAI açıldığında hard-block taşımayan A/A+ adayların bağlamsal riskleri web araştırması ve bütünsel nihai incelemeye gider. Nihai model yalnız teknik göstergelere bakmaz: veri bütünlüğü, M5-H4 giriş zamanlaması, D1-W1 bağlamı, yapı/bölgeler, volatilite, seans, canlı yürütme, ekonomik takvim, güncel haber, korelasyon, hareketin fiyatlanmış olma ihtimali ve gerçek RR birlikte değerlendirilir. `APPROVE` için güncel giriş zamanlaması, kabul edilebilir veri/olay/korelasyon/seans koşulları, makul seviyeler ve minimum AI güveni zorunludur. Güçlü karşıt web kanıtı, `WAIT_RETEST`, veri sorunu veya yetersiz kanıt sinyali engeller.

Aktif günlerde daha yüksek sinyal kapasitesi için Render'da `OPENAI_MAX_CALLS_PER_DAY=30` kullanın. Web araştırması ve nihai inceleme ayrı çağrılardır; daha düşük günlük çağrı sınırı AI tarafından incelenebilecek aday sayısını doğrudan azaltır. Kod günlük sinyal kotası doldurmak için hard güvenliği aşmaz.

## Sonuç takibi

Üretilen BUY/SELL planları SQLite içinde giriş bandı, son yürütme referansı, SL ve TP seviyeleriyle tutulur. Normal modda bu referans gerçek IG bid/ask işlem fiyatıdır; açıkça uyarılan gecikmeli emtia modunda tamamlanmış IG M5 kapanışıdır. İşlem giriş bandına değmeden sonuçlandırılmaz; girişten sonra TP1/SL sırası kapanmış mumlarla değerlendirilir. Aynı mum içinde hem TP1 hem SL görülürse sıra bilinmediği için sonuç `AMBIGUOUS`, tetiklenmediyse `NOT_TRIGGERED`, dört saat içinde ikisi de olmadıysa `UNRESOLVED` kalır. Yalnız kesin WIN/LOSS sonuçları realized winrate ve art arda kayıp korumasına girer. Art arda üç gerçek 4h kayıpta yeni sinyaller varsayılan olarak 12 saat `SETUP_WATCH` durumuna alınır; süre dolunca koruma otomatik açılır.

Telegram varsayılan olarak kapalıdır. Çıktıyı doğruladıktan sonra `V2_TELEGRAM_ENABLED=true` kullanın. Reddedilmiş adaylar actionable BUY/SELL olarak gönderilmez.

## 26 Ağustos sinyal darboğazı düzeltmesi

- M5'ten üretilmiş M15/H1 mumlarının tazelik yaşı mumun açılışından değil,
  tamamlandığı andan hesaplanır. Böylece taze IG M5 ailesinden türetilen geçerli
  bir M15 mumunun yalnız açık-zaman damgası nedeniyle `EXECUTION_GATE` tarafından
  yanlış engellenmesi önlenir.
- İki kapanışla kırıldığı ve ayrı retestte yeni rolünü koruduğu kanıtlanan eski
  pivot, aynı seviye için artık karşıt hedef sayılmaz. Eşleşmeyen veya kırılımı
  doğrulanmamış gerçek destek/dirençler atlanmaz.
- Minimum RR denetimi ve yakın-aday sıralaması en uzaktaki TP'yi değil yayımlanan
  TP1'i kullanır. `TARGET_SELECTION_SUMMARY`, `SIGNAL_GATE_AUDIT` ve yakın aday
  metriği aynı RR gerçeğini gösterir.

Bu değişiklikler günlük sinyal kotası zorlamaz; minimum RR, stop mesafesi,
fiyat-hareketi çelişkisi ve nihai IG yürütme güvenliği değişmemiştir.

## Hedef kırılımı ve retest izleyicisi

Güçlü ve kesin hizalı bir aday yalnız yakın M5/M15 mikro hedef nedeniyle minimum
RR altında kalırsa, arkasında değişmemiş minimum RR'yi sağlayan gerçek bir hedef
bulunması koşuluyla `TARGET_BREAKOUT_WATCH` kaydı açılabilir. Bu kayıt sinyal
üretmez. Yakın bölgenin ATR tamponu ötesinde iki ardışık tamamlanmış M5 kapanışı
ve bunlardan sonra ayrı bir M5 retestinin yeni tarafı koruması gerekir.

Doğrulama sonrasında yalnız izlenen tek bölge hedef listesinden çıkarılır ve
plan baştan hesaplanır. Sıradaki bölge de RR'yi engelliyorsa işlem hâlâ WAIT
kalır ve gerekirse yeni bölge ayrı ayrı izlenir. H4/D1/W1 bölgesi doğrudan mikro
izleyiciye alınmaz; manipülasyon rejimi, fiyat hareketi/korelasyon çelişkisi,
minimum RR, stop, kalite, AI ve son IG yürütme kapıları hiçbir aşamada atlanmaz.
