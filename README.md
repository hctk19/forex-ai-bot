# Current PAPER family strategies

The production PAPER path now uses independent Forex, metals, energy and index
planners. See [V3_FAMILY_STRATEGIES.md](V3_FAMILY_STRATEGIES.md) for frozen rules,
activation, limitations, cleanup and validation. `/basari` reports all retained
main-journal wins/losses by group, version and instrument; `/stratejiler` shows
which rules and vetoes are active. No broker orders or automatic policy changes.

# Forex AI Analyst V2

> **Current V3 paper operation**
>
> This runtime is a demo with deterministic agent feedback, not eight independent LLM traders. Passing software tests does not validate profitability. Final AI approval is disabled by the production entry point; no broker orders are enabled.
>
> In the configured Telegram chat, send bare commands:
> - `/durum`: scan freshness and aggregate paper results.
> - `/pozisyonlar`: open positions and recent resolved/ambiguous outcomes.
> - `/piyasalar`: observed non-FX instrument coverage and blocker counts.
> - `/veri`: latest data-health warnings.
> - `/ajanlar`: recent review codes plus timestamped agent messages and actions.
> - `/adaylar`: most recent observed directional non-FX candidates and final veto evidence.
> - `/kayiplar`: last six resolved losses, stored entry evidence and recorded exits.
> - `/deneyler`: separate forward-paper experiment samples, results and proposals.
>
> Missing or stale records are not proof of zero positions or a healthy feed. Historical rows cannot reconstruct evidence that was never stored. All times in these reports are UTC.
> Commands reuse existing Telegram credentials and restrict replies to `TG_CHAT_ID`. Set `TG_STATUS_COMMANDS_ENABLED=false` to disable them. Polling does not delete a webhook or take over another consumer; a webhook/other poller conflict requires deployment diagnosis.
> The atomic notebook is `v3_pozisyon_defteri.txt` beside the state database. Main paper history is retained; scan diagnostics expire after five days. No automatic code changes or experiment promotion occur.
>
> **Deployment check:** a merged GitHub change is not proof that Render deployed it. Verify the running commit and fresh Telegram output separately.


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

Kod `/var/data` diskini açılışta otomatik algılar ve proje dizinindeki mevcut
durum dosyalarını, diskte aynı adlı daha yeni bir dosya yoksa bir kez taşır.
PostgreSQL bağlantısı üç kez denenir; başarısız olursa emtia mumları da aynı
kalıcı diskteki SQLite deposuna düşer. Render panelindeki tek seferlik kurulum
adımları `RENDER_PERSISTENT_DISK_SETUP.md` dosyasındadır.

Telegram tarafından başarıyla teslim edildiği doğrulanan BUY/SELL sinyalleri aynı
kalıcı dizindeki `sent_trade_journal.csv` dosyasına otomatik aktarılır. Dosya; giriş
bandı, SL/TP, kalite, güven, kota işareti ve 15 dakika/1 saat/4 saat sonuçlarını
içerir. `gercek_*`, `bakiye_usd` ve `kullanici_notu` sütunları manuel broker
kayıtları içindir ve dosya yenilenirken korunur. Bot Telegram sinyalinin gerçekten
açıldığını varsaymaz ve gerçek P&L üretmez. Farklı yol gerekiyorsa
`SENT_TRADE_JOURNAL_PATH` kullanılabilir.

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

## Dört saatlik sinyal-yok Telegram raporu

`NO_SIGNAL_REPORT_ENABLED=true` iken dört saat boyunca Telegram'a doğrulanmış
bir BUY/SELL gönderilmezse bot tek bir ayrıntılı durum raporu yollar. Rapor her
beş dakikalık taramada tekrar edilmez. Başarıyla gönderildikten sonra yeni dört
saatlik pencere başlar; arada gerçek bir sinyal gönderilirse sinyal-yok sayacı
da o anda sıfırlanır.

