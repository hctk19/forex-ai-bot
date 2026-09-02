# 4 Saatlik Sinyal-Yok Telegram Raporu — 2 Eylül 2026

- Dört saat boyunca doğrulanmış BUY/SELL Telegram teslimatı yoksa ayrıntılı
  tanı raporu gönderilir.
- Her taramanın blocker dağılımı, sinyal hunisi, AI/web aşamaları, öncelikli
  emtia/endeks durumu ve yakın adayları SQLite'ta kalıcı tutulur.
- Gerçek bir BUY/SELL teslim edilirse dört saatlik pencere sıfırlanır.
- Başarılı rapordan sonra bir sonraki pencere başlar; aynı rapor her taramada
  tekrarlanmaz.
- Telegram teslimatı başarısızsa pencere tüketilmez ve sonraki taramada yeniden
  denenir.
- Rapor deterministiktir; OpenAI çağrısı veya ek piyasa verisi isteği yapmaz.
- Varsayılan öncelikli görünüm: XAU/USD, XAG/USD, BRENT, WTI, NATGAS, NAS100.
