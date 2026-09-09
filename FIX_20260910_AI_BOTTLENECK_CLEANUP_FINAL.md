# Forex AI Analyst V2 — AI Bottleneck Cleanup Final (2026-09-10)

Bu sürüm 2026-09-09 geç saat loglarında görülen son darboğazları hedefler.

## 1. Akıllı AI rejection dedup
Eski AI REJECT kararı artık yalnız gerçekten değişmemiş setup'ı susturur.
Yeni AI incelemesi şu durumlarda tekrar açılır:
- referans fiyat >= 0.25 ATR değiştiyse,
- stop >= 0.20 ATR değiştiyse,
- confidence >= 5 puan değiştiyse,
- confirmation tier değiştiyse,
- market structure / price action imzası değiştiyse (BOS, sweep, retest, breakout vb.).

## 2. Strong-confirmation AI scope
A/A+ + STRONG_CONFIRMATION + geçerli trend path + price-action contradiction yok + RR floor geçtiyse
AI `MACRO_EXECUTION_ONLY` scope ile çalışır.
Deterministik trend/yapı/stop/target/RR yeniden ikinci kez teknik veto olarak kullanılamaz.
Gerçek event/news/macro, data freshness, correlation, session/execution, invalid levels/risk veto'ları korunur.

## 3. Quality-aware confidence floor
- A+ absolute hard floor: 52
- A absolute hard floor: 50
- B absolute hard floor: 60
- STRICT_MIN_CONFIDENCE=64 soft-risk eşiği olarak kalır.

## 4. Scalp H1+M15 primary hierarchy
H1 ve M15 aday yönle aynı, M5 aynı veya neutral ise H4/D1/W1 context olur.
Default bounds:
- SCALP_H1_M15_MIN_DOMINANT_WEIGHT=25
- SCALP_H1_M15_MAX_OPPOSING_WEIGHT=50
Aktif ters M5 hâlâ bu yolu kapatır.

## 5. Multi-candidate AI selection
`AI_MAX_CANDIDATES_PER_SCAN` ile aynı scan'de en güçlü adaylardan en fazla 5 tanesi seçilebilir.
Seçilen adaylar kalite/confidence/RR önceliğiyle önce işlenir.
OpenAI hard günlük bütçe koruması değişmedi.

Maliyet koruması için gateway toplam scan limiti varsayılan 3 kalır. Tam 5 Trade-AI çağrısı istenirse Render'da ayrıca:
- OPENAI_MAX_CALLS_PER_SCAN=6
- TRADE_AI_MAX_CALLS_PER_SCAN=5
kullanılabilir. Günlük OPENAI_MAX_CALLS_PER_DAY sert limiti yine geçilemez.

## 6. Unknown spread semantics
Pre-review spread bilinmiyorsa tek başına blok değildir; final live broker gate doğrulaması zorunlu olmaya devam eder.

## 7. Near-miss watches
Mevcut persistent RR_RETEST_WATCH, TARGET_BREAKOUT_WATCH ve SETUP_WATCH yolları korunmuştur.
Şart oluştuğunda full pipeline yeniden çalışır; RR floor düşürülmez.

## Korunan güvenlikler
- SCALP_MIN_RR_FLOOR=1.15
- stop / target structural validation
- manipulation / unknown regime blocks
- real macro/news conflict
- final live execution
- cooldown atomic claim
- loss-streak / capital-protection modes
- no forced quota

## Yeni önerilen env
AI_MAX_CANDIDATES_PER_SCAN=5
AI_REJECTION_DEDUP_STOP_ATR=0.20
AI_REJECTION_DEDUP_CONFIDENCE_DELTA=5
A_PLUS_ABSOLUTE_MIN_CONFIDENCE=52
A_ABSOLUTE_MIN_CONFIDENCE=50
B_ABSOLUTE_MIN_CONFIDENCE=60
SCALP_H1_M15_PRIMARY_TREND_ENABLED=true
SCALP_H1_M15_MIN_DOMINANT_WEIGHT=25
SCALP_H1_M15_MAX_OPPOSING_WEIGHT=50

İsteğe bağlı, daha yüksek scan AI kapasitesi:
OPENAI_MAX_CALLS_PER_SCAN=6
TRADE_AI_MAX_CALLS_PER_SCAN=5

## Test
798 passed.
