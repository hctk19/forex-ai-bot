# Backtest V2 + Calibration + Expectancy Research — 2026-09-10

## Neden yapıldı?
Eski `backtest_engine.py` yalnız bulunan sinyal sayısını sayıyordu; TP/SL kronolojisi, entry tetiklenmesi, aynı mum TP+SL belirsizliği ve expectancy ölçülmüyordu. Eski `learning_engine.py` ise bütün ağırlıkları toplam winrate'e göre aynı sabit çarpanla değiştiriyordu.

## Eklenenler

### 1. Gerçek outcome replay (`backtest_engine.py`)
- Entry bandına gerçekten temas kontrolü
- `NOT_TRIGGERED`
- `TP`
- `SL`
- aynı OHLC mumunda TP+SL: `AMBIGUOUS`
- hold süresi dolarsa `EXPIRED`
- gerçekleşen R ve planlanan RR
- walk-forward evaluator'a yalnız o ana kadarki geçmiş verinin verilmesi
- CSV sonuç exportu ve genel özet

> Not: OHLC tek başına aynı mum içindeki fiyat sırasını söyleyemediği için TP+SL aynı mumda görüldüğünde varsayılan olarak kazanç yazılmaz.

### 2. Research Engine (`research_engine.py`)
- Winrate
- Expectancy (R/trade)
- Ortalama winner/loser R
- Profit factor (R)
- Confidence kalibrasyon tablosu
- FX/METAL/ENERGY/INDEX + regime kırılımı
- Quality kırılımı
- Symbol kırılımı
- Confidence threshold sweep
- Score threshold sweep
- Score × confidence 2D threshold grid
- Minimum sample filtresi ile expectancy bazlı en iyi eşik adayı
- Feature attribution / conditional expectancy lift

### 3. Calibration Engine (`calibration_engine.py`)
`sent_trade_journal.csv` veya backtest CSV'sinden confidence/quality/regime/asset sınıfı kalibrasyonu üretir. Journal'da asset class yoksa sembolden türetilir.

### 4. Learning Engine güvenli hale getirildi
- Canlı ağırlıkları otomatik değiştirme kaldırıldı.
- `RECOMMENDATION_ONLY` modu kullanılır.
- Feature expectancy lift + minimum sample üzerinden ağırlık önerisi çıkarır.
- Rejim bazında ayrı attribution hesaplar.
- Çıktı `ai_weights_proposal.json`; canlı sisteme ancak açıkça `AI_SCORE_WEIGHTS_FILE` ile bağlanır.

### 5. AI score ağırlıkları auditable oldu
Default tablo kodda aynen korunur. Research proposal kendiliğinden devreye girmez.

## Kullanım

Canlı journal için araştırma:

```bash
python research_cli.py sent_trade_journal.csv --out-dir research_output
```

Üretilenler:
- `research_output/research_report.json`
- `research_output/calibration_report.json`
- `research_output/ai_weights_proposal.json`

Önceden oluşturulmuş historical signal CSV + OHLC CSV outcome replay:

```bash
python backtest_engine.py historical_signals.csv historical_m5.csv --out backtest_results.csv
```

## Yeni ENV'ler
Bunlar opsiyoneldir; defaultlar güvenlidir:

```text
BACKTEST_MIN_RR=1.15
BACKTEST_ENTRY_VALID_BARS=12
BACKTEST_MAX_HOLDING_BARS=48
BACKTEST_AMBIGUOUS_POLICY=AMBIGUOUS
CALIBRATION_MIN_SAMPLE=30
AI_SCORE_WEIGHTS_FILE=
```

`AI_SCORE_WEIGHTS_FILE` boş bırakılırsa canlı skor tablosu değişmez.

## Test
- Yeni research/backtest testleri: 6/6
- Mevcut ana suite: 804/804
- Ağır 48-asset cold start + 24h budget simulation: 2/2
- Toplam: **806/806**
