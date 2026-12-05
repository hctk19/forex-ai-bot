"""Resolved paper results only. No inferred wins from TP touches or excursions."""
import json
from .storage_codec import loads as stored_json_loads, dumps as stored_json_dumps
from math import isfinite
from .market_groups import group_for, LABELS

def summarize(values):
    valid = [float(v) for v in values if type(v) in (int,float) and isfinite(v)]
    wins = sum(v > .01 for v in valid)
    losses = sum(v < -.01 for v in valid)
    even = len(valid)-wins-losses
    gain = sum(v for v in valid if v > 0)
    loss = -sum(v for v in valid if v < 0)
    equity = peak = drawdown = 0.
    for result in valid:
        equity += result
        peak = max(peak,equity)
        drawdown = max(drawdown,peak-equity)
    return dict(closed=len(valid), wins=wins, losses=losses, breakeven=even,
                breakeven_band_r=.01, average_win_r=sum(v for v in valid if v>.01)/wins if wins else None,
                average_loss_r=sum(v for v in valid if v<-.01)/losses if losses else None,
                win_rate_pct=100*wins/(wins+losses) if wins+losses else None,
                total_r=sum(valid), mean_r=sum(valid)/len(valid) if valid else None,
                profit_factor=gain/loss if loss else None,
                max_drawdown_r=drawdown, invalid_results=len(values)-len(valid))

def statistics(db):
    buckets = {}
    def bucket(key):
        return buckets.setdefault(key,dict(values=[],open=0,ambiguous=0,expired=0,unknown=0))
    cursor=db.execute("SELECT * FROM v3_paper_trades ORDER BY COALESCE(closed_at,opened_at),id")
    columns=[c[0] for c in cursor.description]
    for values in cursor:
        row=dict(zip(columns,values))
        symbol,status,result,raw=(row[k] for k in ('symbol','status','net_r','review_json'))
        review={}
        try:
            review = stored_json_loads(raw)
            version = review.get('strategy_id','legacy_v3')
            fill_model=review.get('entry_audit',{}).get('cost_evidence',{}).get('fill_model','LEGACY_REFERENCE_ASSUMED')
        except (ValueError,TypeError,AttributeError):
            version = 'VERSION_UNKNOWN'
            fill_model='UNKNOWN'
        ev=(review or {}).get('strategy_evidence',{}) if isinstance(review,dict) else {}
        setup=ev.get('setup') or 'UNKNOWN'
        sessions=(ev.get('session') or {}).get('sessions') or []
        session=','.join(sessions) or ('OFF_PROFILE' if ev.get('session') else 'UNKNOWN')
        cohort=json.dumps([ev.get('paper_rules_revision','PRE_REVISION'),version,symbol,setup,row.get('side'),session,fill_model])
        for key in ('cohort:'+cohort,'ALL', 'group:'+group_for(symbol), 'version:'+version, 'symbol:'+symbol, 'fill:'+fill_model):
            item = bucket(key)
            if status=='CLOSED':
                item['missing_excursion']=item.get('missing_excursion',0)+int(not row.get('excursion_bars'))
                item['verified_costs']=item.get('verified_costs',0)+int(bool(row.get('costs_verified')))
                item['values'].append(result)
            elif status in {'OPEN','TRACKING'}:
                item['open'] += 1
            elif status=='AMBIGUOUS':
                item['ambiguous'] += 1
            elif status=='EXPIRED':
                item['expired'] += 1
            else:
                item['unknown'] += 1
    bucket('ALL')
    return {key:dict(summarize(item['values']),**{k:v for k,v in item.items() if k!='values'})
            for key,item in buckets.items()}

def _line(label, item):
    rate = f"{item['win_rate_pct']:.2f}%" if item['win_rate_pct'] is not None else 'hesaplanamaz'
    return (f"{label}: TP/kar={item['wins']} SL/zarar={item['losses']} basa_bas={item['breakeven']} "
            f"basari={rate} | net={item['total_r']:.2f}R | acik={item['open']} "
            f"belirsiz={item['ambiguous']} sure_doldu={item['expired']} hatali={item['invalid_results']+item['unknown']}")

def report(db, *, compact=False):
    result = statistics(db)
    lines = ['TUM KAYITLI PAPER GECMISI - GERCEKLESMIS SONUC',
             _line('TOPLAM', result['ALL'])]
    if not compact:
        for prefix,label in (('group:','GRUPLAR'),('version:','STRATEJI SURUMLERI'),('symbol:','ENSTRUMANLAR'),('fill:','FIYAT/MALIYET MODELI'),('cohort:','KURAL SURUMU / STRATEJI / SEMBOL / SETUP / YON / SEANS / FIYAT')):
            lines.append(label)
            for key,item in sorted(result.items()):
                if key.startswith(prefix):
                    name = key[len(prefix):]
                    lines.append(_line(LABELS.get(name,name),item))
        overall = result['ALL']
        lines.append(f"Kapanan={overall['closed']} | ortalama_R={overall['mean_r']} | kar_faktoru={overall['profit_factor']} | azami_dusus={overall['max_drawdown_r']:.2f}R")
    lines.append('Basari = kazanc / (kazanc + zarar). |R| <= 0.01 basa bas; toplam R gercek degerleri korur. Basa bas, acik, belirsiz ve sure dolanlar paydaya girmez.')
    lines.append('Ayni islem deney kollarindan tekrar eklenmez. Tum gecmis, bu veritabaninda korunan kayitlarla sinirlidir. Maliyetler varsayim olabilir.')
    return lines

def strategy_report(db):
    import os
    if os.getenv('V3_INSTRUMENT_STRATEGIES_ENABLED','false').lower()=='true':
        from .instrument_journal import profiles_report
        return profiles_report()+report(db,compact=True)
    from .family_strategies import VERSION, PARAMETERS
    import os
    active = os.getenv('V3_FAMILY_STRATEGIES_ENABLED','false').lower()=='true'
    lines = [f"STRATEJI MOTORU | etkin={active} | surum={VERSION} | yalniz PAPER",
             'Eski WAIT karari yeni motorun bagimsiz kurulumunu engellemez.']
    for group,p in PARAMETERS.items():
        lines.append(f"{LABELS[group]}: {p.setup} | SL={p.stop_floor}-{p.stop_ceiling} ATR | net RR tabani={p.minimum_rr}")
    lines.append('NATGAS: SL tabani 1.5 ATR; genis mum siniri 1.6 ATR. Profilin daha yuksek RR esigi korunur.')
    rows=db.execute('SELECT at,payload FROM v3_market_group_scans ORDER BY id DESC LIMIT 1').fetchone()
    if rows:
        lines.append('SON KARARLAR UTC '+rows[0])
        for symbol,row in stored_json_loads(rows[1]).get('assets',{}).items():
            evidence=row.get('strategy_evidence',{})
            lines.append(f"{symbol}: {row.get('strategy_id','legacy_v3')} | {row.get('decision','yok')} / {row.get('final_decision','yok')} | kurulum={evidence.get('setup','yok')} | engel={','.join(row.get('blockers',()))}")
    lines.append('Ajanlar kurallara dayalidir; otomatik kod/parametre degisikligi yok. Esikler ileri demo hipotezleridir; basari olasiligi degildir.')
    return lines
