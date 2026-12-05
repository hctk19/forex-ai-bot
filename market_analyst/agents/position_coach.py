"""Advisory position monitoring and durable, per-trade paper lessons."""
import json
import logging

LOG = logging.getLogger(__name__)


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS v3_position_coach(
        trade_id INTEGER PRIMARY KEY, symbol TEXT, side TEXT, strategy TEXT,
        status TEXT, at TEXT, note TEXT, result_r REAL, mfe_r REAL, mae_r REAL,
        close_r REAL, measured INTEGER)""")
    db.execute("CREATE INDEX IF NOT EXISTS v3_coach_symbol ON v3_position_coach(symbol,trade_id)")
    # Historical results may be studied using only their stored measurements.
    cur = db.execute("""SELECT t.* FROM v3_paper_trades t
        WHERE t.status IN ('CLOSED','AMBIGUOUS') AND NOT EXISTS
        (SELECT 1 FROM v3_position_coach c WHERE c.trade_id=t.id AND c.status=t.status)""")
    names = [c[0] for c in cur.description]
    count = 0
    for values in cur.fetchall():
        row = dict(zip(names, values))
        update(db, row, row["status"], row["closed_at"], row["net_r"], row["mfe_r"],
               row["mae_r"], row["excursion_bars"], None, bool(row["partial"]))
        count += 1
    if count:
        LOG.info("V3_POSITION_COACH_HISTORY | newly_recorded=%d", count)


def update(db, row, status, at, result, mfe, mae, measured, close_r, partial):
    if status == "AMBIGUOUS":
        note = "Ayni mumdaki cikis sirasi belirsiz. Kazanc/kayip ornegine katma."
    elif status == "CLOSED":
        if not measured or mfe is None:
            note = "Sonuc kayitli. Cikis oncesi fiyat yolu icin yeterli olcum yok."
        elif result is not None and result < 0 and mfe >= 1:
            note = "En az +1R gorup zararla kapandi. Ayni giriste kismi kar cikisini karsilastir."
        elif result is not None and result < 0:
            note = "Zararla kapandi. Giris teyidini ve olculen lehe/aleyhe hareketi birlikte incele."
        else:
            note = "Kapanis sonucunu ayni model ve yondeki islemlerle karsilastir."
    elif partial:
        note = "Ilk hedef alindi. Kalan pozisyonu plandaki stop ve ikinci hedefle izle."
    elif mfe is not None and mfe >= 1 and close_r is not None and close_r <= .5:
        note = "En az +1R sonrasi getiri +0.5R veya altina dondu. Kar koruma senaryosunu incele."
    elif close_r is not None and close_r <= -.75:
        note = "Kapanis ilk riskin en az %75'i kadar aleyhte. Ilk stopu ve kotasyonu kontrol et."
    else:
        note = "Plani izle. Bir sonraki kapali mumda hedefe ve stopa ilerlemeyi yeniden olc."
    if status in ('OPEN','TRACKING') and close_r is not None:
        direction = 1 if row['side']=='BUY' else -1
        friction = row['friction'] or 0
        risk = abs(row['entry']-row['original_stop'])+friction
        price = row['entry']+direction*(close_r*risk+friction)
        target = row['tp2'] if partial else row['tp1']
        active_stop = row['entry'] if partial else row['stop']
        note += (f" | mevcut={close_r:.2f}R | MFE={mfe}R MAE={mae}R"
                 f" | stop mesafesi={abs(price-active_stop):.6g}"
                 f" | hedef mesafesi={abs(target-price):.6g}"
                 f" | PAPER stop={active_stop} | oneri emir degildir.")
    review = json.loads(row["review_json"] or "{}")
    db.execute("""INSERT INTO v3_position_coach VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(trade_id) DO UPDATE SET status=excluded.status,at=excluded.at,
        note=excluded.note,result_r=excluded.result_r,mfe_r=excluded.mfe_r,mae_r=excluded.mae_r,
        close_r=excluded.close_r,measured=excluded.measured""",
        (row["id"], row["symbol"], row["side"], review.get("strategy_id","legacy_v3"),
         status, at, note, result, mfe, mae, close_r, measured or 0))


def context(db, symbol, *, side=None, strategy=None):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='v3_position_coach'").fetchone():
        return []
    sql = "SELECT trade_id,side,strategy,status,at,note,result_r,mfe_r,mae_r,close_r,measured FROM v3_position_coach WHERE symbol=?"
    args = [symbol]
    if side:
        sql += " AND side=?"
        args.append(side)
    if strategy:
        sql += " AND strategy=?"
        args.append(strategy)
    cur = db.execute(sql + " ORDER BY (status IN ('OPEN','TRACKING')) DESC, trade_id DESC LIMIT 5", args)
    names = [c[0] for c in cur.description]
    return [dict(zip(names, row)) for row in cur]


def notebook(db):
    cur = db.execute("""SELECT trade_id,symbol,side,status,note,result_r,close_r FROM v3_position_coach
        ORDER BY (status IN ('OPEN','TRACKING')) DESC,trade_id DESC LIMIT 20""")
    return ["9. AJAN | POZISYON DANISMANI"] + [
        f"#{trade_id} {symbol} {side} | durum={status} | {note} | "
        f"sonuc R={result if result is not None else '-'} | kalan birim kapanis R={round(close_r,2) if close_r is not None else '-'}"
        for trade_id,symbol,side,status,note,result,close_r in cur]
