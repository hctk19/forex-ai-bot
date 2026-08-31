# Forced Daily Signal Quota — 2026-08-31

## Hedef

Piyasa açık ve güvenilir veri mevcutken günlük sinyal akışını 5 sinyale doğru zorlamak.

## Davranış

- Varsayılan günlük hedef: `FORCED_DAILY_SIGNAL_TARGET=5`.
- Kota yalnızca o gün kaydedilip teslim edilmiş BUY/SELL sayısı hedefin altındaysa çalışır.
- Her taramada en fazla bir aday yükseltilir; OpenAI ve son IG canlı yürütme kontrolü korunur.
- Yalnızca şu adaylar kota yoluna girebilir:
  - İlk engel `MIN_RR`.
  - Trend yolu `STRICT`.
  - Confirmation `NORMAL` veya `STRONG`.
  - Veri taze ve piyasa açık.
  - Volatilite, execution, trend, structure, price action, correlation, stop ve target kapıları geçmiş.
  - Manipulation, unknown ve news-driven rejimleri hariç.
  - Güven en az `%62`; karşıt trend ağırlığı en fazla `25`.
  - Yakın M5/M15 engelinin arkasında, değişmeyen minimum RR'yi sağlayan gerçek uzak hedef mevcut.
- Yapısal stop değiştirilmez ve minimum RR sayısal olarak düşürülmez.
- Kota sinyali Telegram'da açık uyarıyla normal A/A+ sinyalden ayrılır.
- AI tarafından reddedilen aynı sembol 90 dakika kota seçiminden çıkarılır.

## Veri sürekliliği

- `V2_STATE_DIR` açıkça verilmemişse ve `/var/data` yazılabilir durumdaysa Render kalıcı disk yolu otomatik seçilir.
- Kalıcı disk yoksa çalışma zamanı açık uyarı üretir.

## Varsayılan ortam değişkenleri

```text
FORCED_DAILY_SIGNAL_QUOTA_ENABLED=true
FORCED_DAILY_SIGNAL_TARGET=5
FORCED_QUOTA_MIN_CONFIDENCE=62
FORCED_QUOTA_MAX_OPPOSING_WEIGHT=25
FORCED_QUOTA_PROMOTIONS_PER_SCAN=1
FORCED_QUOTA_AI_REJECT_COOLDOWN_MINUTES=90
SIGNAL_DAY_TIMEZONE_OFFSET_HOURS=3
TARGET_BREAKOUT_WATCH_ALLOW_NORMAL_CONFIRMATION=true
TARGET_BREAKOUT_WATCH_MAX_OPPOSING_WEIGHT=25
```

## Değişmeyen sert engeller

- Kapalı piyasa veya eski veri
- Manipulation/unknown rejimi
- Geçersiz/yetersiz stop
- Uzak gerçek hedefin yapılamaması
- Son IG canlı yürütme engeli
- Kayıp serisi koruması
- OpenAI'nin nihai reddi veya kritik risk değerlendirmesi

## Doğrulama

- Tüm test paketi: `698 passed`.