Rapor SQLite üzerinde kalıcı biriken gerçek tarama kanıtlarından üretilir:
tarama ve enstrüman sayısı, en sık hard-block nedenleri, ham BUY/SELL yönlerinden
RR ve kaliteye kadar sinyal hunisi, AI/web inceleme sayıları, XAU/USD, XAG/USD,
BRENT, WTI, NATGAS ve NAS100 için son durum ile en yakın üç aday gösterilir.
Rapor için OpenAI çağrısı yapılmaz ve işlem kotası zorlanmaz. Varsayılan süre
`NO_SIGNAL_REPORT_INTERVAL_HOURS=4`; öncelikli liste
`NO_SIGNAL_REPORT_PRIORITY_SYMBOLS` ile değiştirilebilir. Render yeniden
başlasa bile pencerenin korunması için `V2_STATE_DIR` persistent diske bağlı
olmalıdır.

## Sermaye koruma modu

`CAPITAL_PROTECTION_MODE=true` iken zorunlu günlük sinyal kotası, ortamda eski
ayarlarla açık görünse bile çalışmaz. Aktif 48 enstrümanın tamamı her taramada
değerlendirilir. Yalnız A+, en az `%68` güvenli, zorunlu
güncel web araştırması ile nihai AI onayı alan ve gerçek IG bid/ask kontrolünden
geçen adaylar gönderilebilir. XAU/USD, XAG/USD, WTI, BRENT ve NATGAS için IG
fiyatı gecikmeli olduğunda en fazla 15 dakikalık tamamlanmış IG M5 referansı;
piyasa açıklığı, giriş bandı ve RR yeniden doğrulanarak kullanılabilir. Bu yol
spreadi doğrulanmış canlı fiyat sayılmaz ve Telegram mesajı işlem öncesi güncel
IG fiyatı/spread kontrolünü zorunlu tutar. NAS100, SPX500, US30, GER40 ve UK100
için de yalnız `STRICT` trend, güçlü teyit, A+, en az `%70` güven ve AI `APPROVE`
koşuluyla aynı denetlenmiş tamamlanmış-IG-M5 yolu kullanılabilir. FX'te manuel
M5 referansı sermaye koruma modunda yeterli sayılmaz. Günlük sinyal hedefi veya üst sınırı yoktur; aynı taramada geçen bütün
adaylar ayrı ayrı AI/web kontrolü alır. Yeni stratejinin son sekiz kesin 4h
sonucundaki başarı `%40` altına düşerse yeni sinyaller manuel incelemeye kadar
kapanır. İki art arda kayıpta 48 saat koruma uygulanır.

AI/web bütçesi aynı anda oluşan bütün adaylara yetmezse inceleme sırası
XAU/XAG, Brent/WTI/NATGAS, NAS100 ve diğer endeksler, ardından Forex olacak
şekilde fırsat kapasitesi yüksek gruplara öncelik verir. Bu öncelik hiçbir
geçersiz kurulumu BUY/SELL'e yükseltmez.

Risk sabit dolar tutarıyla verilmez. Sinyal güveni, AI güveni, teyit seviyesi ve
rejime göre `%0.50` temkinli, `%0.75` standart veya `%1.00` seçkin özsermaye
riski önerilir. Lot, IG'deki güncel giriş ile SL mesafesine göre ayrıca
hesaplanmalıdır. Demo etiketi istenirse `CAPITAL_PROTECTION_PAPER_ONLY=true`
olarak yeniden açılabilir.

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

## Offline Research / Backtest V2

Canlı eşikleri tahminle değiştirmek yerine `backtest_engine.py`, `research_engine.py`,
`calibration_engine.py` ve `learning_engine.py` ile TP/SL/AMBIGUOUS/NOT_TRIGGERED
outcome replay, expectancy, confidence calibration, asset/regime segmentasyonu ve
threshold sweep yapılabilir. `learning_engine.py` yalnız öneri üretir; canlı ağırlıkları
automatik değiştirmez. Ayrıntılar: `FIX_20260910_BACKTEST_V2_CALIBRATION_EXPECTANCY_RESEARCH.md`.
