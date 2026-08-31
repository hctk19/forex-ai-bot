# Controlled Filter Balance — 2026-08-31

Bu sürüm son üretim loglarındaki gerçek darboğazlara odaklanır. Minimum RR,
güvenli stop mesafesi, veri tazeliği, piyasa açıklığı, spread, final IG yürütme
ve AI onay kapıları gevşetilmemiştir.

## Değişiklikler

- Yüksek etkili takvim olayı yalnızca gerçek zaman penceresinde sert engeldir.
  Sembol ile ilgili olup pencere dışında kalan bir olay artık sırf takvim
  listesinde bulunduğu için `NO_TRADE` üretmez.
- Varsayılan haber penceresi olaydan önce 20, olaydan sonra 15 dakikadır.
  `NEWS_BLOCK_BEFORE_MIN` ve `NEWS_BLOCK_AFTER_MIN` ile değiştirilebilir.
- `STRICT` trend yolu artık toplam karşıt ağırlık dominant ağırlıktan yüksekken
  üretilemez. Tek başına W1 arka plan çelişkisi, güçlü intraday çoğunluğu
  geçersiz kılmaz.
- `TARGET_BREAKOUT_WATCH_MIN_CONFIDENCE` varsayılanı 68'den 65'e indirildi.
- `TARGET_BREAKOUT_WATCH_MAX_DISTANCE_ATR` varsayılanı 0.65'ten 0.80'e
  çıkarıldı.

Target watch değişikliği doğrudan sinyal üretmez. Yakın M5/M15 karşıt bölge
nedeniyle RR düşükse aday yalnızca izlemeye alınır. Sonraki hedefe geçiş için
aynı bölgenin iki kapanışla kırılması ve ayrı bir retestin tutması zorunludur.

## Korunan güvenlikler

- Forex stop tabanı: 8 pip ve en az 1.00 ATR.
- Yapısal stop/target doğrulaması.
- Yapılandırılmış minimum RR: forex/endeks 1.5, metal 1.8.
- Piyasa açık, veri tazeliği, spread ve yürütme kapıları.
- Manipülasyon ve bilinmeyen rejim sert engelleri.
- Fiyat hareketindeki yapısal çelişki kuralları.
- Final AI ve canlı IG yürütme kontrolleri.

## Doğrulama

- Tam test paketi: `694 passed`.
- Yeni regresyonlar: asimetrik haber penceresi, pencere dışı takvim olayı,
  dominant/karşıt trend tutarlılığı ve %66 güvenli target-watch kaydı.
