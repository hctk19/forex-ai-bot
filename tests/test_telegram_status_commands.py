"""Offline Telegram status tests: no API calls or production database."""
from datetime import UTC, datetime
from unittest.mock import Mock
import json
import sqlite3
import pytest
from market_analyst.telegram_status import authorized_command,status_text,StatusCommandService
from market_analyst.agents.runtime import PaperJournal

NOW=datetime(2026,11,20,tzinfo=UTC)
def update(text='/durum',chat=123,age=0,**extra):
    message=dict(text=text,chat={'id':chat},date=NOW.timestamp()-age,**extra)
    return dict(update_id=10,message=message)

@pytest.mark.parametrize('text',['/durum','/pozisyonlar','/veri','/ajanlar'])
def test_authorized_read_commands(text):
    assert authorized_command(update(text),123,NOW.timestamp())==text

@pytest.mark.parametrize('bad',[
    update(chat=999), update('/buy'),update('/durum extra'),update(age=301),
    update(age=-1),update(**{'from':{'is_bot':True}}),
    update(forward_origin={'type':'user'}),{'edited_message':update()['message']},
    update('/durum@other_bot')])
def test_unauthorized_or_non_status_messages_ignored(bad):
    assert authorized_command(bad,123,NOW.timestamp()) is None

@pytest.mark.parametrize('command',['/durum','/pozisyonlar','/veri','/ajanlar'])
def test_reports_read_only_and_label_paper(tmp_path,command):
    path=tmp_path/'main.db';PaperJournal(path,team_lab=False)
    before=path.read_bytes()
    text=status_text(path,command,now=NOW)
    assert 'PAPER / DEMO' in text
    assert path.read_bytes()==before

def test_missing_database_not_reported_as_zero_positions(tmp_path):
    path=tmp_path/'absent.db'
    assert 'sifir pozisyon' in status_text(path,'/pozisyonlar')
    assert not path.exists()

def test_stale_scan_warning(tmp_path):
    path=tmp_path/'main.db';j=PaperJournal(path,team_lab=False)
    j.record_group_scan([],[],{},NOW)
    from datetime import timedelta
    assert 'GUNCELLIGI DOGRULANMADI' in status_text(path,'/durum',now=NOW+timedelta(hours=1))

def test_duplicate_updates_reply_once_and_wrong_chat_cannot_query(monkeypatch,tmp_path):
    monkeypatch.setenv('TG_CHAT_ID','123')
    fetch=Mock(return_value=[update(chat=999),dict(update(),update_id=11)])
    send=Mock()
    service=StatusCommandService(tmp_path/'missing.db',fetch=fetch,send=send,clock=NOW.timestamp)
    assert service.poll_once()==1
    assert service.poll_once()==0
    assert send.call_count==1

def test_disabled_service_does_not_fetch(monkeypatch,tmp_path):
    monkeypatch.setenv('V2_TELEGRAM_ENABLED','false')
    fetch=Mock()
    s=StatusCommandService(tmp_path/'main.db',fetch=fetch,send=Mock())
    assert not s.start()
    fetch.assert_not_called()

def test_three_reply_cap(monkeypatch,tmp_path):
    monkeypatch.setenv('TG_CHAT_ID','123')
    updates=[dict(update(),update_id=i) for i in range(10,20)]
    send=Mock()
    s=StatusCommandService(tmp_path/'x',fetch=lambda _:updates,send=send,clock=NOW.timestamp)
    assert s.poll_once()==3
    assert send.call_count==3

def test_initial_sync_retries_and_discards_backlog_without_reply(monkeypatch,tmp_path,caplog):
    send=Mock();calls=[]
    s=StatusCommandService(tmp_path/'x',send=send,clock=NOW.timestamp)
    def fetch(offset):
        calls.append(offset)
        if len(calls)==1:
            raise RuntimeError('secret-token-must-not-be-logged')
        if len(calls)==2:
            return [update()]
        s.stop_event.set()
        return []
    s.fetch=fetch
    monkeypatch.setattr(s.stop_event,'wait',lambda seconds:False)
    s._run()
    assert calls==[-1,-1,11]
    send.assert_not_called()
    assert 'secret-token-must-not-be-logged' not in caplog.text
