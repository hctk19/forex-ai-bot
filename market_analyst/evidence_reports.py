"""Bounded evidence reports. Formatting never changes strategy or journal state."""
import json
from .storage_codec import loads as stored_json_loads, dumps as stored_json_dumps
import re

def blocker_summary(value):
    if isinstance(value,(tuple,list)):
        value=', '.join(str(x) for x in value)
    codes=re.findall(r'(?:^|,\s*)([A-Z][A-Z0-9_]+)(?=:|,|$)',str(value or ''))
    return ', '.join(dict.fromkeys(codes)) or 'Kayitli engel yok'

def team_report(session):
    if not session:
        return ['Kayitli ajan gorusmesi yok. Son veto bir gorusme yapildigini kanitlamaz.']
    review=stored_json_loads(session['review_json'])
    lines=[f"GORUSME UTC {session['at']} | {session['symbol']} | karar={review.get('decision','bilinmiyor')}"]
    for round_ in review.get('collaboration',{}).get('rounds',()):
        for message in round_.get('messages',())[:16]:
            action=json.dumps(message.get('action'),ensure_ascii=False,allow_nan=False)
            lines.append(f"{message.get('sender')} > {message.get('recipient')}: {message.get('issue')}\nEylem: {action[:650]}")
    for finding in review.get('findings',()):
        if finding.get('agent')=='performance':
            lines.append('Performans kaniti: '+json.dumps(finding.get('metrics',{}),ensure_ascii=False)[:900])
    return lines

def experiment_report(report):
    lines=['AYRI ILERI DEMO DENEYLERI - KARSILASTIRMA KAZANC GARANTISI DEGIL']
    for policy,lane in report['lanes'].items():
        lines.append(f"{policy}: kapanan={lane.get('closed',0)} acik={lane.get('open',0)} belirsiz={lane.get('ambiguous',0)} toplam_R={lane.get('total_r','yok')}")
        if 'wins' in lane:
            rate=f"{lane['win_rate_pct']:.2f}%" if lane.get('win_rate_pct') is not None else 'hesaplanamaz'
            lines.append(f"Basarili={lane['wins']} basarisiz={lane['losses']} basa_bas={lane['breakeven']} basari={rate}")
        lines.append(f"Dogrulama ornegi={lane.get('validation_sample',0)} ortalama_R={lane.get('validation_mean_r','yok')}")
    fresh=report.get('family_v2')
    if fresh:
        lines.append('FAMILY_V2 AYRI VERITABANLARI - ESKI DENEYLE BIRLESTIRILMEZ')
        for policy,lane in fresh['lanes'].items():
            rate=f"{lane['win_rate_pct']:.2f}%" if lane.get('win_rate_pct') is not None else 'hesaplanamaz'
            lines.append(f"{policy}: kapanan={lane.get('closed',0)} acik={lane.get('open',0)} basarili={lane.get('wins',0)} basarisiz={lane.get('losses',0)} basari={rate} toplam_R={lane.get('total_r',0)} dogrulama={lane.get('validation_sample',0)}")
        lines.append('Family_v2 onerileri: '+json.dumps(fresh.get('proposals',[]),ensure_ascii=False))
    lines.append('Her kol: ilk 20 kapanis sonrasi en az 20 dogrulama kapanisi gerekir (toplam en az 40).')
    lines.append('Oneriler: '+json.dumps(report.get('proposals',[]),ensure_ascii=False))
    lines.append('Otomatik terfi YOK. Maliyetler dogrulanmadi. Esit olmayan islem secimi sonuclari yaniltabilir.')
    return lines

def nonfx_veto_report(rows):
    from .market_groups import group_for
    seen=set();lines=['SON FOREX DISI YONLU ADAY KANITLARI']
    for scan in rows:
        for symbol,row in stored_json_loads(scan['payload']).get('assets',{}).items():
            if (group_for(symbol) not in {'metals','energy','indices'} or symbol in seen
                    or row.get('decision') not in {'BUY','SELL'}):
                continue
            seen.add(symbol)
            lines.append(f"{scan['at']} | {symbol} {row['decision']} | guven={row.get('confidence','yok')} | son karar={row.get('final_decision','eski kayitta yok')}")
            lines.append('Engeller: '+blocker_summary(row.get('blockers',())))
            policy=row.get('group_policy') or row.get('reference_diagnostics') or {}
            if 'net_rr' in policy:
                lines.append(f"Net RR={policy['net_rr']} | gereken={policy.get('minimum_rr','yok')}")
            for finding in row.get('agent_findings',()):
                if not finding.get('passed'):
                    lines.append(f"Ajan {finding.get('agent')}: {finding.get('reason')}")
    if not seen:
        lines.append('Bu donemde kayitli yonlu aday yok; bu durum veri akisinin saglikli oldugunu kanitlamaz.')
    lines.append(f"Gozlenen tarama kaydi: {len(rows)}. Tekrarlanan adaylar bagimsiz islem sayilmaz.")
    return lines

