"""v1.52.5: empty-search outcomes, source hit counters and bundled retrieval traces."""
from __future__ import annotations

from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from urllib.parse import urlsplit, parse_qs
from zipfile import ZipFile
import json

import pytest

from paper_radar.task_outcome import retrieval_outcome, search_terminal_state
from paper_radar.sources.openalex import OpenAlexSource
from paper_radar.sources.crossref import CrossrefSource
from paper_radar.sources.arxiv import parse_atom
from paper_radar.sources.retrieval_trace import RetrievalTrace
from paper_radar.runtime_diagnostics import RuntimeDiagnostics
from paper_radar.history import record_run, recent_runs


def test_empty_search_is_a_distinct_terminal_state():
    rows=[
        {'name':'arxiv','ok':True,'partial':False,'count':0},
        {'name':'openalex','ok':True,'partial':False,'count':0},
    ]
    summary=retrieval_outcome(rows,found=0,added=0)
    assert summary['outcome']=='empty'
    assert search_terminal_state(summary)=='empty'
    assert search_terminal_state({'outcome':'partial'})=='partial'
    assert search_terminal_state({'outcome':'empty'},agent_state='partial')=='partial'
    assert search_terminal_state({'outcome':'empty'},agent_state='failed')=='failed'
    assert search_terminal_state({'outcome':'failed'})=='failed'
    assert search_terminal_state({'outcome':'success'})=='success'


def test_history_keeps_empty_state_and_filter_stage_counts(tmp_path):
    path=tmp_path/'history.sqlite3'
    record_run('default','search','empty',result={
        'retrieved':0,'new':0,'diagnostic_run_id':'20261201T064900Z-0123456789',
        'retrieval_counts':{'source_candidates':8,'date_passed':0,'date_removed':8,
                            'zotero_passed':0,'relevance_passed':0,'untrusted_field':999},
        'source_results':[{'name':'openalex','ok':True,'partial':False,'count':8}],
    },path=path)
    rows=recent_runs(topic_id='default',path=path)
    assert rows[0]['state']=='empty'
    assert rows[0]['summary']['retrieval_counts']=={
        'source_candidates':8,'date_passed':0,'date_removed':8,'zotero_passed':0,
        'relevance_passed':0}
    assert rows[0]['summary']['diagnostic_run_id']=='20261201T064900Z-0123456789'


def test_runtime_diagnostic_bundle_includes_recent_retrieval_trace(tmp_path):
    trace=RetrievalTrace(tmp_path,run_id='20261201T064900Z-0123456789')
    trace.record('run_plan',source_total=2,query_total=4,lookback_days=30,max_results=40)
    trace.record('source_start',source='openalex')
    trace.record('query_finish',source='openalex',query_index=1,query_total=2,
                 ok=True,count=0,elapsed_ms=80,remote_hits=0,invalid_notes=0)
    trace.record('source_finish',source='openalex',ok=True,partial=False,count=0,
                 elapsed_ms=100,error_code='OK',source_status='empty')
    trace.record('stage_count',filter_stage='source_candidates',count=0)
    trace.close('empty',count=0)
    diagnostics=RuntimeDiagnostics(tmp_path)
    diagnostics.record('task_completed',method='WORKER',task='search',code='empty',
                       run_id=trace.run_id,counts={'retrieved':0,'new':0})
    with ZipFile(BytesIO(diagnostics.export())) as archive:
        names=set(archive.namelist())
        assert 'retrieval_runs.json' in names
        assert 'runtime.jsonl' in names
        runs=json.loads(archive.read('retrieval_runs.json'))
        assert len(runs)==1
        assert runs[0]['run_id']==trace.run_id
        assert runs[0]['sources'][0]['count']==0
        assert any(x.get('filter_stage')=='source_candidates' for x in runs[0]['stages'])
        runtime=archive.read('runtime.jsonl').decode('utf-8')
        assert trace.run_id in runtime
        manifest=json.loads(archive.read('manifest.json'))
        assert 'retrieval_runs.json' in manifest['included']
        # Retrieval traces are schema-allowlisted and never contain search terms.
        assert b'private-search-phrase' not in archive.read('retrieval_runs.json')


def test_openalex_exposes_remote_hits_and_unparseable_records(monkeypatch):
    from paper_radar.sources import openalex

    payload={'results':[
        {'id':'https://openalex.org/W123','title':'Neural operator',
         'publication_date':'2026-11-30','type':'article'},
        {'id':'https://openalex.org/W124','title':''},
    ]}
    monkeypatch.setattr(openalex,'get_credential',lambda _name:'')
    monkeypatch.setattr(openalex.request,'urlopen',
        lambda _req,timeout: BytesIO(json.dumps(payload).encode('utf-8')))
    result=OpenAlexSource().fetch(
        {'keywords':['neural operator'],'lookback_days':30,'max_results':10},
        now=datetime(2026,12,1,tzinfo=timezone.utc),logger=lambda *_:None)
    assert len(result)==1
    assert result.stats=={'remote_hits':2,'invalid_notes':1}


def test_crossref_exposes_remote_hits_and_unparseable_records(monkeypatch):
    from paper_radar.sources import crossref

    payload={'message':{'items':[
        {'DOI':'10.1234/valid','title':['Neural operator'],
         'published':{'date-parts':[[2026,11,30]]}},
        {'DOI':'10.1234/missing-title'},
    ],'next-cursor':''}}
    monkeypatch.setattr(crossref.request,'urlopen',
        lambda _req,timeout: BytesIO(json.dumps(payload).encode('utf-8')))
    result=CrossrefSource().fetch(
        {'keywords':['neural operator'],'lookback_days':30,'max_results':10},
        now=datetime(2026,12,1,tzinfo=timezone.utc),logger=lambda *_:None)
    assert len(result)==1
    assert result.stats=={'remote_hits':2,'invalid_notes':1}


def test_arxiv_atom_parser_exposes_remote_hits_and_unparseable_entries():
    atom=b'''<?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom">
      <entry><id>https://arxiv.org/abs/2611.00001</id>
        <title>Neural operator</title><summary>Mesh learning</summary>
        <published>2026-11-30T00:00:00Z</published></entry>
      <entry><id>https://arxiv.org/abs/2611.00002</id>
        <title> </title><summary>Missing title</summary></entry>
    </feed>'''
    result=parse_atom(atom)
    assert len(result)==1
    assert result.stats=={'remote_hits':2,'invalid_notes':1}


def test_empty_search_state_and_reason_are_wired_to_task_dock():
    root=Path(__file__).resolve().parents[1]/'paper_radar'/'static'
    js=(root/'app.js').read_text('utf-8')
    ui=(root/'ui_state.js').read_text('utf-8')
    assert "['success','failed','partial','empty'].includes(last.state)" in js
    assert 'function emptyDetail()' in ui
    assert '日期筛选后为 0 条' in ui
    assert '未通过主题相关性筛选' in ui


def test_public_source_diagnostic_cli_forces_utf8_on_windows():
    source=(Path(__file__).resolve().parents[1]/'paper_radar'/'sources'/'diagnostics.py').read_text('utf-8')
    assert "sys.stdout.reconfigure(encoding='utf-8',errors='backslashreplace')" in source
