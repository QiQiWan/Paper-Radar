# Copyright (c) 2026 @EatRice. SPDX-License-Identifier: MIT
"""Local-only browser workspace for Paper-Radar.

No CDN, remote server, or front-end dependency is required. Only localhost
can connect. Actions that change state require a same-origin CSRF token.
"""
from __future__ import annotations
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock, Thread
from urllib.parse import urlsplit, parse_qs, unquote
import json
import mimetypes
import os
import secrets
import sqlite3
import subprocess
import sys
import threading
import time

from .core import (APP_ROOT, APP_CONFIG, DB_FILE, LOCK_FILE, single_instance, read_config, save_config, get_output_dir, run_cycle,
                   report_from_cache, open_database, list_library, count_library, get_recent, update_paper_flags)
from .config_safety import config_health, assert_primary_healthy, initialize_fresh_workspace
from .storage_health import is_storage_exception, storage_failure, healthy
from .migrations import MigrationError
from .cloud_api import (PRESETS, PROVIDER_INFO, get_api_key, get_api_key_with_source,
                        save_api_key, clear_api_key, test_connection, get_balance,
                        ModelServiceError, CredentialError)
from .provider_usage import read_usage
from .model_governance import readiness as model_readiness, estimate as estimate_model, describe_failure
from .sources.credentials import credential_state, save_credential, get_credential
from . import scheduler
from .sources import available_sources
from .downloads import available_downloaders
from .downloads.manager import download_selected, resolve_saved_file
from .run_status import read_status, write_status
from .progress import TaskProgress
from .task_outcome import retrieval_outcome, search_terminal_state
from .models import Paper
from .local_triage import read_notes as local_read_notes, save_note as local_save_note
from .local_triage import bulk_flags as local_bulk_flags, export_reading as local_export_reading
from .portal_triage import NoteConflict
from .zotero import ZoteroReader, build_profile, detect_database
from .ai_planner import plan_research
from .topics import manage_topic, topic_list
from .updates import checker as update_checker
from .batch import run_all_topics
from .history import record_run, recent_runs
from .sources.retrieval_trace import RetrievalTrace, ACTIVE_TRACE, read_trace, export_bundle
from .runtime_diagnostics import RuntimeDiagnostics

STATIC = Path(__file__).parent / 'static'
DIAGNOSTICS = RuntimeDiagnostics(APP_ROOT)

def _safe_usage() -> dict:
    try:
        return read_usage()
    except (OSError, sqlite3.DatabaseError, ValueError):
        return {}
from . import __version__ as VERSION, __app_id__ as APP_ID