def loss_report(db):
    rows=db.execute("SELECT id,symbol,side,opened_at,closed_at,entry,original_stop,tp1,tp2,net_r,review_json,costs_verified FROM v3_paper_trades WHERE status='CLOSED' AND net_r<0 ORDER BY id DESC LIMIT 6").fetchall()
    lines=['SON 6 KAYIP - GIRIS KANITLARI (NEDEN ANALIZI ICIN; NEDENSELLIK KANITI DEGIL)']
    for row in rows:
        review=stored_json_loads(row['review_json']);audit=review.get('entry_audit',{})
        lines.append(f"#{row['id']} {row['symbol']} {row['side']} | {row['net_r']:.3f}R | acilis UTC {row['opened_at']}")
        lines.append(f"Giris={row['entry']} ilk_SL={row['original_stop']} TP1={row['tp1']} TP2={row['tp2']}")
        if audit:
            lines.append('Giris kaniti: '+json.dumps(audit,ensure_ascii=False)[:650])
        else:
            lines.append('Eski kayitta giris kaniti yok; geriye donuk uydurulmadi.')
        if audit.get('strategy_evidence'):
            lines.append('Kurulum kaniti: '+json.dumps(audit['strategy_evidence'],ensure_ascii=False)[:900])
        lines.append('Fiyat/maliyet kaniti: '+json.dumps(audit.get('cost_evidence',{}),ensure_ascii=False)[:900])
        event=db.execute("SELECT detail FROM v3_paper_events WHERE trade_id=? AND event='CLOSED' ORDER BY id DESC LIMIT 1",(row['id'],)).fetchone()
        lines.append('Cikis: '+(str(event[0])[:220] if event else 'Kayit yok'))
        lines.append('Maliyet dogrulamasi: '+str(bool(row['costs_verified'])))
    if not rows: lines.append('Kayitli kapanmis kayip yok.')
    return lines

def movement_report(db):
    rows=db.execute("SELECT id,symbol,side,status,net_r,mfe_r,mae_r,observed_bars,excursion_bars,measurement_since,last_bar FROM v3_paper_trades ORDER BY id DESC LIMIT 10").fetchall()
    lines=['DEMO HAREKET IZLEME | FIYAT MESAFESI / ILK RISK (NET KAR DEGIL)']
    for row in rows:
        lines.append(f"#{row['id']} {row['symbol']} {row['side']} | {row['status']}")
        lines.append(f"Gerceklesmis demo sonuc: {row['net_r']}R" if row['status']=='CLOSED' else 'Gerceklesmis kesin sonuc yok.')
        if row['mfe_r'] is None:
            lines.append('MFE/MAE: bilinmiyor; olculmus cikis-oncesi mum yok.')
        else:
            lines.append(f"Olculen lehte MFE={row['mfe_r']:.3f}R | aleyhte MAE={row['mae_r']:.3f}R")
        lines.append(f"Gozlenen/olculen mum={row['observed_bars']}/{row['excursion_bars']} | olcum baslangici UTC={row['measurement_since']} | son mum={row['last_bar']}")
    lines.append('Cikis mumundaki sira bilinmediginden o mum MFE/MAE hesabina katilmaz. Olcum eksik gecmisteki gercek maksimum hareketi kanitlamaz.')
    lines.append('Eski kapanmis islemlere geriye donuk veri uydurulmaz. Gercek emir/fiyat akisi kaydi degildir.')
    return lines



def candidate_report(rows):
    """Show every current instrument, including WAITs, without promoting old ideas."""
    from .assets import list_asset_profiles
    profiles=tuple(list_asset_profiles())
    lines=[f"ADAYLAR | {len(profiles)} ENSTRUMAN | son tarama + 72 saatlik gozlem"]
    if not rows:
        return lines+["Tarama kaydi yok; adaylar ve veri durumu dogrulanamiyor."]
    latest=stored_json_loads(rows[0]['payload']).get('assets',{})
    history={}
    for scan in rows:
        for symbol,row in stored_json_loads(scan['payload']).get('assets',{}).items():
            if symbol not in history and row.get('decision') in {'BUY','SELL'}:
                history[symbol]=(scan['at'],row)
    for profile in profiles:
        symbol=profile.symbol
        row=latest.get(symbol)
        if row is None:
            lines.append(f"{symbol} | SON TARAMADA KAYIT YOK | veri dogrulanmadi")
            continue
        evidence=row.get('strategy_evidence') or {}
        checks=evidence.get('checks') or {}
        failed=[key for key,value in checks.items() if value is False]
        blockers=row.get('blockers') or []
        decision=row.get('final_decision') or row.get('decision') or 'UNKNOWN'
        model=evidence.get('closest_model') or evidence.get('setup') or '-'
        side=evidence.get('closest_side') or evidence.get('side') or row.get('decision','-')
        health=row.get('data_state') or ('CURRENT_DATA' if row.get('data_ready') is True else 'UNVERIFIED')
        block=[f"{symbol} | {decision} | veri={health} | model={model} {side}"]
        detail=', '.join(failed)
        if blockers:
            detail=('Engel: '+blocker_summary(blockers)+' | ' if detail else 'Engel: '+blocker_summary(blockers))+detail
        else:
            detail=detail or ('PAPER ACILDI' if row.get('stage')=='paper_opened' else 'Kayitli engel yok; acilis kaniti yok.')
        block.append('  '+detail[:180])
        best=next((a for a in evidence.get('attempts',())
                   if a.get('model')==model and a.get('side')==side),{})
        if 'net_rr' in best:
            block.append(f"  Net RR={best['net_rr']:.2f} | gereken={best.get('minimum_rr','?')}")
        old=history.get(symbol)
        if old and old[0]!=rows[0]['at']:
            block.append(f"  Onceki yon UTC {old[0]}: {old[1]['decision']} (guncel giris degil)")
        text="\n".join(block)
        lines.append(text if len(text)<=270 else text[:267]+"...")
    lines.append(f"Gozlenen kayit: {len(rows)} / en fazla 865. WAIT modeli/yoni islem onayi degildir.")
    return lines
