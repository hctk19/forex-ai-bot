# Render Kalıcılık Düzeltmesi — 2026-09-02

- `/var/data` kalıcı diski otomatik algılanır.
- Eski SQLite, cache ve CSV durum dosyaları diskte karşılığı yoksa bir kez
  güvenli biçimde taşınır; mevcut disk geçmişi asla ezilmez.
- PostgreSQL bağlantısı geçici hatalara karşı üç kez denenir.
- PostgreSQL ulaşılamazsa emtia mum deposu kalıcı disk üzerindeki SQLite'a düşer.
- SQLite kalıcı diskteyse durum logu artık doğru biçimde `persistent=true` yazar.
- Örnek ortam ayarları `/var/data` kullanacak şekilde güncellendi.

Fiziksel Render diski kod tarafından oluşturulamaz. Servise 1 GB diskin
`/var/data` yolunda bir kez bağlanması zorunludur.
