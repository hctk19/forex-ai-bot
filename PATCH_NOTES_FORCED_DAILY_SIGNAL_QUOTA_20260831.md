# Günlük 5–10 Sinyal Bandı Düzeltmesi — 2026-08-31

## Düzeltilen üretim hatası

`_candidate_diagnostic` piyasa açıklığı ve veri tazeliğini loglanabilir `"true"` / `"false"`
metinleri olarak üretirken kota seçicisi yalnızca Python `True` değerini kabul ediyordu. Bu
nedenle uygun CHF/JPY ve USD/NOK gibi adaylar mevcut olsa da logda `eligible=0` görülüyordu.
Seçici artık hem gerçek boolean hem de güvenli biçimde serileştirilmiş boolean değerlerini
doğru okur.

## Yeni günlük davranış

- Varsayılan günlük bant: en az 5, hedef/üst sınır 10 teslim edilmiş BUY/SELL.
- Kota yolu 5 sinyalde durmaz; günlük sayı 10'a ulaşana kadar uygun yakın kaçanları tarar.
- Her taramada varsayılan olarak en fazla bir aday yükseltilir.
- Normal strateji sinyalleri korunur; kota yolu yalnızca güçlü `MIN_RR` yakın kaçanlarında çalışır.
- Uygun aday bulunamazsa artık toplu elenme nedenleri `FORCED_QUOTA_STATUS rejected=...`
  alanında görünür.

## Kota aday koşulları

- Piyasa açık ve veri taze.
- İlk engel `MIN_RR`; trend yolu `STRICT`.
- Confirmation `NORMAL` veya `STRONG`; manipulation/unknown/news-driven rejimi yok.
- Volatilite, execution, trend, structure, price action, correlation, stop ve target
  kapılarının tamamı geçmiş.
- Güven en az %62; karşıt trend ağırlığı en fazla 25.
- Öncelik, profil minimum RR'sini sağlayan mevcut uzak gerçek yapısal hedefe verilir.
- Uzak hedef yoksa yalnızca seçilmiş gerçek yapısal hedef RR >= 1.25 olduğunda kontrollü
  kota yolu kullanılabilir. Sentetik hedef üretilmez; yapısal stop değiştirilmez.
- Mevcut yetkili M5/M15 hedef kırılım izleme davranışı değiştirilmez; H1/H4 bariyerleri
  otomatik olarak atlanmaz.
- Nihai OpenAI incelemesi, canlı IG yürütme kontrolü, kayıp serisi koruması ve sembol
  cooldown'u çalışmaya devam eder. Kota adayında OpenAI değerlendirmesi varsayılan olarak
  danışmandır; `REJECT/NO_OPINION` deterministik ve canlı kontrolleri geçmiş kota sinyalini
  tek başına WAIT'e çeviremez.

## Ortam değişkenleri

```text
FORCED_DAILY_SIGNAL_QUOTA_ENABLED=true
FORCED_DAILY_SIGNAL_MINIMUM=5
FORCED_DAILY_SIGNAL_MAXIMUM=10
FORCED_QUOTA_MIN_CONFIDENCE=62
FORCED_QUOTA_MAX_OPPOSING_WEIGHT=25
FORCED_QUOTA_MIN_REAL_RR=1.25
FORCED_QUOTA_PROMOTIONS_PER_SCAN=1
FORCED_QUOTA_AI_VETO_ENABLED=false
FORCED_QUOTA_AI_REJECT_COOLDOWN_MINUTES=90
SIGNAL_DAY_TIMEZONE_OFFSET_HOURS=3
```

Eski sürümde kullanılan `FORCED_DAILY_SIGNAL_TARGET=5` artık bilinçli olarak etkisizdir;
böylece eski Render ortam değişkeni yükseltilen sistemi yeniden 5'te durdurmaz. Yeni üst
hedef yalnızca `FORCED_DAILY_SIGNAL_MAXIMUM` ile belirlenir.

Yeni loglarda `FORCED_QUOTA_AI_ADVISORY ... action=KEEP_ACTIONABLE` ve
`forced_quota_ai_advisory_passed=1` görülmesi, AI veto yerine danışman modunun çalıştığını
gösterir. Eski davranış istenirse `FORCED_QUOTA_AI_VETO_ENABLED=true` yapılabilir.

## 2026-09-01 FX final yürütme düzeltmesi

Üretim loglarında EUR/JPY kotadan A+ olarak geçirildiği ve AI advisory yolunda
actionable kaldığı halde son IG REST kotasyonunun `IGUnavailable` ile her
taramada SETUP_WATCH'a çevrildiği görüldü. FX son kotasyon hatasında sistem artık:

- yalnızca taze tamamlanmış M5 FX kapanışını manuel referans olarak kullanır,
- giriş bandını ve gerçek RR'ı bu referansla yeniden doğrular,
- spreadi doğrulanmış saymaz ve Telegram'da manuel fiyat/spread kontrolü ister,
- eski/stale, piyasa kapalı, giriş bandı kaçmış veya RR düşmüş planı yine bloklar.

Yapılandırma:

```env
FX_MANUAL_M5_FALLBACK_ENABLED=true
FX_MANUAL_M5_MAX_AGE_SEC=900
```

## 2026-09-01 atomik tekrar-sinyal engeli

EUR/SEK kota planının art arda üç taramada Telegram'a gönderilebildiği üretimde
görüldü. Eski akış cooldown kaydını Telegram gönderiminden sonra yazdığı için
kontrol/gönderim arasında yarış ve gönderim sonrası kayıt hatası penceresi vardı.

Yeni akış:

- Telegram çağrısından önce SQLite üzerinde atomik sembol rezervasyonu alır,
- aynı anda veya sonraki taramada gelen aynı sembolü göndermeden bloklar,
- kota sinyallerinde en az 180 dakika tekrar baskılama uygular,
- Telegram gönderimi başarısızsa yalnız kendi rezervasyonunu geri bırakır,
- aynı günkü aynı `sembol+yön` kayıtlarını kota hesabında yalnız bir kez sayar,
- logda `SIGNAL_DUPLICATE_SUPPRESSED` üretir.

```env
FORCED_QUOTA_REPEAT_SUPPRESSION_MINUTES=180
```