class Runtime:
    def __init__(self):
        self.lock = Lock()
        self.busy = False
        self.phase = ''
        self.progress: dict = {}
        self.started_at = ''
        self.logs: list[str] = []
        self.job = ''
        self.diagnostic_run_id = ''
        self.last_result: dict = {}
        self.scheduler_cache: dict = {}
        self.scheduler_at = 0.0
        self.schedule_pending = False
        self.schedule_lock = Lock()
        self.stats_cache = {}
        self.stats_cache_key = None
        self.stats_cache_at = 0.0
        self.last_seen = time.monotonic()
        self.maintenance_until = 0.0
        self.storage_health = healthy(APP_ROOT)

    def push(self, text: str):
        line = f'[{datetime.now():%H:%M:%S}] {text}'
        with self.lock:
            self.phase = text[:130]
            self.logs.append(line)
            self.logs = self.logs[-120:]
        # A local bounded diagnostics file, separate from the scheduled task log.
        log_path = APP_ROOT / 'logs' / 'manual.log'
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            if log_path.exists() and log_path.stat().st_size > 2_000_000:
                log_path.replace(log_path.with_suffix('.log.1'))
            with log_path.open('a', encoding='utf-8') as fp:
                fp.write(f'[{datetime.now():%Y-%m-%d %H:%M:%S}] {text}\n')
        except OSError:
            pass

    def state(self):
        with self.lock:
            return {'busy': self.busy, 'phase': self.phase,
                    'logs': self.logs[-36:], 'job': self.job, 'result': self.last_result,
                    'diagnostic_run_id': self.diagnostic_run_id,
                    'progress': dict(self.progress), 'started_at': self.started_at,
                    'maintenance':time.monotonic() < self.maintenance_until}

    def schedule(self):
        """Read cached task status; Windows PowerShell lookup runs off the HTTP thread."""
        with self.schedule_lock:
            if not self.schedule_pending and time.monotonic() - self.scheduler_at > 45:
                self.schedule_pending = True
                Thread(target=self._schedule_worker, daemon=True).start()
            return dict(self.scheduler_cache) if self.scheduler_cache else {"installed": False, "state": "checking"}

    def _schedule_worker(self):
        try:
            status = scheduler.status()
        except Exception as exc:
            status = {"installed": False, "state": "error", "message": str(exc)[:180]}
        with self.schedule_lock:
            self.scheduler_cache = status
            self.scheduler_at = time.monotonic()
            self.schedule_pending = False

    def refresh_schedule(self):
        with self.schedule_lock:
            self.scheduler_at = 0
        return self.schedule()

    def metrics(self, cfg: dict) -> dict:
        """Cache dashboard counts briefly; database changes invalidate the snapshot."""
        try:
            db_version = DB_FILE.stat().st_mtime_ns
        except OSError:
            db_version = 0
        key = (db_version, cfg.get('active_topic_id', 'default'), tuple(cfg['keywords']), cfg['lookback_days'],
               cfg['report_limit'], cfg['sort_mode'])
        with self.lock:
            if self.storage_health.get('ok',True) and self.stats_cache_key == key and time.monotonic() - self.stats_cache_at < 15:
                return dict(self.stats_cache)
        try:
            with open_database() as db:
                row = db.execute('SELECT COUNT(*) total, SUM(is_starred) starred, '
                                 'SUM(reading_status="unread") unread FROM papers').fetchone()
                downloaded = db.execute("SELECT COUNT(*) FROM papers WHERE download_status='downloaded'").fetchone()[0]
                topic=cfg.get('active_topic_id','default')
                counts=db.execute('SELECT SUM(is_starred) starred, SUM(reading_status="unread") unread FROM topic_papers WHERE topic_id=?',(topic,)).fetchone()
                recent = get_recent(db, days=cfg['lookback_days'],limit=cfg['report_limit'],
                                    keywords=cfg['keywords'],sort_mode=cfg['sort_mode'],
                                    topic_id=topic,rerank_enabled=cfg.get('ai_rerank_enabled',False))
            result = {'archived':row['total'], 'starred':counts['starred'] or 0,
                      'unread':counts['unread'] or 0, 'matched':len(recent), 'downloaded':downloaded}
            self.storage_health = healthy(APP_ROOT)
        except (sqlite3.DatabaseError, OSError, MigrationError) as exc:
            self.storage_health = storage_failure(exc, APP_ROOT)
            # No cached zero result: retry next time in case Windows/OneDrive
            # unlocks the file. Do not reinterpret unavailable data as empty.
            return {'archived':0,'starred':0,'unread':0,'matched':0,
                    'downloaded':0,'unavailable':True}
        with self.lock:
            self.stats_cache_key = key
            self.stats_cache_at = time.monotonic()
            self.stats_cache = result
        return dict(result)

    def start(self, mode: str, ids: list[str] | None = None):
        config_snapshot = read_config()
        assert_primary_healthy(APP_CONFIG)
        if mode in ('search','search_all','download','index_fulltext',
                    'analyze_fulltext','analyze_experiments','synthesis','evidence_batch','abstracts','inquiry'):
            try:
                with open_database() as db:
                    db.execute('SELECT COUNT(*) FROM papers').fetchone()
            except (sqlite3.DatabaseError, OSError, MigrationError) as exc:
                self.storage_health = storage_failure(exc, APP_ROOT)
                raise ValueError(self.storage_health['message'] + ' 可在设置 → 存储检查中查看处理步骤。') from None
            self.storage_health = healthy(APP_ROOT)
        with self.lock:
            if time.monotonic() < self.maintenance_until:
                raise ValueError('正在准备升级，暂不接受新任务。')
            if self.busy:
                raise ValueError('当前已有任务在执行。')
            self.busy = True
            self.job = mode
            self.phase = '正在准备…'
            self.started_at = datetime.now().astimezone().isoformat(timespec='seconds')
            self.progress = {'percent':0, 'stage':'等待启动', 'detail':'正在初始化任务'}
            self.logs.clear()
            self.diagnostic_run_id = ''
            self.last_result = {}
        DIAGNOSTICS.record('task_started', method='WORKER', task=mode)
        try:
            Thread(target=self._worker, args=(mode, ids or [], config_snapshot), daemon=True).start()
        except Exception as exc:
            DIAGNOSTICS.record('task_start_error', severity='error', method='WORKER',
                               code='TASK_START_FAILURE', task=mode, error=exc)
            with self.lock:
                self.busy = False
                self.job = ''
            raise

    def _worker(self, mode, ids, cfg=None):
        try:
            cfg = cfg if cfg is not None else read_config()
            # Opting into an AI feature never implies permission to transmit research
            # content. Headless, scheduled and interactive tasks share this guard.
            if not cfg.get("llm_data_consent", False):
                cfg = {**cfg, "ai_enabled":False, "ai_rerank_enabled":False}
                if mode in ("analyze_fulltext", "analyze_experiments"):
                    self.push("模型分析未执行：请先确认向服务商发送所选原文片段的授权。")
                    with self.lock:
                        self.busy=False
                        self.job=""
                    write_status({"mode":mode,"state":"failed","error":"未授权向模型发送论文内容"})
                    return
            trace = RetrievalTrace(APP_ROOT, mode=mode) if mode in ('search', 'search_all') else None
            trace_token = ACTIVE_TRACE.set(trace) if trace else None
            if trace:
                with self.lock: self.diagnostic_run_id = trace.run_id
                self.push('检索诊断编号：' + trace.run_id)
                trace.record('run_plan',source_total=len(cfg.get('sources',[])),
                    query_total=len(cfg.get('keywords',[])),
                    lookback_days=int(cfg.get('lookback_days',7)),
                    max_results=int(cfg.get('max_results',30)),
                    timeout_ms=int(cfg.get('source_total_timeout_seconds',210))*1000)
                if trace.write_error:
                    self.push('诊断日志无法写入磁盘；请检查本机数据目录权限。')
            terminal_state = 'failed'
            status = {'state':'running', 'started_at':datetime.now().astimezone().isoformat(timespec='seconds'),
                      'mode':mode, 'diagnostic_run_id':trace.run_id if trace else ''}
            write_status(status)
        except Exception as exc:
            error_id = DIAGNOSTICS.record('task_preparation_failed', severity='error',
                         method='WORKER', code='TASK_PREPARATION_FAILED', task=mode, error=exc)
            with self.lock:
                self.busy = False
                self.job = ''
                self.phase = '任务准备失败'
            try:
                write_status({'mode':mode, 'state':'failed',
                    'error':'任务准备失败，请下载日志并提供错误编号：'+error_id,
                    'error_id':error_id})
            except Exception:
                pass
            return
        last_diagnostic={'bucket':-1,'stage':''}
        def on_progress(value):
            bucket=min(10,max(0,int(float(value.get('percent',0) or 0)//10)))
            current_stage=str(value.get('stage') or '')
            if bucket!=last_diagnostic['bucket'] or current_stage!=last_diagnostic['stage']:
                last_diagnostic.update(bucket=bucket,stage=current_stage)
                DIAGNOSTICS.record('task_progress',method='WORKER',task=mode,
                    code='IN_PROGRESS',run_id=trace.run_id if trace else '',counts={
                      'progress_percent':min(100,bucket*10),
                      'completed_items':max(0,int(value.get('current',0) or 0)),
                      'total_items':max(0,int(value.get('total',0) or 0))})
            with self.lock:
                self.progress = dict(value)
                self.phase = value.get('detail') or value.get('stage') or self.phase
            # Use the existing atomic status writer to make headless and UI
            # progress visible through the same endpoint.
            write_status({**status, 'progress':value})
        task = TaskProgress(on_progress)
        task.emit(1, '启动任务', detail='正在读取本地设置')
        try:
            if mode == 'search':
                result = run_cycle(cfg, logger=self.push, progress=on_progress)
                output = {'retrieved':result['retrieved'], 'new':result['new'],
                          'selected':result['selected'], 'source_results':result.get('source_results',[]),
                          'retrieval_counts':result.get('retrieval_counts',{}),
                          'retrieval_summary':retrieval_outcome(result.get('source_results',[]),
                              found=result['retrieved'],added=result['new'])}
                agent_state=result.get('agent_run',{}).get('state','success')
                retrieval_state=output['retrieval_summary']['outcome']
                history_state=search_terminal_state(output.get('retrieval_summary'),agent_state=agent_state)
                if retrieval_state=='empty':
                    self.push('本轮未找到匹配论文。请展开来源状态和筛选数量，检查远端命中及被筛除的环节。')
                elif retrieval_state in ('partial','unknown') and result['retrieved']==0:
                    self.push('部分来源未完成，且本轮没有论文进入结果。请展开来源状态和检索诊断，查看失败来源后重试。')
                elif retrieval_state=='failed':
                    self.push('本轮检索没有可用来源结果。请检查来源连接和检索诊断后重试。')
                else:
                    self.push(f"完成：检索 {result['retrieved']} 篇，新增 {result['new']} 篇，报告已更新。" +
                              ('；部分辅助 Agent 执行失败，可在设置中检查。' if agent_state=='partial' else ''))
                try:record_run(cfg['active_topic_id'],'search',history_state,
                    result={**result,'diagnostic_run_id':status['diagnostic_run_id']},
                    started_at=status['started_at'])
                except Exception as exc:self.push('检索成功，但运行历史保存失败：'+str(exc)[:100])
            elif mode == 'search_all':
                result=run_all_topics(cfg,logger=self.push,progress=on_progress)
                output={k:result[k] for k in ('topics_succeeded','topics_failed','retrieved','new','selected')}
                self.push(f"批量检索完成：成功 {result['topics_succeeded']} 个，失败 {result['topics_failed']} 个研究主题。")
            elif mode == 'export':
                path = report_from_cache(config=cfg,logger=self.push, progress=on_progress)
                output = {'file':path.name}
                self.push('报告已生成。')
                try:record_run(cfg['active_topic_id'],'export','success',result=output,started_at=status['started_at'])
                except Exception as exc:self.push('导出成功，但运行历史保存失败：'+str(exc)[:100])
            elif mode == 'download':
                with single_instance(LOCK_FILE):
                    with open_database() as db:
                        results = download_selected(db, ids, cfg, logger=self.push,
                            progress=lambda done,total,detail: task.emit(
                                5 + 94*done/max(1,total), '下载 PDF',
                                current=done,total=total,detail=detail))
                output = {'downloaded':sum(item['status']=='downloaded' for item in results),
                          'skipped':sum(item['status']=='skipped' for item in results),
                          'failed':sum(item['status'] in ('failed','unavailable') for item in results),
                          'results':results}
                self.push(f"PDF 下载完成：新增 {output['downloaded']}，已存在 {output['skipped']}，未完成 {output['failed']}。")
            elif mode == 'abstracts':
                from .abstract_enrichment import run_batch
                limit=int(ids[0]) if ids else 60
                task.emit(4,'补全论文摘要',detail='正在读取当前主题的摘要完整性')
                def abstract_progress(done,total,detail):
                    task.emit(5+92*done/max(total,1),'补全论文摘要',
                              current=done,total=total,detail=detail)
                with single_instance(LOCK_FILE):
                    output=run_batch(DB_FILE,cfg['active_topic_id'],limit=limit,
                                     progress=abstract_progress,logger=self.push)
                DIAGNOSTICS.record('abstracts_completed',method='WORKER',task='abstracts',
                    code=output['state'],counts={'attempted':output['attempted'],
                       'improved':output['improved'],'unavailable':output['unavailable'],
                       'failed':output['failed']})
                self.push(f'摘要补全完成：检查 {output["attempted"]} 篇，补齐 {output["improved"]} 篇，'
                          f'来源未提供 {output["unavailable"]} 篇，服务失败 {output["failed"]} 篇。')
            elif mode == 'inquiry':
                from .research_jobs import process_job
                run_id=ids[0]
                task.emit(3,'研究分析',detail='正在准备论文和摘要')
                def inquiry_progress(percent,detail):
                    task.emit(percent,'研究分析',detail=detail)
                output=process_job(DB_FILE,run_id,cfg,progress=inquiry_progress,
                    diagnostic=lambda event,**kwargs:DIAGNOSTICS.record(event,
                       method='WORKER',task='research_inquiry',**kwargs))
                self.push('研究分析已保存。分析编号：'+run_id[:12])
            elif mode == 'evidence_batch':
                from .evidence_batch import process_run
                run_id=ids[0]
                task.emit(4,'批量准备研究证据',detail='逐篇获取开放 PDF、解析原文并准备人工审核')
                def batch_progress(done,total,detail):
                    task.emit(5+93*done/max(1,total),'批量研究证据',
                              current=done,total=total,detail=detail)
                with single_instance(LOCK_FILE):
                    output=process_run(DB_FILE,run_id,cfg,progress=batch_progress,logger=self.push)
                DIAGNOSTICS.record('batch_finished',method='WORKER',task='evidence_batch',
                    run_id=run_id,stage='review',code=output['state'],
                    counts={'completed_items':output['prepared'],
                            'failed':output['failed']+output.get('no_experiment',0),
                            'total_items':output['prepared']+output['failed']})
                self.push(f"批量证据准备完成：待人工确认 {output['review_candidates']} 条，"
                          f"无法处理 {output['failed']} 篇，未检出实验片段 {output.get('no_experiment',0)} 篇；"
                          f"模型状态 {output.get('model_status','unknown')}。")
            elif mode == 'index_fulltext':
                from .fulltext import index_paper
                results=[]
                with single_instance(LOCK_FILE):
                    with open_database() as db:
                        for i,pid in enumerate(ids,1):
                            task.emit(5 + 85*(i-1)/max(1,len(ids)), '全文索引',
                                      current=i-1,total=len(ids),detail=f'解析本地 PDF {i}/{len(ids)}')
                            try:
                                item=index_paper(db,pid,db_path=DB_FILE)
                                results.append(item)
                                self.push(f"全文索引：{pid[:60]}，{item.get('pages',0)}页、{item.get('chunks',0)}片段。")
                            except (ValueError, RuntimeError, OSError) as exc:
                                results.append({'paper_id':pid,'status':'failed','error':str(exc)[:180]})
                                self.push(f'全文索引失败 {pid[:40]}：{str(exc)[:130]}')
                completed=sum(r['status'] in ('indexed','partial','cached') for r in results)
                if completed == 0:
                    raise ValueError('本批 PDF 均未能索引：'+results[0].get('error','无可解析 PDF'))
                output={'indexed':completed,'failed':len(results)-completed,'results':results}
                task.emit(100,'已完成',detail=f'索引 {completed} 篇，失败 {len(results)-completed} 篇')
            elif mode == 'analyze_fulltext':
                from .fulltext import analyze_paper
                task.emit(12,'全文阅读卡片',detail='正在核查原文片段并调用配置的大模型')
                with single_instance(LOCK_FILE):
                    with open_database() as db:
                        output=analyze_paper(db,ids[0],cfg)
                self.push(f"全文阅读卡片：{ids[0][:60]}，有效证据 {output.get('claims',0)} 条。")
                task.emit(100,'已完成',detail='全文阅读卡片已更新，可在论文库查看')
            elif mode == 'analyze_experiments':
                from .agents.research.pipeline import run_experiment_pipeline
                task.emit(8,'实验信息分析',detail='本地准备 PDF，再调用模型提取实验候选项')
                with single_instance(LOCK_FILE):
                    output=run_experiment_pipeline(ids[0],cfg,db_path=DB_FILE,task=task,logger=self.push)
                self.push(f"实验信息分析：{ids[0][:60]}，校验通过 {output.get('findings',0)} 条。")
                task.emit(100,'已完成',detail='结构化实验信息已更新；请返回全文证据核对')
            elif mode == 'synthesis':
                from .agents.research.synthesis import run_synthesis_pipeline
                task.emit(10,'科研进展分析',detail='核验已下载 PDF 的实验原文证据')
                with single_instance(LOCK_FILE):
                    output=run_synthesis_pipeline(cfg,db_path=DB_FILE,logger=self.push)
                task.emit(100,'已完成',detail='跨论文比较已生成，请到研究报告页预览')
                self.push('已生成当前研究主题的跨论文实验比较报告。')
            elif mode == 'export_experiments':
                from .experiments import export_experiment_index
                with single_instance(LOCK_FILE):
                    with open_database() as db:
                        folder=get_output_dir(cfg)
                        output=export_experiment_index(db,topic_id=cfg['active_topic_id'],
                            db_path=DB_FILE,destination=folder/'实验结果证据索引.csv')
                self.push(f"当前主题实验结果证据索引：{output['rows']} 条，失效 PDF {output['skipped_stale']} 篇未导出。")
                task.emit(100,'已完成',detail=f"已导出 {output['rows']} 条实验信息")
            elif mode == 'export_all':
                from .reports.text import write_csv
                with single_instance(LOCK_FILE):
                    with open_database() as db:
                        dest = get_output_dir(cfg)
                        dest.mkdir(parents=True, exist_ok=True)
                        total = db.execute('SELECT COUNT(*) FROM papers').fetchone()[0]
                        task.emit(8, '导出索引', current=0, total=total,
                                  detail=f'准备导出 {total} 条文献记录')
                        def export_rows():
                            for index, record in enumerate(db.execute(
                                'SELECT * FROM papers ORDER BY first_seen DESC, paper_id ASC'), 1):
                                if index % 50 == 0 or index == total:
                                    task.emit(8 + 90*index/max(1,total), '导出索引',
                                              current=index,total=total,detail='正在写入 CSV')
                                yield Paper(**dict(record))
                        rows = export_rows()
                        path = write_csv(dest / '全部文献索引.csv', rows)
                output = {'file': path.name, 'total': total}
                task.emit(100, '已完成', detail=f'导出 {total} 条记录')
                self.push(f'已导出 {total} 条本地文献记录。')
            elif mode == 'test_api':
                task.emit(12, '连接模型服务', detail='等待模型服务商响应；可能需要几十秒')
                reply = test_connection(cfg)
                output = {'reply':reply[:100]}
                task.emit(100, '已完成', detail='模型连接正常')
                self.push('API 连接成功。')
            else:
                raise ValueError('未知操作')
            task.emit(100, '已完成', detail='任务已完成')
            final_state='partial' if ((mode=='search' and any(not x.get('ok') or
                (x.get('partial') and x.get('status')!='limit_reached')
                for x in result.get('source_results',[]))) or (mode=='search_all' and (output.get('topics_failed',0)>0 or result.get('topics_partial',0)>0)) or
                (mode=='search' and result.get('agent_run',{}).get('state')=='partial') or
                (mode=='index_fulltext' and output.get('failed',0)>0) or
                (mode=='evidence_batch' and output.get('state')=='partial') or
                (mode=='inquiry' and output.get('state')=='partial')) else 'success'
            if mode == 'search':
                final_state = search_terminal_state(
                    output.get('retrieval_summary'),
                    agent_state=result.get('agent_run',{}).get('state','success'))
            terminal_state = final_state
            DIAGNOSTICS.record('task_completed', method='WORKER', task=mode, code=final_state,
                run_id=trace.run_id if trace else '',
                counts={k:v for k,v in output.items() if k in ('retrieved','new','downloaded','failed','indexed')
                        and type(v) in (int,bool)})
            write_status({**status,'state':final_state,'finished_at':datetime.now().astimezone().isoformat(timespec='seconds'), 'result':output, 'progress':dict(self.progress)})
            with self.lock:
                self.last_result = output
        except Exception as exc:
            error_id = DIAGNOSTICS.record('task_failed', severity='error',
                     method='WORKER', code=getattr(exc,'code','TASK_FAILURE'), task=mode,
                     run_id=trace.run_id if locals().get('trace') else '', error=exc)
            # Third-party API errors can contain credentials, prompts or PDF text.
            # Store and display a diagnosis, not the raw provider payload.
            is_model_task = mode in ('test_api','analyze_fulltext','analyze_experiments')
            diagnosis = describe_failure(str(exc)) if is_model_task else None
            message = (diagnosis['title']+'：'+diagnosis['action']) if diagnosis else str(exc)[:500]
            if not diagnosis and not isinstance(exc, (ValueError, ModelServiceError, CredentialError)):
                message = '任务内部错误，请下载运行日志并提供错误编号：' + error_id
            self.push('执行失败：' + message)
            task.emit(100, '任务失败', detail=message[:160])
            failure_results = getattr(exc, 'source_results', None)
            failure_output = {'source_results': failure_results} if isinstance(failure_results, list) else {}
            if mode in ("test_api","analyze_fulltext","analyze_experiments"):
                failure_output["model_diagnosis"] = diagnosis
            failure_output['error_id'] = error_id
            with self.lock:
                self.last_result = failure_output
            if mode in ('search','export'):
                try:
                    record_run(cfg['active_topic_id'],mode,'failed',error=message,
                        result={'diagnostic_run_id':status['diagnostic_run_id'],
                                'source_results':getattr(exc,'source_results',[])},
                        started_at=status['started_at'])
                except Exception:
                    pass
            write_status({**status,'state':'failed','finished_at':datetime.now().astimezone().isoformat(timespec='seconds'), 'error':message, 'error_id':error_id, 'result':failure_output, 'progress':dict(self.progress)})
        finally:
            if trace:
                trace.close(terminal_state, count=int(output.get('retrieved',0)) if isinstance(locals().get('output'),dict) else 0)
                if trace_token is not None: ACTIVE_TRACE.reset(trace_token)
            with self.lock:
                self.busy = False
                self.job = ''

runtime = Runtime()

class Handler(BaseHTTPRequestHandler):
    server_version = 'Paper-Radar/' + VERSION
    protocol_version = 'HTTP/1.0'

    def finish(self):
        try:
            super().finish()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError) as exc:
            DIAGNOSTICS.record('client_disconnected',severity='info',method='SYSTEM',
                               code='CLIENT_DISCONNECTED',error=exc)
            for stream in (getattr(self,'wfile',None), getattr(self,'rfile',None)):
                try:
                    if stream:stream.close()
                except OSError:
                    pass

    def log_message(self, fmt, *args):
        # Keep the console quiet during local UI polling.
        pass

    def respond(self, status: int, data: object):
        if urlsplit(self.path).path.startswith('/api/') and (self.command == 'POST' or status >= 400):
            DIAGNOSTICS.record('http_request', method=self.command, route=self.path,
                status=status, code=data.get('code','') if isinstance(data,dict) else '',
                duration_ms=(time.monotonic()-getattr(self,'_request_started',time.monotonic()))*1000)
        raw = json.dumps(data, ensure_ascii=False, default=str).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def file_response(self, filepath: Path, content_type: str | None = None, attachment=False):
        try:
            data = filepath.read_bytes()
        except OSError:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header('Content-Type', content_type or mimetypes.guess_type(filepath.name)[0] or 'application/octet-stream')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        if attachment:
            self.send_header('Content-Disposition', f"attachment; filename*=UTF-8''{__import__('urllib.parse', fromlist=['quote']).quote(filepath.name)}")
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _host_allowed(self) -> bool:
        # Protect the localhost UI from DNS rebinding via attacker-controlled Host headers.
        raw = self.headers.get('Host', '')
        if not raw:
            return False
        try:
            host = urlsplit('//' + raw).hostname
            return host in ('127.0.0.1', 'localhost')
        except ValueError:
            return False

    def do_GET(self):
        self._request_started = time.monotonic()
        if not self._host_allowed():
            self.respond(403, {'error':'仅允许从本机访问'})
            return
        runtime.last_seen = time.monotonic()
        parts = urlsplit(self.path)
        route = parts.path
        try:
            if route == '/' or route in {'/app/home','/app/dashboard','/app/library','/app/tasks','/app/following','/app/inquiry','/app/reports','/app/settings','/app/zotero','/app/downloads'}:
                source = (STATIC / 'index.html').read_text(encoding='utf-8')
                page = source.replace('__LOCAL_TOKEN__', self.server.token).encode('utf-8')
                self.send_response(200)
                self.send_header('Content-Type', 'text/html; charset=utf-8')
                self.send_header('Content-Security-Policy',
                                 "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
                self.send_header('Cache-Control', 'no-store')
                self.send_header('X-Content-Type-Options', 'nosniff')
                self.send_header('Content-Length', str(len(page)))
                self.end_headers()
                self.wfile.write(page)
            elif route in {'/app.css', '/dialogs.css', '/dialogs.js', '/settings.css', '/ux_v147.css', '/ux_v149.css', '/ui_polish.css', '/app.js', '/evidence_batch_workbench.js', '/evidence_batch.css', '/reading_links.js', '/math_render.js', '/trace_workbench.js', '/inquiry_workbench.js', '/research_program.js', '/research_program.css', '/ui_state.js', '/guide.css'}:
                self.file_response(STATIC / route.lstrip('/'))
            elif route.startswith('/guide/assets/'):
                from .help_pages import guide_asset
                asset = guide_asset(route[len('/guide/assets/'):])
                if asset is None:
                    self.send_error(404)
                else:
                    self.file_response(asset, content_type='image/svg+xml')
            elif route.startswith('/guide/'):
                from .help_pages import render_guide
                payload=render_guide(route[len('/guide/'):])
                if payload is None:
                    self.send_error(404)
                else:
                    self.send_response(200)
                    self.send_header('Content-Type','text/html; charset=utf-8')
                    self.send_header('Content-Security-Policy',
                                     "default-src 'self'; script-src 'none'; style-src 'self'; img-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
                    self.send_header('X-Content-Type-Options','nosniff')
                    self.send_header('Cache-Control','no-store')
                    self.send_header('Content-Length',str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
            elif route == '/api/health':
                self.respond(200, {'app':APP_ID,'version':VERSION,
                    'desktop_instance':getattr(self.server,'desktop_instance',None)})
            elif route == '/api/update':
                self.respond(200, update_checker.status(read_config()))
            elif route == '/api/update/handoff':
                from .update_handoff import state as update_handoff_state
                self.respond(200,update_handoff_state())
            elif route == '/api/process':
                cfg=read_config()
                self.respond(200,{'pid':os.getpid(),'port':self.server.server_port,
                    'current_mode':'foreground' if '--web' in sys.argv else 'background',
                    'next_launch_mode':cfg.get('service_run_mode','foreground'),
                    'busy':runtime.state()['busy'],'maintenance':runtime.state()['maintenance']})
            elif route == '/api/topics':
                self.respond(200, topic_list())
            elif route == '/api/bootstrap':
                cfg = read_config()
                try: cfg['api_key_saved'] = bool(get_api_key(cfg['api_provider']))
                except RuntimeError: cfg['api_key_saved'] = False
                self.respond(200, {'version':VERSION, 'config':cfg,
                    'api_presets':PRESETS, 'provider_info':PROVIDER_INFO,
                    'sources':available_sources(), 'source_access':credential_state(),
                    'topics_info':topic_list(), 'api_usage_local':{},
                    'config_health':config_health(APP_CONFIG)})
            elif route == '/api/source-connectivity':
                from .sources.diagnostics import probe_sources
                cfg = read_config()
                names = [name for name in cfg.get('sources', [])
                         if name in ('arxiv', 'openalex', 'crossref', 'openreview')]
                self.respond(200, probe_sources(names))
            elif route == '/api/openalex/quota':
                from .sources.diagnostics import probe_openalex_quota
                # Read-only, opt-in button; no scheduled background polling.
                self.respond(200,probe_openalex_quota())
            elif route == '/api/storage-health':
                self.respond(200, {**runtime.storage_health,
                    'database':str(DB_FILE), 'data_directory':str(APP_ROOT),
                    'guide':'/guide/desktop'})
            elif route == '/api/state':
                cfg = read_config()
                stats = runtime.metrics(cfg)
                try:
                    cfg['api_key_saved'] = bool(get_api_key(cfg['api_provider']))
                except RuntimeError:
                    cfg['api_key_saved'] = False
                self.respond(200, {'version':VERSION, 'config':cfg, 'stats':stats,
                     'runtime':runtime.state(), 'last_run':read_status(), 'scheduler':runtime.schedule(),
                     'api_presets':PRESETS, 'provider_info':PROVIDER_INFO, 'sources':available_sources(),
                     'source_access':credential_state(), 'downloaders':available_downloaders(),
                     'api_usage_local':_safe_usage(), 'topics_info':topic_list(),
                     'update':update_checker.status(cfg),
                     'config_health':config_health(APP_CONFIG),
                     'storage_health':runtime.storage_health,
                     'onboarding_needed':not config_health(APP_CONFIG)['read_only'] and not cfg.get('onboarding_completed',False) and stats.get('archived',0)==0 and
                         not bool(read_status().get('started_at'))})
            elif route == '/api/agents':
                from .agents.catalog import build_registry, ON_DEMAND
                from .agents.research.pipeline import research_registry
                from .agents.research.synthesis import registry as synthesis_registry
                from .agents.trace import read_traces
                topic=read_config().get('active_topic_id','default')
                self.respond(200, {'pipeline':build_registry().manifest(),
                    'research_pipeline':research_registry().manifest(),
                    'synthesis_pipeline':synthesis_registry().manifest(),
                    'on_demand':ON_DEMAND,
                    'recent_runs':read_traces(DB_FILE.parent/'agent_traces.sqlite3',topic_id=topic,limit=5)})
            elif route in ('/api/evidence-batch/status','/api/evidence-batch/compare',
                           '/api/evidence-batch/export'):
                from .evidence_batch import list_run,latest_run,comparison_matrix,comparison_csv
                cfg=read_config();topic=cfg.get('active_topic_id','default')
                q=parse_qs(parts.query)
                with open_database() as db:
                    if route.endswith('/status'):
                        rid=(q.get('run_id') or [''])[0] or latest_run(db,topic)
                        result=list_run(db,topic,rid,db_path=DB_FILE) if rid else {
                            'run':None,'items':[],'candidates':[],'events':[],
                            'counts':{'papers':0,'pending':0,'approved':0,'stale':0}}
                        self.respond(200,result)
                    else:
                        result=comparison_matrix(db,topic,db_path=DB_FILE)
                        if route.endswith('/compare'):
                            self.respond(200,result)
                        else:
                            payload=comparison_csv(result)
                            self.send_response(200)
                            self.send_header('Content-Type','text/csv; charset=utf-8')
                            self.send_header('Content-Disposition','attachment; filename="evidence-comparison.csv"')
                            self.send_header('Cache-Control','no-store')
                            self.send_header('Content-Length',str(len(payload)))
                            self.end_headers();self.wfile.write(payload)
            elif route == '/api/abstracts/quality':
                from .abstract_enrichment import quality_summary
                topic=read_config().get('active_topic_id','default')
                with open_database() as db:
                    self.respond(200,quality_summary(db,topic))
            elif route in ('/api/pilot/summary','/api/pilot/export','/api/pilot/groups'):
                from .pilot_audit import overview as pilot_overview, export_zip as pilot_export, group_reviews
                cfg=read_config();topic=cfg.get('active_topic_id','default')
                with open_database() as db:
                    if route.endswith('/summary'):
                        self.respond(200,pilot_overview(db,topic,DB_FILE)['summary'])
                    elif route.endswith('/groups'):
                        self.respond(200,{'groups':group_reviews(db,topic,DB_FILE)})
                    else:
                        payload=pilot_export(db,topic,DB_FILE)
                        self.send_response(200)
                        self.send_header('Content-Type','application/zip')
                        self.send_header('Content-Disposition','attachment; filename="paper-radar-pilot-audit.zip"')
                        self.send_header('Cache-Control','no-store')
                        self.send_header('X-Content-Type-Options','nosniff')
                        self.send_header('Content-Length',str(len(payload)))
                        self.end_headers();self.wfile.write(payload)
            elif route in ('/api/inquiry/preview','/api/inquiry/job','/api/inquiry/latest'):
                q=parse_qs(parts.query)
                topic=read_config().get('active_topic_id','default')
                if route.endswith('/preview'):
                    from .research_intelligence import preview_local
                    question=(q.get('question') or [''])[0]
                    self.respond(200,preview_local(DB_FILE,topic,question))
                elif route.endswith('/latest'):
                    from .research_jobs import latest_job
                    self.respond(200,latest_job(DB_FILE,topic))
                else:
                    from .research_jobs import read_job
                    self.respond(200,read_job(DB_FILE,(q.get('run_id') or [''])[0],topic))
            elif route in ('/api/inquiry','/api/inquiry/view','/api/inquiry/export'):
                from .research_intelligence import list_local, read_local
                q=parse_qs(parts.query)
                topic=read_config().get('active_topic_id','default')
                if route=='/api/inquiry':
                    self.respond(200,list_local(DB_FILE,topic))
                else:
                    brief=read_local(DB_FILE,topic,(q.get('id') or [''])[0])
                    if route.endswith('/view'):
                        self.respond(200,brief)
                    else:
                        raw=brief['markdown'].encode('utf-8')
                        self.send_response(200)
                        self.send_header('Content-Type','text/markdown; charset=utf-8')
                        self.send_header('Content-Disposition','attachment; filename="research-inquiry.md"')
                        self.send_header('Cache-Control','no-store')
                        self.send_header('X-Content-Type-Options','nosniff')
                        self.send_header('Content-Length',str(len(raw)))
                        self.end_headers();self.wfile.write(raw)
            elif route in ('/api/research-synthesis','/api/research-synthesis/view'):
                from . import research_synthesis_agent as synthesis44
                q=parse_qs(parts.query);topic=read_config()['active_topic_id']
                if route.endswith('/view'):
                    self.respond(200,synthesis44.read_local(DB_FILE,topic,(q.get('id') or [''])[0]))
                else:self.respond(200,synthesis44.list_local(DB_FILE,topic))
            elif route in ('/api/research-memory','/api/research-briefs','/api/research-briefs/view'):
                from . import research_continuity as continuity45
                from .evidence_chain import EvidenceChain
                q=parse_qs(parts.query);topic=read_config()['active_topic_id']
                with open_database() as db:
                    if route=='/api/research-memory':
                        self.respond(200,continuity45.read_memory(db,topic,
                            EvidenceChain(db,topic,backend='local',db_path=DB_FILE)))
                    elif route.endswith('/view'):
                        self.respond(200,continuity45.read_brief(db,topic,
                            (q.get('id') or [''])[0],EvidenceChain(db,topic,backend='local',db_path=DB_FILE)))
                    else:self.respond(200,continuity45.list_briefs(db,topic))
            elif route == '/api/following':
                from .following import status as following_status
                cfg=read_config()
                with open_database() as db:
                    self.respond(200,following_status(db,cfg['active_topic_id']))
            elif route == '/api/following/digest':
                from .following import digest as following_digest
                cfg=read_config()
                with open_database() as db:
                    raw=following_digest(db,cfg['active_topic_id'],unread_only=False).encode('utf-8')
                self.send_response(200)
                self.send_header('Content-Type','text/markdown; charset=utf-8')
                self.send_header('Content-Disposition','attachment; filename="research-following.md"')
                self.send_header('Cache-Control','no-store')
                self.send_header('X-Content-Type-Options','nosniff')
                self.send_header('Content-Length',str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            elif route == '/api/backups':
                from .backups import verify_backup
                folder=APP_ROOT/'backups'
                snapshots=[]
                if folder.is_dir() and not folder.is_symlink():
                    for item in sorted(folder.glob('paper-radar-*'),reverse=True)[:10]:
                        try:
                            check=verify_backup(item)
                            snapshots.append({'name':item.name,**check})
                        except (OSError,ValueError,RuntimeError):
                            snapshots.append({'name':item.name,'ok':False})
                self.respond(200,{'backups':snapshots,'location':str(folder),
                                  'note':'默认副本仍位于当前磁盘，建议另行复制到其他磁盘或安全存储。'})
            elif route == '/api/ready':
                try:
                    with open_database() as db:
                        integrity=db.execute('PRAGMA quick_check').fetchone()[0]
                    storage={'ok':integrity=='ok','code':'OK' if integrity=='ok' else 'SQLITE_CORRUPT'}
                except (sqlite3.DatabaseError,OSError,MigrationError) as exc:
                    storage=storage_failure(exc,APP_ROOT)
                self.respond(200 if storage.get('ok') else 503,{'version':VERSION,'storage':storage,
                    'config_read_only':config_health(APP_CONFIG)['read_only']})
            elif route == '/api/history':
                query=parse_qs(parts.query)
                scope=(query.get('scope') or ['topic'])[0]
                if scope not in ('topic','all'):
                    self.respond(400,{'error':'运行记录范围无效'});return
                topic=read_config()['active_topic_id'] if scope=='topic' else None
                self.respond(200, {'runs':recent_runs(topic_id=topic,limit=30)})
            elif route == '/api/model/preflight':
                cfg=read_config()
                action=(parse_qs(parts.query).get("action") or ["summary"])[0]
                try: present=bool(get_api_key(cfg["api_provider"]))
                except RuntimeError: present=False
                self.respond(200,{"model":model_readiness(cfg,key_present=present),
                                  "estimate":estimate_model(cfg,action)})
            elif route == '/api/provider-catalog':
                usage = read_usage()
                configured = {}
                for name in PRESETS:
                    try:
                        configured[name] = bool(get_api_key(name))
                    except RuntimeError:
                        configured[name] = False
                self.respond(200, {'configured': configured, 'local': usage,
                                   'usage_note': '仅记录本机成功调用，其他程序和控制台用量需到服务商官方页面核查。'})
            elif route == '/api/provider-usage':
                provider=(parse_qs(parts.query).get('provider') or ['DeepSeek'])[0]
                if provider not in PRESETS:
                    self.respond(400,{'error':'未知模型服务商'})
                    return
                # Remote balance is requested on demand; model usage is local-only.
                result = {'provider':provider, 'local':read_usage().get(provider,{}),
                          'info':PROVIDER_INFO.get(provider,{})}
                try:
                    result['remote']=get_balance(provider)
                except RuntimeError as exc:
                    result['remote']={'available':False,'reason':str(exc)[:150]}
                self.respond(200,result)
            elif route in ('/api/trace','/api/trace/export','/api/trace/source','/api/trace/history'):
                from .evidence_chain import local_chain
                args=parse_qs(parts.query)
                topic=read_config().get('active_topic_id','default')
                if route.endswith('/history'):
                    claim_id=(args.get('claim_id') or [''])[0]
                    return self.respond(200,local_chain(topic,'history',claim_id,db_path=DB_FILE))
                if route.endswith('/source'):
                    pid=(args.get('paper_id') or [''])[0]
                    try:page=int((args.get('page') or ['1'])[0])
                    except ValueError:raise ValueError('原文页码无效')
                    return self.respond(200,local_chain(topic,'page_source',pid,page,db_path=DB_FILE))
                if route.endswith('/export'):
                    raw=local_chain(topic,'export_markdown',db_path=DB_FILE).encode('utf-8')
                    self.send_response(200)
                    self.send_header('Content-Type','text/markdown; charset=utf-8')
                    self.send_header('Cache-Control','no-store')
                    self.send_header('X-Content-Type-Options','nosniff')
                    self.send_header('Content-Disposition','attachment; filename="paper-radar-trace.md"')
                    self.send_header('Content-Length',str(len(raw)))
                    self.end_headers();self.wfile.write(raw)
                else:
                    self.respond(200,local_chain(topic,'read',paper_id=(args.get('paper_id') or [''])[0],db_path=DB_FILE))
            elif route == '/api/papers/citations':
                from .citation_formats import export as export_citations
                q=parse_qs(parts.query)
                scope=(q.get('scope') or ['starred'])[0]
                fmt=(q.get('format') or ['bib'])[0]
                if scope not in ('starred','all') or fmt not in ('bib','ris'):
                    raise ValueError('请选择有效的导出范围和格式')
                topic=read_config()['active_topic_id']
                with open_database() as db:
                    rows=db.execute("""SELECT p.paper_id,p.title,p.authors,p.published,p.doi,p.url,p.venue,p.abstract,p.source
                         FROM papers p JOIN topic_papers tp ON tp.paper_id=p.paper_id
                         WHERE tp.topic_id=? AND (?='all' OR tp.is_starred=1)
                         ORDER BY p.published DESC,p.paper_id LIMIT 2001""",(topic,scope)).fetchall()
                if len(rows)>2000:
                    raise ValueError('超过 2000 篇，请缩小导出范围')
                raw,mime,filename=export_citations([dict(r) for r in rows],fmt)
                self.send_response(200)
                self.send_header('Content-Type',mime)
                self.send_header('Cache-Control','no-store')
                self.send_header('X-Content-Type-Options','nosniff')
                self.send_header('Content-Disposition',f'attachment; filename="{filename}"')
                self.send_header('Content-Length',str(len(raw)))
                self.end_headers();self.wfile.write(raw)
            elif route in ('/api/fulltext/locate','/api/fulltext/tables','/api/fulltext/highlight'):
                from .pdf_geometry import locate, page_tables, preview_png
                q=parse_qs(parts.query)
                pid=(q.get('paper_id') or [''])[0]
                quote=(q.get('quote') or [''])[0]
                try:page=int((q.get('page') or ['0'])[0])
                except ValueError:raise ValueError('PDF 页码无效')
                if not 1<=len(pid)<=150 or not 1<=page<=240:
                    raise ValueError('论文或页码无效')
                topic=read_config()['active_topic_id']
                with open_database() as db:
                    row=db.execute("""SELECT p.local_file,d.pdf_sha256,d.state,d.indexed_pages
                         FROM papers p JOIN topic_papers tp ON tp.paper_id=p.paper_id
                         JOIN fulltext_documents d ON d.paper_id=p.paper_id
                         WHERE p.paper_id=? AND tp.topic_id=?""",(pid,topic)).fetchone()
                if not row or row['state'] not in ('indexed','partial') or page>row['indexed_pages']:
                    raise ValueError('该页尚未完成索引或论文不属于当前主题')
                path=resolve_saved_file(DB_FILE,row['local_file'])
                if not path:raise ValueError('本地 PDF 已丢失')
                if route.endswith('/highlight'):
                    raw=preview_png(path,row['pdf_sha256'],page,quote)
                    self.send_response(200)
                    self.send_header('Content-Type','image/png')
                    self.send_header('Cache-Control','no-store')
                    self.send_header('X-Content-Type-Options','nosniff')
                    self.send_header('Content-Length',str(len(raw)))
                    self.end_headers();self.wfile.write(raw)
                elif route.endswith('/tables'):
                    self.respond(200,page_tables(path,row['pdf_sha256'],page))
                else:
                    self.respond(200,locate(path,row['pdf_sha256'],page,quote,
                        metric=(q.get('metric') or [''])[0][:120],
                        value=(q.get('value') or [''])[0][:80]))
            elif route == '/api/papers/reading-export':
                args=parse_qs(parts.query)
                scope=(args.get('scope') or ['starred'])[0]
                format_=(args.get('format') or ['md'])[0]
                cfg=read_config()
                topic_id=cfg.get('active_topic_id','default')
                current=next((t.get('name','当前研究主题') for t in cfg.get('topics',[])
                              if t.get('id')==topic_id),'当前研究主题')
                with open_database() as db:
                    raw,mime,filename=local_export_reading(db,topic_id,scope,format_,current)
                self.send_response(200)
                self.send_header('Content-Type',mime)
                self.send_header('Cache-Control','no-store')
                self.send_header('X-Content-Type-Options','nosniff')
                self.send_header('Content-Disposition',f'attachment; filename="{filename}"')
                self.send_header('Content-Length',str(len(raw)))
                self.end_headers();self.wfile.write(raw)
            elif route == '/api/papers':
                q = parse_qs(parts.query)
                try:
                    limit = max(1, min(int((q.get('limit') or ['40'])[0]), 100))
                    offset = max(0, min(int((q.get('offset') or ['0'])[0]), 500000))
                except (ValueError, OverflowError):
                    self.respond(400, {'error':'分页参数无效'})
                    return
                filters = {'query':(q.get('q') or [''])[0][:100],
                           'only_starred':(q.get('starred') or ['0'])[0] == '1',
                           'reading_status':(q.get('status') or [''])[0]}
                triage_filter = (q.get('triage') or [''])[0]
                sort = (q.get('sort') or ['relevance'])[0]
                scope = (q.get('scope') or ['topic'])[0]
                if scope not in ('topic','all') or triage_filter not in ('','inbox','skipped','actionable') or (triage_filter and scope != 'topic'):
                    self.respond(400, {'error':'论文库范围或筛选条件无效'});return
                topic_id=read_config().get('active_topic_id','default')
                with open_database() as db:
                    total = count_library(db, **filters, topic_id=topic_id, topic_only=(scope=='topic'), triage_filter=triage_filter)
                    papers = list_library(db, **filters, limit=limit, offset=offset, sort=sort,
                                          topic_id=topic_id, topic_only=(scope=='topic'), triage_filter=triage_filter)
                    notes=local_read_notes(db,topic_id,[p.paper_id for p in papers])
                self.respond(200, {'papers':[{**asdict(p),
                    **notes.get(p.paper_id,{'note':'','next_action':'none','note_revision':0,
                                            'note_updated_at':''})} for p in papers], 'total': total,
                                   'offset': offset, 'has_more': offset+len(papers) < total})
            elif route.startswith('/api/pdf/'):
                pid = unquote(route[len('/api/pdf/'):])
                if not pid or len(pid)>150:
                    self.respond(400,{'error':'论文 ID 无效'})
                    return
                with open_database() as db:
                    row=db.execute('SELECT local_file FROM papers WHERE paper_id=?',(pid,)).fetchone()
                file=resolve_saved_file(DB_FILE, row['local_file']) if row else None
                if file is None:
                    self.respond(404,{'error':'本地 PDF 不存在'})
                    return
                self.file_response(file,content_type='application/pdf',attachment=False)
            elif route == '/api/fulltext/status':
                from .fulltext import paper_status
                pid=(parse_qs(parts.query).get('paper_id') or [''])[0]
                if not pid or len(pid)>150:
                    self.respond(400,{'error':'论文 ID 无效'});return
                with open_database() as db:
                    exists=db.execute('SELECT 1 FROM papers WHERE paper_id=?',(pid,)).fetchone()
                    if not exists:
                        self.respond(404, {'error':'论文不存在'});return
                    status=paper_status(db,pid,db_path=DB_FILE)
                self.respond(200,status)
            elif route == '/api/fulltext/search':
                from .fulltext import search_evidence
                q=parse_qs(parts.query)
                keyword=(q.get('q') or [''])[0]
                scope=(q.get('scope') or ['topic'])[0]
                pid=(q.get('paper_id') or [''])[0] or None
                if scope not in ('topic','all') or (pid and len(pid)>150):
                    self.respond(400,{'error':'全文检索范围不正确'});return
                if not keyword.strip():
                    self.respond(200,{'results':[],'total':0});return
                with open_database() as db:
                    results=search_evidence(db,keyword,
                        topic_id=read_config()['active_topic_id'] if scope=='topic' else None,
                        paper_id=pid,limit=20)
                self.respond(200,{'results':results,'total':len(results),
                    'note':'结果只来自已建立本地全文索引的 PDF，片段和页码需要在 PDF 原文中核查。'})
            elif route == '/api/experiments/status':
                from .experiments import read_findings
                pid=(parse_qs(parts.query).get('paper_id') or [''])[0]
                if not pid or len(pid)>150:
                    self.respond(400,{'error':'论文 ID 无效'});return
                with open_database() as db:
                    if not db.execute('SELECT 1 FROM papers WHERE paper_id=?',(pid,)).fetchone():
                        self.respond(404,{'error':'论文不存在'});return
                    result=read_findings(db,pid,db_path=DB_FILE)
                self.respond(200,result)
            elif route == '/api/downloads':
                q = parse_qs(parts.query)
                status = (q.get('status') or ['all'])[0]
                if status not in ('all', 'downloaded', 'failed', 'unavailable'):
                    self.respond(400, {'error':'下载筛选状态无效'})
                    return
                filter_sql = "download_status<>''"
                params = []
                if status != 'all':
                    filter_sql += ' AND download_status=?'
                    params.append(status)
                with open_database() as db:
                    rows=db.execute("SELECT paper_id,title,source,download_status,local_file,download_url,download_error,downloaded_at "
                                    "FROM papers WHERE " + filter_sql + " ORDER BY COALESCE(downloaded_at, first_seen) DESC, paper_id ASC LIMIT 500", params).fetchall()
                self.respond(200, {'items':[dict(row) for row in rows]})
            elif route == '/api/report-preview':
                name = (parse_qs(parts.query).get('name') or [''])[0]
                # Report content is external metadata. Never allow arbitrary filesystem access.
                if not name or name != Path(name).name or name.startswith('.') or not name.endswith('.md'):
                    self.respond(400, {'error':'只能预览报告目录中的 Markdown 文件'})
                    return
                filename = get_output_dir(read_config()) / name
                if not filename.is_file():
                    self.respond(404, {'error':'报告文件不存在，请先生成报告'})
                    return
                if filename.stat().st_size > 1_000_000:
                    self.respond(413, {'error':'Markdown 超过预览大小限制，请下载查看'})
                    return
                self.respond(200, {'name':name, 'content':filename.read_text(encoding='utf-8')})
            elif route in ('/api/retrieval-trace', '/api/retrieval-trace/export'):
                query=parse_qs(parts.query)
                run_id=(query.get('run_id') or [''])[0]
                if run_id and len(run_id)>40:
                    self.respond(400,{'error':'检索诊断编号无效'}); return
                try:
                    if route.endswith('/export'):
                        raw=export_bundle(APP_ROOT,run_id or None)
                        self.send_response(200)
                        self.send_header('Content-Type','application/zip')
                        self.send_header('Content-Disposition', 'attachment; filename="Paper-Radar-Retrieval-Diagnostics.zip"')
                        self.send_header('Cache-Control','no-store')
                        self.send_header('X-Content-Type-Options','nosniff')
                        self.send_header('Content-Length',str(len(raw)))
                        self.end_headers()
                        self.wfile.write(raw)
                    else:
                        self.respond(200,read_trace(APP_ROOT,run_id or None))
                except ValueError as exc:
                    self.respond(404,{'error':str(exc)[:120]})
            elif route == '/api/diagnostics/summary':
                self.respond(200, {'summary':DIAGNOSTICS.summary()})
            elif route == '/api/logs':
                which = (parse_qs(parts.query).get('source') or ['system'])[0]
                if which not in {'scheduled', 'manual', 'system'}:
                    self.respond(400, {'error':'不支持的日志类型'})
                    return
                if which == 'system':
                    self.respond(200, {'system': DIAGNOSTICS.recent(), 'source':'system'})
                    return
                path = APP_ROOT / 'logs' / ('scheduled.log' if which == 'scheduled' else 'manual.log')
                try:
                    # Logs are bounded by our own writer; read the last 16 KiB only.
                    with path.open('rb') as f:
                        f.seek(0, 2)
                        f.seek(max(0, f.tell()-16384))
                        log = f.read().decode('utf-8','replace')[-8000:]
                except OSError:
                    log = ''
                self.respond(200, {which: log, 'source':which})
            elif route == '/api/reports':
                folder = get_output_dir(read_config())
                reports = sorted([p for p in folder.glob('*') if p.is_file() and p.suffix.lower() in {'.docx','.md','.csv'}],
                                  key=lambda p:p.stat().st_mtime, reverse=True)[:35] if folder.exists() else []
                self.respond(200, {'reports':[{'name':p.name,'bytes':p.stat().st_size,
                       'modified':datetime.fromtimestamp(p.stat().st_mtime).strftime('%Y-%m-%d %H:%M')}
                       for p in reports]})
            elif route.startswith('/download/'):
                name = unquote(route[len('/download/'):])
                if not name or name != Path(name).name or name.startswith('.') or Path(name).suffix.lower() not in {'.docx','.md','.csv'}:
                    self.respond(400, {'error':'非法文件名'})
                    return
                self.file_response(get_output_dir(read_config()) / name, attachment=True)
            else:
                self.send_error(404)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError) as exc:
            # The browser closed the response stream. Headers may have already
            # been sent; a second HTTP error response would be invalid.
            DIAGNOSTICS.record('client_disconnected', severity='info',
                method=self.command, route=self.path, code='CLIENT_DISCONNECTED', error=exc)
            return
        except ModelServiceError as exc:
            request_id = DIAGNOSTICS.record('model_error', severity='warning',
                 method='GET', route=self.path, code=exc.code, error=exc)
            self.respond(424, {'error':str(exc), 'code':exc.code, 'request_id':request_id})
        except CredentialError as exc:
            request_id = DIAGNOSTICS.record('credential_error', severity='warning',
                 method='GET', route=self.path, code='CREDENTIAL_ACCESS', error=exc)
            self.respond(422, {'error':str(exc), 'code':'CREDENTIAL_ACCESS', 'request_id':request_id})
        except ValueError as exc:
            self.respond(400, {'error':str(exc)[:250]})
        except (sqlite3.DatabaseError, OSError, MigrationError) as exc:
            state = storage_failure(exc, APP_ROOT)
            runtime.storage_health = state
            request_id = DIAGNOSTICS.record('storage_error', severity='error',
                 method='POST' if self.command == 'POST' else 'GET', route=self.path,
                 code=state['code'], error=exc)
            self.respond(503, {'error':state['message'], 'code':state['code'],
                               'request_id':request_id})
        except Exception as exc:
            request_id = DIAGNOSTICS.record('internal_error', severity='error',
                 method='GET', route=self.path, code='INTERNAL_ERROR', error=exc)
            self.respond(500, {'error':'服务器内部错误，请下载运行日志并提供错误编号。',
                               'code':'INTERNAL_ERROR','request_id':request_id})

    def do_POST(self):
        self._request_started = time.monotonic()
        if not self._host_allowed():
            self.respond(403, {'error':'仅允许从本机访问'})
            return
        runtime.last_seen = time.monotonic()
        origin = self.headers.get('Origin', '')
        expected = f'http://127.0.0.1:{self.server.server_port}'
        if urlsplit(self.path).path in ('/api/desktop/stop','/api/desktop/resume'):
            # Only a manager holding this OS user's private on-disk key may
            # stop an attached instance. Never accept another user's service.
            supplied=self.headers.get('X-Desktop-Supervision-Key','')
            actual=getattr(self.server,'desktop_supervision_key','')
            if origin and origin != expected or not actual or not secrets.compare_digest(supplied,actual):
                self.respond(403, {'error':'桌面服务管理身份校验未通过'})
                return
            if urlsplit(self.path).path == '/api/desktop/resume':
                with runtime.lock:
                    runtime.maintenance_until=0
                self.respond(200,{'ok':True})
                return
            if runtime.state()['busy']:
                self.respond(409, {'error':'科研任务执行中，请任务完成后再停止服务'})
                return
            self.respond(200, {'ok':True})
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return
        if (origin and origin != expected) or self.headers.get('X-Local-Token','') != self.server.token:
            self.respond(403, {'error':'请求未通过本地安全校验'})
            return
        try:
            content_length = int(self.headers.get('Content-Length','0'))
            if content_length > 65536 or content_length < 0:
                self.respond(413, {'error':'请求过大'})
                return
            if self.headers.get('Content-Type','').split(';')[0] != 'application/json':
                self.respond(415, {'error':'只接受 JSON 请求'})
                return
            data = json.loads(self.rfile.read(content_length) or '{}')
            if not isinstance(data, dict):
                raise ValueError('JSON 请求格式错误。')
            route = urlsplit(self.path).path
            if config_health(APP_CONFIG)['read_only'] and route not in {
                '/api/shutdown', '/api/folder', '/api/diagnostics/export',
                '/api/diagnostics/client'}:
                self.respond(423, {'error':'配置文件读取异常：当前处于只读恢复模式。请先修复 settings.json 后重启。',
                                   'code':'CONFIG_RECOVERY_REQUIRED'})
                return
            if route == '/api/diagnostics/export':
                if set(data) not in (set(), {'include_task_logs'}):
                    raise ValueError('日志导出参数无效')
                include = data.get('include_task_logs',False)
                if type(include) is not bool:
                    raise ValueError('任务日志选择无效')
                blob = DIAGNOSTICS.export(include_task_logs=include)
                self.send_response(200)
                self.send_header('Content-Type','application/zip')
                self.send_header('Cache-Control','no-store')
                self.send_header('X-Content-Type-Options','nosniff')
                self.send_header('Content-Disposition','attachment; filename="Paper-Radar-Runtime-Diagnostics.zip"')
                self.send_header('Content-Length',str(len(blob)))
                self.end_headers()
                self.wfile.write(blob)
                DIAGNOSTICS.record('diagnostics_exported',method='POST',route=route)
            elif route == '/api/diagnostics/client':
                if set(data) != {'kind','source','line'}:
                    raise ValueError('客户端日志格式无效')
                kind=data['kind'];source=data['source'];line=data['line']
                if (kind not in {'javascript_error','promise_error'}
                    or not isinstance(source, str)
                    or source not in {'app.js','reading_links.js','trace_workbench.js',
                        'inquiry_workbench.js','research_program.js','ui_state.js','unknown'}
                    or type(line) is not int or not 0 <= line <= 100000):
                    raise ValueError('客户端日志字段无效')
                DIAGNOSTICS.record('client_error',severity='error',method='POST',
                                   route=route,code=kind,detail=source+':'+str(line))
                self.respond(202, {'ok':True})
            elif route == '/api/fulltext/ask':
                from .paper_questions import ask_local
                if set(data)!={'paper_id','question','use_model','confirm_transfer'}:
                    raise ValueError('论文问答参数不完整')
                pid=data['paper_id'];q=data['question']
                if not isinstance(pid,str) or not isinstance(q,str) or type(data['use_model']) is not bool or type(data['confirm_transfer']) is not bool:
                    raise ValueError('论文问答参数无效')
                topic=read_config()['active_topic_id']
                with open_database() as db:
                    member=db.execute('SELECT 1 FROM topic_papers WHERE topic_id=? AND paper_id=?',(topic,pid)).fetchone()
                    if not member:raise ValueError('这篇论文不属于当前研究主题')
                    result=ask_local(db,paper_id=pid,question=q,db_path=DB_FILE,
                        use_model=data['use_model'],confirm_transfer=data['confirm_transfer'],config=read_config())
                self.respond(200,result)
            elif route == '/api/evidence-batch/preview':
                from .evidence_batch import preview
                if set(data)!={'question','limit'}:raise ValueError('预览参数不完整')
                cfg=read_config()
                with open_database() as db:
                    result=preview(db,cfg.get('active_topic_id','default'),
                                   data['question'],data['limit'])
                self.respond(200,result)
            elif route == '/api/evidence-batch/start':
                from .evidence_batch import create_run
                if set(data)!={'question','paper_ids','use_model','confirm_transfer'}:
                    raise ValueError('批量任务提交参数不完整')
                if type(data['use_model']) is not bool or type(data['confirm_transfer']) is not bool:
                    raise ValueError('模型授权参数无效')
                cfg=read_config()
                if data['use_model'] and (not cfg.get('llm_data_consent') or not data['confirm_transfer']):
                    raise ValueError('模型提取需要授权向服务商发送选定的 PDF 片段；可关闭模型使用本地候选提取')
                if runtime.state()['busy']:
                    self.respond(409,{'error':'已有任务正在执行，请在任务完成后再开始批量准备'});return
                with open_database() as db:
                    created=create_run(db,cfg['active_topic_id'],data['question'],
                                       data['paper_ids'],use_model=data['use_model'])
                runtime.start('evidence_batch',[created['run_id']])
                self.respond(202,created)
            elif route == '/api/evidence-batch/resume':
                from .evidence_batch import resume_run
                if set(data)!={'run_id','retry_unavailable'}:raise ValueError('续跑参数无效')
                if runtime.state()['busy']:
                    self.respond(409,{'error':'已有任务正在执行，暂不能续跑'});return
                cfg=read_config()
                with open_database() as db:
                    resumed=resume_run(db,cfg['active_topic_id'],data['run_id'],
                                       retry_unavailable=data['retry_unavailable'],db_path=DB_FILE)
                runtime.start('evidence_batch',[resumed['run_id']])
                self.respond(202,resumed)
            elif route == '/api/evidence-batch/review':
                from .evidence_batch import review_candidate
                required={'candidate_id','revision','decision','metric','value','dataset','baseline',
                          'setting','review_note','expected_sha256'}
                if set(data)!=required:raise ValueError('审核参数不完整')
                cfg=read_config()
                with open_database() as db:
                    with db:
                        outcome=review_candidate(db,cfg['active_topic_id'],data['candidate_id'],
                            revision=data['revision'],decision=data['decision'],metric=data['metric'],
                            value=data['value'],dataset=data['dataset'],baseline=data['baseline'],
                            setting=data['setting'],review_note=data['review_note'],
                            expected_sha256=data['expected_sha256'],db_path=DB_FILE)
                DIAGNOSTICS.record('batch_candidate_review',method='POST',
                    route='/api/evidence-batch/review',task='evidence_batch',code=outcome['decision'])
                self.respond(200,outcome)
            elif route == '/api/pilot/record-review':
                from .pilot_audit import record_field_check
                if set(data)!={'candidate_id','revision','active_seconds','labels','original_fields','corrected_fields'}:
                    raise ValueError('试点审核记录参数不完整')
                topic=read_config()['active_topic_id']
                with open_database() as db:
                    result=record_field_check(db,topic,data['candidate_id'],
                        data['revision'],data['active_seconds'],data['labels'],
                        data['original_fields'],data['corrected_fields'])
                self.respond(200,result)
            elif route == '/api/pilot/review-group':
                from .pilot_audit import review_group
                if set(data)!={'group_key','fingerprint','checks','approved','note'}:
                    raise ValueError('跨论文可比性核对参数不完整')
                topic=read_config()['active_topic_id']
                with open_database() as db:
                    result=review_group(db,topic,DB_FILE,data['group_key'],
                        data['fingerprint'],data['checks'],data['approved'],data['note'])
                self.respond(200,result)
            elif route == '/api/inquiry/jobs':
                from .research_jobs import create_job,update_job
                if runtime.state()['busy']:
                    self.respond(409,{'error':'当前有后台任务，请任务结束后再开始新的研究分析'})
                else:
                    topic=read_config().get('active_topic_id','default')
                    created=create_job(DB_FILE,topic,data)
                    try:runtime.start('inquiry',[created['run_id']])
                    except Exception:
                        update_job(DB_FILE,created['run_id'],state='failed',stage='failed',
                            error_code='TASK_NOT_STARTED',detail='后台任务未能启动')
                        raise
                    self.respond(202,created)
            elif route == '/api/inquiry/resume':
                from .research_jobs import resume_job,update_job
                if set(data)!={'run_id'}:raise ValueError('请指定需要续跑的研究任务')
                if runtime.state()['busy']:
                    self.respond(409,{'error':'当前有后台任务，需完成后再恢复'})
                else:
                    topic=read_config().get('active_topic_id','default')
                    resumed=resume_job(DB_FILE,data['run_id'],topic)
                    try:runtime.start('inquiry',[resumed['run_id']])
                    except Exception:
                        update_job(DB_FILE,resumed['run_id'],state='failed',stage='failed',
                            error_code='TASK_NOT_STARTED',detail='续跑任务未能启动')
                        raise
                    self.respond(202,resumed)
            elif route == '/api/inquiry/run':
                from .research_intelligence import run_local
                if set(data) != {'question','use_model','confirm_transfer'}:
                    raise ValueError('研究问题提交字段不完整')
                cfg=read_config()
                result=run_local(DB_FILE,cfg.get('active_topic_id','default'),data['question'],
                                 use_model=data['use_model'],confirm_transfer=data['confirm_transfer'],
                                 model_config=cfg,
                                 diagnostic=lambda event,**kwargs:DIAGNOSTICS.record(event,
                                     method='WORKER',task='research_inquiry',**kwargs))
                self.respond(201,result)
            elif route == '/api/research-synthesis/run':
                from .research_synthesis_agent import run_local as synthesize44
                if set(data)!={'question','use_model','confirm_transfer'}:
                    raise ValueError('综合研究请求字段无效')
                cfg=read_config()
                self.respond(201,synthesize44(DB_FILE,cfg['active_topic_id'],data['question'],
                    use_model=data['use_model'],confirm_transfer=data['confirm_transfer'],model_config=cfg))
            elif route in ('/api/research-memory/save','/api/research-memory/retire',
                           '/api/research-memory/feedback','/api/research-briefs/preferences'):
                from . import research_continuity as continuity45
                from .evidence_chain import EvidenceChain
                cfg=read_config();topic=cfg['active_topic_id']
                with open_database() as db:
                    chain=EvidenceChain(db,topic,backend='local',db_path=DB_FILE)
                    with db:
                        if route.endswith('/save'):
                            result=continuity45.save_memory(db,topic,chain,
                                kind=data.get('kind'),body=data.get('body'),
                                claim_ids=data.get('claim_ids',[]),
                                expected_revision=data.get('expected_revision',0),item_id=data.get('item_id',''))
                        elif route.endswith('/retire'):
                            result=continuity45.retire_memory(db,topic,data.get('item_id'),data.get('expected_revision'))
                        elif route.endswith('/feedback'):
                            result=continuity45.feedback(db,topic,data.get('paper_id'),data.get('decision'))
                        else:result=continuity45.update_preferences(db,topic,
                                enabled=data.get('enabled'),cadence=data.get('cadence'))
                self.respond(200,result)
            elif route == '/api/research-briefs/run':
                from .research_continuity import run_local as follow45
                if set(data)!={'cadence','use_model','confirm_transfer'}:
                    raise ValueError('研究简报请求字段无效')
                cfg=read_config()
                self.respond(201,follow45(DB_FILE,cfg['active_topic_id'],
                    cadence=data['cadence'],use_model=data['use_model'],
                    confirm_transfer=data['confirm_transfer'],model_config=cfg))
            elif route == '/api/following/preferences':
                from .following import update_preference
                cfg=read_config()
                with open_database() as db:
                    result=update_preference(db,cfg['active_topic_id'],data)
                self.respond(200,{'ok':True,'preferences':result})
            elif route == '/api/following/seen':
                from .following import mark_seen
                cfg=read_config()
                with open_database() as db:
                    changed=mark_seen(db,cfg['active_topic_id'],data.get('event_ids',[]))
                self.respond(200,{'ok':True,'changed':changed})
            elif route == '/api/following/send-digest':
                from .following.delivery import send_digest
                cfg=read_config()
                with open_database() as db:
                    result=send_digest(db,cfg['active_topic_id'])
                self.respond(200,result)
            elif route == '/api/backups/create':
                if runtime.state()['busy']:
                    self.respond(409,{'error':'当前任务执行中，请任务完成后再备份'})
                    return
                from .backups import create_backup
                output=create_backup(APP_ROOT,include_pdfs=data.get('include_pdfs',False) is True)
                self.respond(200,{'ok':True,'backup':output})
            elif route == '/api/onboarding/complete':
                cfg=read_config()
                cfg['onboarding_completed']=True
                save_config(cfg)
                self.respond(200,{'ok':True})
            elif route == '/api/update/install':
                from .startup_update import StartupUpdater
                from .update_handoff import schedule_install, HANDOFF_TIMEOUT
                if getattr(sys,'frozen',False):
                    self.respond(409,{'error':'安装版请通过官方下载安装包升级。'})
                    return
                status=update_checker.status(read_config())
                if status.get('state')!='available' or not status.get('enabled'):
                    self.respond(409,{'error':'未发现可安装的公开正式 Release，请先检查更新。'})
                    return
                if data.get('confirm') is not True or data.get('tag_name')!=status.get('tag_name'):
                    self.respond(400,{'error':'必须确认与最新正式 Release 一致的版本。'})
                    return
                updater=StartupUpdater(Path(__file__).resolve().parent.parent)
                if updater.public_service_running():
                    self.respond(409,{'error':'检测到公网服务运行，请管理员维护窗口升级，不能由桌面端关闭。'})
                    return
                if LOCK_FILE.exists():
                    self.respond(409,{'error':'后台科研任务正在运行，请任务完成后再执行升级。'})
                    return
                with runtime.lock:
                    if time.monotonic() < runtime.maintenance_until:
                        self.respond(409,{'error':'已有更新正在准备，请查看更新状态。'})
                        return
                    runtime.maintenance_until=time.monotonic()+HANDOFF_TIMEOUT+25
                target=str(status.get('latest_version') or '')
                if not schedule_install(self.server.server_port,target,updater.root):
                    with runtime.lock:
                        runtime.maintenance_until=0
                    self.respond(409,{'error':'升级任务已存在或无法启动，请检查更新日志。'})
                    return
                self.respond(202,{'ok':True,'state':'queued','target_version':target,
                    'message':'已接受确认；当前任务完成后将安全停止服务、安装并重启。'})
            elif route == '/api/update/check':
                launched = update_checker.schedule(read_config(), force=True)
                self.respond(202, {'ok':True, 'started':launched,
                                   'status':update_checker.status(read_config())})
            elif route == '/api/update/dismiss':
                status = update_checker.status(read_config())
                tag = str(data.get('tag_name') or '')
                if status.get('state') != 'available' or tag != status.get('tag_name'):
                    raise ValueError('当前没有可忽略的新版本通知。')
                cfg = read_config()
                cfg['dismissed_update_tag'] = tag
                save_config(cfg)
                self.respond(200, {'ok':True,'update':update_checker.status(cfg)})
            elif route == '/api/topics':
                if runtime.state()['busy']:
                    raise ValueError('当前正在执行检索任务，请完成后切换研究主题。')
                result = manage_topic(str(data.get('action') or ''),
                                      topic_id=str(data.get('topic_id') or ''),
                                      name=str(data.get('name') or ''))
                self.respond(200, {'ok':True, **result})
            elif route == '/api/abstracts/start':
                if set(data) != {'limit'} or type(data['limit']) is not int or not 1 <= data['limit'] <= 100:
                    raise ValueError('摘要补全批次必须为 1 至 100 篇')
                if runtime.state()['busy']:
                    raise ValueError('当前已有后台任务，请完成后再启动摘要补全')
                runtime.start('abstracts',[str(data['limit'])])
                self.respond(202,{'ok':True,'state':'queued','mode':'abstracts'})
            elif route == '/api/papers/abstract/refresh':
                if set(data) != {'paper_id'} or type(data['paper_id']) is not str:
                    raise ValueError('请指定需要补取摘要的论文')
                from .abstract_recovery import refresh_missing_abstract
                cfg=read_config();topic=cfg['active_topic_id']
                with open_database() as db:
                    if not db.execute('SELECT 1 FROM topic_papers WHERE topic_id=? AND paper_id=?',
                                      (topic,data['paper_id'])).fetchone():
                        raise ValueError('论文不属于当前研究主题')
                    result=refresh_missing_abstract(db,data['paper_id'])
                DIAGNOSTICS.record('abstract_refresh',method='POST',route=route,
                    code=result['status'])
                self.respond(200,result)
            elif route == '/api/ai/plan':
                cfg = read_config()
                if not cfg.get('llm_data_consent',False):
                    request_id=DIAGNOSTICS.record('ai_plan_blocked',severity='warning',method='POST',
                        route=route,code='MODEL_CONSENT_REQUIRED')
                    self.respond(400,{'error':'请先在模型设置中确认研究目标的数据传输授权。',
                                      'code':'MODEL_CONSENT_REQUIRED','request_id':request_id});return
                if not get_api_key(cfg['api_provider']):
                    request_id=DIAGNOSTICS.record('ai_plan_blocked',severity='warning',method='POST',
                        route=route,code='MODEL_KEY_MISSING')
                    self.respond(400,{'error':'请先在设置页保存模型 API Key，然后再生成检索方案。',
                                      'code':'MODEL_KEY_MISSING','request_id':request_id});return
                try:
                    result = plan_research(data.get('goal',''), cfg)
                except ValueError as exc:
                    request_id=DIAGNOSTICS.record('ai_plan_unusable',severity='warning',method='POST',
                        route=route,code='AI_PLAN_FORMAT_INVALID',error=exc)
                    self.respond(400,{'error':str(exc)[:250],
                                      'code':'AI_PLAN_FORMAT_INVALID','request_id':request_id});return
                DIAGNOSTICS.record('ai_plan_generated',method='POST',route=route,
                    code=result.get('source','model'),detail='keywords='+str(len(result.get('keywords',[]))))
                self.respond(200, {'ok':True, 'plan':result,
                                   'note':'仅提供建议；请核对检索词后自行应用，系统不会自动提交检索。'})
            elif route == '/api/config':
                allowed = {'keywords','categories','lookback_days','max_results','report_limit',
                           'schedule_time','ai_enabled','ai_limit','api_provider','api_base_url','api_model', 'sort_mode',
                           'sources','auto_download','download_limit','max_pdf_mb',
                           'zotero_enabled','zotero_mode','zotero_db_path','zotero_collection_key',
                           'zotero_include_children','zotero_refresh_keywords','zotero_keyword_limit',
                           'max_queries_per_source','source_query_timeout_seconds','source_total_timeout_seconds','update_check_enabled','auto_update_on_startup','update_check_interval_hours','service_run_mode',
                           'research_goal','openreview_invitation','ai_rerank_enabled','ai_rerank_limit','schedule_all_topics',
                           'llm_input_usd_per_million','llm_output_usd_per_million','llm_data_consent'}
                cfg = read_config()
                cfg.update({k:v for k,v in data.items() if k in allowed})
                for source in ('springer','elsevier','sciencedirect'):
                    key_owner = 'elsevier' if source == 'sciencedirect' else source
                    if source in cfg.get('sources',[]) and not get_credential(key_owner):
                        raise ValueError(f'{source} 尚未配置 API Key。请展开对应来源设置并保存密钥后重试。')
                cfg = save_config(cfg)
                if cfg.get('update_check_enabled'):
                    update_checker.schedule(cfg)
                key = str(data.get('api_key') or '').strip()
                if key:
                    save_api_key(cfg['api_provider'],key)
                try:
                    saved = bool(get_api_key(cfg['api_provider']))
                except RuntimeError:
                    saved = False
                self.respond(200, {'ok':True,'api_key_saved':saved})
            elif route == '/api/source-credential':
                name=str(data.get('source') or '')
                if name not in {'springer','elsevier','openalex'}:
                    raise ValueError('暂不支持该来源的密钥设置')
                field=str(data.get('field') or 'key')
                if field not in ({'key','insttoken'} if name=='elsevier' else {'key'}):
                    raise ValueError('来源凭据字段无效')
                value=data.get('value')
                if not isinstance(value,str):
                    raise ValueError('凭据格式不正确')
                save_credential(name,field,value)
                self.respond(200,{'ok':True,'state':credential_state().get(name,{})})
            elif route == '/api/key/remove':
                clear_api_key(read_config()['api_provider'])
                self.respond(200, {'ok':True})
            elif route == '/api/model/test':
                if set(data) != {'confirm_remote_test'} or data.get('confirm_remote_test') is not True:
                    raise ValueError('连接测试会向服务商发送固定测试文本，请先确认。')
                cfg=read_config()
                provider=str(cfg.get('api_provider') or '')
                model=str(cfg.get('api_model') or '')
                host=urlsplit(str(cfg.get('api_base_url') or '')).hostname or ''
                key,key_source=get_api_key_with_source(provider)
                if not key:
                    self.respond(422,{'ok':False,'error':'尚未找到当前服务商的 API Key。请保存密钥后重试。',
                                      'code':'MODEL_KEY_MISSING','provider':provider,'model':model,
                                      'destination_host':host,'credential_source':'missing'})
                    return
                started=time.monotonic()
                try:
                    reply=test_connection(cfg,key=key)
                except ModelServiceError as exc:
                    request_id=DIAGNOSTICS.record('model_connection_test',severity='error',
                        method='POST',route=route,code=exc.code,task='test_api',
                        detail='provider='+provider+';host='+host,error=exc)
                    self.respond(424,{'ok':False,'error':str(exc),'code':exc.code,
                        'request_id':request_id,'provider':provider,'model':model,
                        'destination_host':host,'credential_source':key_source,
                        'latency_ms':round((time.monotonic()-started)*1000)})
                    return
                elapsed=round((time.monotonic()-started)*1000)
                DIAGNOSTICS.record('model_connection_test',method='POST',route=route,
                    code='MODEL_CONNECTION_OK',task='test_api',
                    detail='provider='+provider+';host='+host,duration_ms=elapsed)
                self.respond(200,{'ok':True,'provider':provider,'model':model,
                    'destination_host':host,'credential_source':key_source,
                    'latency_ms':elapsed,'reply':reply})
            elif route == '/api/job':
                mode = str(data.get('mode','search'))
                if mode not in {'search','search_all','export','export_all','test_api','download','index_fulltext','analyze_fulltext','analyze_experiments','export_experiments','synthesis'}:
                    raise ValueError('不支持的任务')
                if mode=='test_api' and data.get('confirm_remote_test') is not True:
                    raise ValueError('连接测试将向服务商发送测试文本，请确认后再试。')
                if mode in ('analyze_fulltext','analyze_experiments') and (
                    not read_config().get('llm_data_consent',False) or data.get('confirm_data_transfer') is not True
                ):
                    raise ValueError('模型分析需要明确授权发送所选论文片段。')
                ids = data.get('ids', []) if mode in ('download','index_fulltext','analyze_fulltext','analyze_experiments') else []
                if mode=='download':
                    if not isinstance(ids,list) or len(ids)>20 or not ids or any(not isinstance(x,str) or len(x)>150 for x in ids):
                        raise ValueError('请选择 1 至 20 篇论文下载')
                if mode in ('index_fulltext','analyze_fulltext','analyze_experiments'):
                    upper=10 if mode=='index_fulltext' else 1
                    if (not isinstance(ids,list) or not 1<=len(ids)<=upper or
                            any(not isinstance(x,str) or not x or len(x)>150 for x in ids)):
                        raise ValueError(f'全文任务请选择 1 至 {upper} 篇有效论文。')
                runtime.start(mode,ids)
                self.respond(202, {'ok':True,'mode':mode})
            elif route == '/api/zotero/web-sync':
                from .zotero.web_sync import ZoteroWebSync
                from .local_triage import save_note as store_note
                valid_fields=(
                    {'paper_id','stage'},
                    {'paper_id','stage','parent','library_version','fingerprint'},
                    {'paper_id','stage','parent','note_key','remote_fingerprint','local_revision'},
                )
                if set(data) not in valid_fields:
                    raise ValueError('Zotero 同步参数无效')
                pid=str(data.get('paper_id') or '')
                if not 1<=len(pid)<=150:raise ValueError('论文 ID 无效')
                topic=read_config()['active_topic_id']
                with open_database() as db:
                    row=db.execute("""SELECT p.paper_id,p.title,p.doi,p.url,
                         COALESCE(n.note,'') AS note,
                         COALESCE(n.next_action,'none') AS next_action,
                         COALESCE(n.revision,0) AS revision
                         FROM papers p JOIN topic_papers tp ON tp.paper_id=p.paper_id
                         LEFT JOIN local_paper_notes n ON n.paper_id=p.paper_id AND n.topic_id=tp.topic_id
                         WHERE p.paper_id=? AND tp.topic_id=?""",(pid,topic)).fetchone()
                if not row:raise ValueError('请先在当前研究主题中收录这篇论文')
                paper=dict(row);note=paper.pop('note')
                revision=paper.pop('revision');action=paper.pop('next_action')
                client=ZoteroWebSync()
                if data['stage']=='preview':
                    if not note:raise ValueError('请先为这篇论文保存阅读笔记')
                    self.respond(200,client.preview(paper,note))
                elif data['stage']=='confirm':
                    result=client.confirm(paper,note,parent=data.get('parent'),
                         version=data.get('library_version'),
                         expected_fingerprint=data.get('fingerprint'))
                    self.respond(200,result)
                elif data['stage']=='import_preview':
                    result=client.preview_import(paper)
                    self.respond(200,{**result,'local_revision':revision,
                        'existing_note_length':len(note)})
                elif data['stage']=='import_confirm':
                    remote=client.confirm_import(paper,parent=data.get('parent'),
                        note_key=data.get('note_key'),expected_fingerprint=data.get('remote_fingerprint'))
                    if type(data.get('local_revision')) is not int or data['local_revision']!=revision:
                        raise NoteConflict('本地笔记在预览后已变化，请刷新核对后再导入')
                    if remote in note:
                        self.respond(200,{'ok':True,'updated':False,
                            'message':'这段 Zotero 笔记已存在，本地内容未更改'})
                    else:
                        combined=note+'\n\n【来自 Zotero 的人工笔记】\n'+remote if note else remote
                        if len(combined)>1600:raise ValueError('合并后超出 1600 字，请先精简本地笔记')
                        with open_database() as db:
                            result=store_note(db,topic,pid,combined,action,revision)
                        self.respond(200,{'ok':True,'updated':True,'note_revision':result['note_revision']})
                else:
                    raise ValueError('请先预览，再确认与 Zotero 同步')
            elif route == '/api/zotero/collections':
                mode = str(data.get('mode','auto'))
                path = str(data.get('db_path') or '').strip()
                if len(path)>2000:raise ValueError('数据库路径太长。')
                reader = ZoteroReader(mode,path)
                collections = reader.collections()
                self.respond(200, {'collections':[asdict(c) for c in collections],
                    'backend':reader.backend, 'database_path':reader.resolved_path,
                    'count':len(collections)})
            elif route == '/api/zotero/preview':
                mode = str(data.get('mode','auto'))
                path = str(data.get('db_path') or '').strip()
                collection = str(data.get('collection_key') or '').strip()
                include_children = bool(data.get('include_children',True))
                n = max(1,min(15,int(data.get('keyword_limit',8))))
                if len(path)>2000 or len(collection)>64:
                    raise ValueError('Zotero 参数无效')
                profile=build_profile(mode,path,collection,include_children,n)
                self.respond(200, {'collection':profile.collection_name,
                   'count':len(profile.references), 'keywords':profile.keywords,
                   'backend':profile.source,
                   'references':[{'title':r.title, 'tags':r.tags[:6], 'date':r.date,
                     'has_abstract':bool(r.abstract)} for r in profile.references[:12]]})
            elif route == '/api/zotero/apply':
                mode = str(data.get('mode','auto'))
                path = str(data.get('db_path') or '').strip()
                collection = str(data.get('collection_key') or '').strip()
                children = bool(data.get('include_children',True))
                keywords = data.get('keywords') or []
                if isinstance(keywords,str):
                    import re
                    keywords = re.split(r'[,，;；\n]',keywords)
                if not isinstance(keywords,list):
                    raise ValueError('关键词格式不正确。')
                keywords=[str(k).strip()[:100] for k in keywords if str(k).strip()][:15]
                if not keywords:
                    raise ValueError('请至少保留一个检索关键词。')
                # Check the collection before committing persistent settings.
                reader=ZoteroReader(mode,path)
                if collection not in {c.key for c in reader.collections()}:
                    raise ValueError('收藏夹不存在，请重新连接。')
                cfg=read_config()
                cfg.update({'zotero_enabled':True, 'zotero_mode':mode,
                    'zotero_db_path':path, 'zotero_collection_key':collection,
                    'zotero_include_children':children,
                    'zotero_refresh_keywords':bool(data.get('refresh_keywords',False)),
                    'zotero_keyword_limit':max(1,min(15,int(data.get('keyword_limit',8)))),
                    'keywords':keywords})
                save_config(cfg)
                self.respond(200,{'ok':True,'keywords':keywords})
            elif route == '/api/zotero/disable':
                cfg=read_config()
                cfg['zotero_enabled']=False
                save_config(cfg)
                self.respond(200,{'ok':True})
            elif route == '/api/zotero/pick-database':
                # Native local-file chooser; no browser file upload or copy of zotero.sqlite.
                try:
                    import tkinter as tk
                    from tkinter import filedialog
                    root=tk.Tk();root.withdraw()
                    try:
                        chosen=filedialog.askopenfilename(title='选择 Zotero 数据库',
                            filetypes=[('Zotero 数据库','zotero.sqlite'),('SQLite 数据库','*.sqlite')])
                    finally:root.destroy()
                except (ImportError,RuntimeError,Exception) as exc:
                    raise ValueError('本机文件选择窗口无法打开，请手动粘贴 Zotero 数据目录路径。') from exc
                self.respond(200,{'path':str(chosen)})
            elif route == '/api/papers/bulk':
                if set(data)!={'paper_ids','action'}:
                    raise ValueError('请提供论文 ID 列表和操作类型')
                topic_id=read_config().get('active_topic_id','default')
                with open_database() as db:
                    result=local_bulk_flags(db,topic_id,data['paper_ids'],data['action'])
                self.respond(200,result)
            elif route == '/api/paper/note':
                if set(data)!={'id','note','next_action','expected_revision'}:
                    raise ValueError('阅读笔记字段不完整')
                topic_id=read_config().get('active_topic_id','default')
                with open_database() as db:
                    result=local_save_note(db,topic_id,data['id'],data['note'],
                                           data['next_action'],data['expected_revision'])
                self.respond(200,result)
            elif route in ('/api/trace/anchor','/api/trace/claim','/api/trace/confirm'):
                from .evidence_chain import local_chain,RevisionConflict
                topic=read_config().get('active_topic_id','default')
                if route.endswith('/anchor'):
                    if set(data)!= {'paper_id','page','quote','experiment_id','expected_sha256'}:
                        raise ValueError('原文定位字段不完整')
                    operation='add_anchor'
                    params=(data['paper_id'],data['page'],data['quote'])
                    kw={'experiment_id':data['experiment_id'],'expected_sha256':data['expected_sha256']}
                elif route.endswith('/claim'):
                    if set(data)!= {'body','kind','anchor_ids','expected_revision','claim_id'}:
                        raise ValueError('研究结论字段不完整')
                    operation='save_claim'
                    params=(data['body'],data['kind'],data['anchor_ids'],data['expected_revision'])
                    kw={'claim_id':data['claim_id']}
                else:
                    if set(data)!= {'claim_id','expected_revision','review_note','decision'}:
                        raise ValueError('结论复核字段不完整')
                    operation='confirm'
                    params=(data['claim_id'],data['expected_revision'],data['review_note'])
                    kw={'decision':data['decision']}
                try:
                    result=local_chain(topic,operation,*params,db_path=DB_FILE,**kw)
                except RevisionConflict as exc:
                    self.respond(409,{'error':str(exc),'code':'CLAIM_REVISION_CONFLICT'});return
                self.respond(200,result)
            elif route == '/api/paper':
                pid = str(data.get('id','')).strip()
                if not pid or len(pid)>100:
                    raise ValueError('论文 ID 无效')
                with open_database() as db:
                    updated = update_paper_flags(db, pid, starred=data.get('starred'),status=data.get('status'),
                                                 feedback=data.get('feedback'),
                                                 topic_id=read_config().get('active_topic_id','default'))
                self.respond(200 if updated else 404, {'ok':updated})
            elif route == '/api/schedule':
                action = str(data.get('action','status'))
                if action == 'install':
                    result = scheduler.install(read_config()['schedule_time'])
                elif action == 'remove':
                    result = scheduler.remove()
                elif action == 'run':
                    result = scheduler.run_now()
                else:
                    result = scheduler.status()
                runtime.refresh_schedule()
                self.respond(200, result)
            elif route == '/api/folder':
                folder = get_output_dir(read_config())
                folder.mkdir(parents=True, exist_ok=True)
                if os.name == 'nt':
                    os.startfile(str(folder))
                elif sys.platform == 'darwin':
                    subprocess.Popen(['open',str(folder)])
                else:
                    subprocess.Popen(['xdg-open',str(folder)])
                self.respond(200, {'ok':True})
            elif route == '/api/shutdown':
                if runtime.state()['busy']:
                    raise ValueError('任务正在运行，请完成后再退出工作台。')
                self.respond(200, {'ok':True})
                threading.Thread(target=self.server.shutdown, daemon=True).start()
            else:
                self.respond(404, {'error':'页面不存在'})
        except NoteConflict as exc:
            self.respond(409, {'error':str(exc)[:350], 'code':'NOTE_CONFLICT'})
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError) as exc:
            # The browser closed the response stream. Headers may have already
            # been sent; a second HTTP error response would be invalid.
            DIAGNOSTICS.record('client_disconnected', severity='info',
                method=self.command, route=self.path, code='CLIENT_DISCONNECTED', error=exc)
            return
        except ModelServiceError as exc:
            request_id = DIAGNOSTICS.record('model_error', severity='warning',
                 method='POST', route=self.path, code=exc.code, error=exc)
            self.respond(424, {'error':str(exc), 'code':exc.code, 'request_id':request_id})
        except CredentialError as exc:
            request_id = DIAGNOSTICS.record('credential_error', severity='warning',
                 method='POST', route=self.path, code='CREDENTIAL_ACCESS', error=exc)
            self.respond(422, {'error':str(exc), 'code':'CREDENTIAL_ACCESS', 'request_id':request_id})
        except ValueError as exc:
            self.respond(400, {'error':str(exc)[:350]})
        except (sqlite3.DatabaseError, OSError, MigrationError) as exc:
            state = storage_failure(exc, APP_ROOT)
            runtime.storage_health = state
            request_id = DIAGNOSTICS.record('storage_error', severity='error',
                 method='POST' if self.command == 'POST' else 'GET', route=self.path,
                 code=state['code'], error=exc)
            self.respond(503, {'error':state['message'], 'code':state['code'],
                               'request_id':request_id})
        except Exception as exc:
            request_id = DIAGNOSTICS.record('internal_error', severity='error',
                 method='POST', route=self.path, code='INTERNAL_ERROR', error=exc)
            self.respond(500, {'error':'服务器内部错误，请下载运行日志并提供错误编号。',
                               'code':'INTERNAL_ERROR','request_id':request_id})


def run_server(port: int = 8765):
    # Read before opening a listening socket; a damaged OneDrive config must
    # never kill the process after the port is already bound.
    from .core import DEFAULTS, validate_config
    # Persist first-time settings BEFORE creating any diagnostics file.
    # A pre-created logs/runtime.jsonl would make the workspace look non-empty.
    try:
        initialize_fresh_workspace(APP_CONFIG, DEFAULTS, validate_config)
        startup_config = read_config()
        DIAGNOSTICS.record('server_starting',method='SYSTEM',code='STARTUP')
    except Exception as exc:
        DIAGNOSTICS.record('server_startup_failed', severity='error',
                           method='SYSTEM',code='STARTUP_FAILED',error=exc)
        raise
    httpd = ThreadingHTTPServer(('127.0.0.1', port), Handler)
    httpd.daemon_threads = True
    httpd.token = secrets.token_urlsafe(24)
    from .desktop_identity import read_or_create_secret, instance_fingerprint
    httpd.desktop_supervision_key=read_or_create_secret(APP_ROOT/'data')
    httpd.desktop_instance=instance_fingerprint(httpd.desktop_supervision_key)
    update_checker.schedule(startup_config)  # asynchronous; HTTP remains responsive offline
    def idle_watch():
        while True:
            time.sleep(15)
            update_checker.schedule(read_config())  # persisted 24h cooldown
            if '--web' not in sys.argv and read_config().get('service_run_mode')!='background' and time.monotonic()-runtime.last_seen > 600 and not runtime.state()['busy']:
                httpd.shutdown()
                return
    Thread(target=idle_watch,daemon=True).start()
    DIAGNOSTICS.record('server_listening',method='SYSTEM',code='READY')
    print(f'Paper-Radar running at http://127.0.0.1:{port}', flush=True)
    try:
        httpd.serve_forever(poll_interval=.3)
    except KeyboardInterrupt:
        print('已收到 Ctrl+C，Paper-Radar 服务正在退出。',flush=True)
    finally:
        DIAGNOSTICS.record('server_stopped',method='SYSTEM',code='STOPPED')
        httpd.server_close()

