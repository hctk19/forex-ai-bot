# Faz 1 ölçüm ve geçmiş inceleme

PAPER_PHASE1_MEASUREMENT_ENABLED=true özelliği ölçüm tablolarını PaperJournal
başlatılırken idempotent olarak oluşturur. Varsayılan kapalıdır. Sinyal,
uygulanan stop, hedef, portföy kabulü ve orijinal gerçekleşen R aynı işlem
kodundan gelir. Ölçüm hataları ayrı loglanır.

| Tablo | Anahtar | İçerik |
|---|---|---|
| m1_evaluations | değerlendirme özeti | zaman, aday kimliği (varsa), politika, setup, yön, karar, açılış, engeller ve kontrol kanıtı |
| m1_entry | trade_id | kapanış, paper dolum, gözlenen kotasyon, spread, ilk risk ve yönlü fiyat farkı |
| m1_path_event | trade_id, source, time_start | gözlenen M5 fiyat yolu, mum aralığı, R cinsinden uçlar ve çıkış olayı |
| m1_history_review | trade_id, source | kaynak kimliği, M1 kapsaması, olası ilk çıkış, orijinal sonuç ve yeniden hesaplanmış ölçüm |

Ana ve deney defterleri ayrı SQLite dosyalarıdır. Aynı adayın ortak anahtarı
sembol, referans mumun UTC zamanı, setup ve yönden türetilir. Tekrar tarama
kimliği ayrıca zaman ve politika içerir. Yalnızca gerçekten ulaşılmış
kontroller değerlendirilir. Sayısal ölçüm bulunan kontroller değer, birim,
eşik ve operatör içerir. Bileşik veya sözel kontrollerin girdileri olmayan
yerlerde kaydedilen kanıt koşulun boolean sonucudur. Ana karar izleri
beş gün tutulur.

## Örnek telemetri

Aşağıdaki rakamlar örnektir ve üretim verisi değildir.

```json
{"candidates":1,"evaluations":3,"attempts":6,"single_failed":{"candle_body":1},"multiple_failed":{},"first_veto":{"candle_body":1},"paper_entry_records":0,"history_reviews":0,"example":null}
```

R paydası, orijinal stopa mesafe artı mevcut paper sürtünmesidir.
Kotasyon farkı alışta (ask - referans kapanış), satışta
(referans kapanış - bid) olarak yönlüdür. Pozitif fark aleyhtedir.
Gerçek zamanlı bid/ask yoksa bu fark boş bırakılır. M5 düzeyinde MFE/MAE
ve eşik erişimi bir zaman aralığı taşır. Çıkış mumunun uçları ölçüme
katılmaz. İlk 15 dakika tamamen gözlenmediyse sessizlik stop olmadığına
kanıt sayılmaz.

## Geçmiş inceleme

```
python -m market_analyst.phase1_backfill /path/to/paper.db /path/to/ig-m1.json --limit 35
```

Arşiv grupları işlem kimliği, sembol, yön ve fiyat tarafı içerir. Alış
pozisyonunun çıkışı için BID, satış için ASK M1 mumları gerekir. Arşiv modu broker API'sine çağrı yapmaz. Alternatif olarak
`--ig --trade-id 55` belirli bir kayıt için IG DEMO M1 sorgular. Bir
çalıştırmada en fazla iki pencere ve pencere başına en fazla 180 fiyat
noktası istenir. Mevcut IG tarihçe bütçesi ve devre kesicisi uygulanır. En fazla 35 işlem seçer, özgün
defteri korur ve çözüm kanıtını ayrı tabloya yazar. Sıra kesin değilse
sonuç belirsiz kalır. İşlem açılışının ilk kısmı eksikse kapsam kısmi
kalır. Kademeli hedefe dokunulduğunda güvenilir geçiş sırası yoksa
yeniden hesaplanan yol da belirsiz kalır.
