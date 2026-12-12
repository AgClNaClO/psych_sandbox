import React, { useEffect, useMemo, useRef, useState } from 'react';
import { api } from '../services/api';
import { useSimulationRuns } from '../hooks/useSimulationRuns';
import type { CaseSummary, SimulationJobPayload } from '../types';
import {
  Square, XCircle, RotateCcw, FileText, FlaskConical, History,
  MessageSquare, ChevronDown, ChevronRight, PanelLeftClose, PanelLeftOpen, PanelRightOpen, Settings2,
  ShieldCheck, BookOpen, Brain, X, Check, Search,
} from 'lucide-react';
import { currentStatus } from '../utils/progress';
import { getReplayMessages } from '../utils/replay';
import { getSessionResumePayload, inProgress } from '../utils/simulation';
import { formatScore, normalizeTherapy, stageName, statusLabels, statusTone } from '../utils/display';
import { SimulationConfig } from './SimulationConfig';
import { SimulationProgress } from './SimulationProgress';
import { RunCleanup } from './RunCleanup';
import { MemoryDetails } from './MemoryDetails';
import './SimulationHub.css';

export const SimulationHub: React.FC = () => {
  const [cases, setCases] = useState<CaseSummary[]>([]);
  const {
    runs, jobs, job: trackedJob, runId: selectedRunId, detail: displayedRun,
    progress, connected, ready, error: syncError, running: jobRunning,
    busyAction, requestAction, addJob, removeRuns, refresh, select,
  } = useSimulationRuns();
  const [historyQuery, setHistoryQuery] = useState('');
  const [cursor, setCursor] = useState<{ runId: string | null; session: number; turn: number | null }>();
  const selectedSessionIdx = cursor?.runId === selectedRunId ? cursor.session : 1;
  const selectedTurnIdx = cursor?.runId === selectedRunId ? cursor.turn : null;

  const [inspectorOpen, setInspectorOpen] = useState(false);
  const [configOpen, setConfigOpen] = useState(false);
  const [sidebarCollapsed, setSidebarCollapsed] = useState(false);
  const sidebarExpandRef = useRef<HTMLButtonElement>(null);
  const sidebarCollapseRef = useRef<HTMLButtonElement>(null);
  const sessionTabsRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (sidebarCollapsed) sidebarExpandRef.current?.focus({ preventScroll: true });
  }, [sidebarCollapsed]);

  useEffect(() => {
    const closePanels = (event: KeyboardEvent) => {
      if (event.key === 'Escape' && !document.querySelector('dialog[open]')) { setInspectorOpen(false); setConfigOpen(false); }
    };
    window.addEventListener('keydown', closePanels);
    return () => window.removeEventListener('keydown', closePanels);
  }, []);

  const [loading, setLoading] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const simulationBusy = jobs.some(inProgress);

  const caseTitles = useMemo(() => new Map(cases.map(item => [item.case_id, item.title])), [cases]);
  const query = runs.length > 1 ? historyQuery.trim().toLowerCase() : '';
  const matchingRuns = runs.filter(run => [
    run.case_id, run.run_id, normalizeTherapy(run.therapy), statusLabels[run.status], caseTitles.get(run.case_id),
  ].join(' ').toLowerCase().includes(query));

  const handleStartSimulation = async (payload: SimulationJobPayload | null) => {
    if (loading || !ready || simulationBusy || !payload) return;
    try {
      setLoading(true);
      setErrorMsg(null);
      const job = await api.createSimulationJob(payload);
      setConfigOpen(false);
      addJob(job);
    } catch (err) {
      setErrorMsg((err as Error).message);
    } finally {
      setLoading(false);
    }
  };

  async function control(action: 'stop' | 'cancel') {
    if (action === 'cancel' && !window.confirm('确定取消当前任务？未提交的会谈进度将丢失。')) return;
    setErrorMsg(null);
    try { await requestAction(action); }
    catch (error) { setErrorMsg((error as Error).message); }
  }

  const currentSession = displayedRun?.sessions.find(s => s.session_index === selectedSessionIdx)
    ?? displayedRun?.sessions[0];
  const currentTurn = currentSession?.turns.find((t) => t.turn_index === selectedTurnIdx);

  useEffect(() => {
    const tabs = sessionTabsRef.current;
    if (!tabs) return;
    const revealSelectedSession = () => {
      const active = tabs.querySelector('.session-tab.active');
      if (!active) return;
      const item = active.getBoundingClientRect();
      const viewport = tabs.getBoundingClientRect();
      if (item.left < viewport.left) tabs.scrollLeft += item.left - viewport.left;
      else if (item.right > viewport.right) tabs.scrollLeft += item.right - viewport.right;
    };
    const observer = new ResizeObserver(revealSelectedSession);
    observer.observe(tabs);
    revealSelectedSession();
    return () => observer.disconnect();
  }, [selectedSessionIdx, selectedRunId, displayedRun?.sessions.length]);

  const runSummary = runs.find((run) => run.run_id === selectedRunId);
  const status = currentStatus(trackedJob, displayedRun ?? runSummary);
  const showResume = !jobRunning && displayedRun && ['stopped', 'failed'].includes(displayedRun.status);
  const resumePayload = displayedRun ? getSessionResumePayload(displayedRun) : null;
  const runCase = cases.find((item) => item.case_id === (displayedRun?.case_id ?? runSummary?.case_id ?? trackedJob?.payload.case_id));
  const report = jobRunning ? null : displayedRun?.holistic_report;
  const emptyTitle = syncError ? '运行记录同步失败'
    : displayedRun || trackedJob ? (jobRunning ? '等待会谈提交' : '暂无已提交的会谈')
    : selectedRunId || !ready ? '正在加载会谈记录' : '从一次会谈开始';
  const emptyMessage = syncError ? '请检查工作台服务，然后重新同步。'
    : displayedRun || trackedJob ? (jobRunning ? '每场会谈完成并保存后，可在这里回放。' : '本次运行没有可回放的对话。')
    : selectedRunId || !ready ? '正在读取已保存的轨迹与分析结果。' : '选择来访者案例并启动实验，或从历史运行中查看会谈。';
  const scales: { label: string; score: number; role: string }[] = [];
  for (const [group, role] of [[report?.counselor_specific, 'counselor'], [report?.counselor_shared, 'shared'], [report?.client_specific, 'client']] as const) {
    for (const item of group ?? []) {
      if (item?.name && typeof item.score === 'number'
        && (role !== 'shared' || ['wai', 'htais', 'rro'].includes(item.name))) {
        scales.push({ label: item.name.toUpperCase(), score: item.score, role });
      }
    }
  }

  return (
    <div className={`three-column-container simulation-workspace ${inspectorOpen ? 'inspector-open' : ''} ${configOpen ? 'config-open' : ''} ${sidebarCollapsed ? 'config-collapsed' : ''}`}>
      {(inspectorOpen || configOpen) && <button className="workspace-scrim" aria-label="关闭侧栏"
        onClick={() => { setInspectorOpen(false); setConfigOpen(false); }} />}

      <button ref={sidebarExpandRef} type="button" className="sidebar-expand" aria-label="展开左侧栏" title="展开配置与历史记录"
        aria-controls="simulation-config" aria-expanded={!sidebarCollapsed} onClick={() => {
          setSidebarCollapsed(false);
          window.requestAnimationFrame(() => sidebarCollapseRef.current?.focus({ preventScroll: true }));
        }}><PanelLeftOpen size={16} /></button>

      <aside id="simulation-config" className="column-left sim-sidebar" aria-label="实验配置与历史记录">
        <div className="sim-panel-heading">
          <span className="panel-heading-icon"><FlaskConical size={18} /></span>
          <div><h2>实验配置</h2><p>新建自动仿真</p></div>
          <button ref={sidebarCollapseRef} type="button" className="icon-button sidebar-collapse" aria-label="折叠左侧栏" title="折叠配置与历史记录"
            aria-controls="simulation-config" aria-expanded={!sidebarCollapsed} onClick={() => { setSidebarCollapsed(true); setConfigOpen(false); }}><PanelLeftClose size={17} /></button>
          <button className="icon-button config-close" aria-label="关闭实验配置" onClick={() => setConfigOpen(false)}><X size={17} /></button>
        </div>
        <div className="column-body sim-sidebar-body">
          <SimulationConfig cases={cases} onCasesLoaded={setCases} onStart={handleStartSimulation}
            ready={ready} simulationBusy={simulationBusy} loading={loading} error={configOpen ? errorMsg : null} />

          <section className="sim-history" aria-label="历史运行记录">
            <div className="section-label"><History size={15} /><h3>历史运行</h3><span className="count-badge">{runs.length}</span>
              <RunCleanup statusLabels={statusLabels} onDeleted={removeRuns} />
              <button className="icon-button" onClick={refresh} aria-label="刷新运行记录" title="刷新运行记录"><RotateCcw size={14} /></button>
            </div>
            {runs.length > 1 && <label className="search-field"><Search size={14} />
              <input type="search" aria-label="筛选历史运行" placeholder="搜索案例、编号或状态" value={historyQuery}
                onChange={event => setHistoryQuery(event.target.value)} /></label>}
            <div className="sim-run-list">
              {!!runs.length && !matchingRuns.length && <p className="sidebar-empty">没有匹配的运行。</p>}
              {runs.length === 0 && <p className="sidebar-empty">暂无运行记录，启动实验后会显示在这里。</p>}
              {matchingRuns.map((run) => <button key={run.run_id} className={`sim-run-card ${selectedRunId === run.run_id ? 'selected' : ''}`}
                aria-pressed={selectedRunId === run.run_id} onClick={() => {
                  setErrorMsg(null);
                  setInspectorOpen(false);
                  select({ kind: 'run', id: run.run_id });
                  setConfigOpen(false);
                }}>
                <div className="run-card-title"><strong>{caseTitles.get(run.case_id) ?? run.case_id}</strong>
                  <span className={`tag tag-${statusTone(run.status)}`}>{statusLabels[run.status] ?? run.status}</span>
                </div>
                <div className="run-card-meta"><span>{normalizeTherapy(run.therapy).toUpperCase()}</span><span>{run.completed_sessions} 场会谈</span>
                  {run.holistic_score != null && <span>督导 {formatScore(run.holistic_score)}</span>}
                </div>
                <div className="run-card-id">{run.run_id}{selectedRunId === run.run_id && <Check size={13} />}</div>
              </button>)}
            </div>
          </section>
        </div>
      </aside>

      <section className="column-center sim-main" aria-label="运行现场与会谈回放">
        <header className="replay-heading">
          <div className="replay-heading-title">

            <div className="replay-title-row"><h1>{runCase?.title ?? (selectedRunId ? '仿真会谈' : '自动实验台')}</h1>
              {status && <span className={`tag tag-${statusTone(status)}`}>{statusLabels[status] ?? status}</span>}
            </div>
            {selectedRunId && <p className="replay-run-id">{selectedRunId}<span>·</span>{normalizeTherapy(displayedRun?.therapy ?? runSummary?.therapy).toUpperCase()}</p>}
          </div>
          <div className="replay-actions">
            <button className="btn btn-secondary config-toggle" aria-controls="simulation-config" aria-expanded={configOpen} onClick={() => { setConfigOpen(true); setInspectorOpen(false); }}><Settings2 size={14} />实验配置</button>
            {showResume && <button className="btn btn-secondary resume-simulation" onClick={() => handleStartSimulation(resumePayload)}
              disabled={!ready || loading || simulationBusy || !resumePayload}
              title="从最后已提交的会谈边界恢复，沿用原实验配置"><RotateCcw size={13} />从会谈边界续跑</button>}
            {jobRunning && <>
              <button className="btn btn-secondary" onClick={() => control('stop')}
                disabled={busyAction || trackedJob?.stop_requested || trackedJob?.cancel_requested}
                title="在下一会谈开始前停止"><Square size={13} />边界停止</button>
              <button className="btn btn-quiet-danger" onClick={() => control('cancel')}
                disabled={busyAction || trackedJob?.cancel_requested}><XCircle size={14} />取消任务</button>
            </>}
            {!jobRunning && displayedRun && runSummary?.has_html_report && <a href={`/api/runs/${displayedRun.run_id}/report`} target="_blank" rel="noreferrer" className="btn btn-secondary report-link"><FileText size={14} />查看报告</a>}
            <button className="btn btn-secondary inspector-toggle" aria-controls="simulation-inspector" aria-expanded={inspectorOpen} onClick={() => { setInspectorOpen(!inspectorOpen); setConfigOpen(false); }}><PanelRightOpen size={14} />分析与督导</button>
          </div>
          {showResume && <p className="resume-caption" role="status">
            {resumePayload
              ? `已提交 ${displayedRun.sessions.length}/${resumePayload.session_count} 场；${displayedRun.sessions.length < resumePayload.session_count
                ? `从第 ${displayedRun.sessions.length + 1} 场恢复` : '重试会后评估'}，沿用原实验配置。`
              : '原运行目录或恢复信息不完整，或疗程已关闭，无法从会谈边界续跑。'}
          </p>}
        </header>

        {(syncError || errorMsg) && <div className="sim-error sync-error" role="alert">
          <span>{errorMsg || syncError}</span>
          <button className="btn btn-secondary" onClick={() => { setErrorMsg(null); refresh(); }}>重新同步</button>
        </div>}
        {displayedRun && displayedRun.sessions.length > 0 && <div className="session-navigation">
          <div ref={sessionTabsRef} className="session-tabs" role="group" aria-label="选择会谈">
            {displayedRun.sessions.map((session) => <button key={session.session_index} className={`session-tab ${currentSession?.session_index === session.session_index ? 'active' : ''}`}
              aria-pressed={currentSession?.session_index === session.session_index} onClick={() => { setCursor({ runId: selectedRunId, session: session.session_index, turn: null }); }}>
              第 {session.session_index} 场
            </button>)}
          </div>
          <span className="session-total">共 {displayedRun.sessions.length} 场</span>
        </div>}

        {(trackedJob || displayedRun) && <SimulationProgress job={trackedJob} run={displayedRun}
          progress={progress} connected={connected}
          experiments={jobs.map((job, index) => ({ id: job.job_id,
            label: `${caseTitles.get(job.payload.case_id) ?? '仿真实验'} · ${statusLabels[job.status] ?? job.status} · ${index + 1}`,
          }))} onSelect={id => select(id ? { kind: 'job', id } : null)} />}

        <div className="column-body sim-transcript" key={`${selectedRunId}-${selectedSessionIdx}`}>
          {currentSession ? <>
            <div className="transcript-caption"><span>第 {currentSession.session_index} 场会谈<span className="caption-dot">·</span>{currentSession.turns.length} 轮对话</span>{currentSession.winner_index != null && <span>RFT 选中候选 {currentSession.winner_index}</span>}</div>
            <div className="messages-timeline replay-timeline">
              {currentSession.turns.map((turn) => <article key={turn.turn_index} className={`replay-turn ${selectedTurnIdx === turn.turn_index ? 'selected' : ''}`}>
                <button className="turn-selector" aria-label={`查看轮次 ${turn.turn_index} 的决策依据`} aria-pressed={selectedTurnIdx === turn.turn_index}
                  onClick={() => {
                    setCursor({ runId: selectedRunId, session: currentSession.session_index, turn: turn.turn_index });
                    setInspectorOpen(true);
                    window.requestAnimationFrame(() => document.querySelector('.turn-insight')?.scrollIntoView({ block: 'nearest' }));
                  }}>
                  <span>轮次 {String(turn.turn_index).padStart(2, '0')}</span><span>{selectedTurnIdx === turn.turn_index ? '正在查看决策' : '查看决策'}<ChevronRight size={12} /></span>
                </button>
                {getReplayMessages(turn).map((message) => <div key={message.role} className={`replay-message ${message.role}`}>
                  <div className="speaker-avatar" aria-hidden="true">{message.role === 'counselor' ? '咨' : '访'}</div>
                  <div className="replay-message-content">
                    <div className="message-sender-label"><strong>{message.role === 'counselor' ? '咨询师' : '来访者'}</strong>
                      {message.role === 'counselor' && !!turn.chosen_skills?.length && <span className="message-skill-count" title={turn.chosen_skills.join('、')}><Brain size={11} />{turn.chosen_skills.length} 项技能</span>}
                    </div>
                    <div className={`message-bubble ${message.role}`}>{message.content}</div>
                  </div>
                </div>)}
              </article>)}
            </div>
            {currentSession.turns.length === 0 && <p className="sidebar-empty">本场会谈暂无已提交的对话。</p>}
            {currentSession.turns.length > 0 && <div className="transcript-end"><span />本场会谈记录结束<span /></div>}
          </> : <div className="simulation-empty">
            <div className="empty-state-icon"><MessageSquare size={28} strokeWidth={1.5} /></div>
            <h2>{emptyTitle}</h2>
            <p>{emptyMessage}</p>
            {!jobRunning && <button className="btn btn-primary config-toggle" onClick={() => setConfigOpen(true)}><Settings2 size={14} />配置实验</button>}
          </div>}
        </div>
      </section>

      <aside id="simulation-inspector" className="column-right sim-inspector" aria-label="分析与督导">
        <div className="sim-panel-heading"><span className="panel-heading-icon inspector-icon"><ShieldCheck size={18} /></span>
          <div><h2>分析与督导</h2><p>规划、证据与全疗程评估</p></div>
          <button className="icon-button inspector-close" aria-label="关闭分析与督导" onClick={() => setInspectorOpen(false)}><X size={17} /></button>
        </div>
        <div className="column-body sim-inspector-body">
          {report && <section className="supervision-card" aria-label="整体督导报告">
            <div className="insight-card-title"><ShieldCheck size={15} /><h3>整体督导报告</h3><span className="small-label">全疗程</span></div>
            <div className="supervision-scores">
              <div><span>咨询师总督导分</span><p><strong>{formatScore(report.holistic_score ?? report.counselor_overall)}</strong><span>/ 10</span></p></div>
              <div><span>来访者评定</span><p><strong>{formatScore(report.client_score ?? report.client_overall)}</strong><span>/ 10</span></p></div>
            </div>
            {scales.length > 0 && <div className="scale-scores">{scales.map((scale, index) => <span key={index} className={`scale-score ${scale.role}`}><span>{scale.label}</span><strong>{formatScore(scale.score)}</strong></span>)}</div>}
            <details className="supervision-summary"><summary>评估摘要<ChevronDown size={13} /></summary><p>{report.summary || '暂无评估摘要。'}</p></details>
            <div className="supervision-source">PsychEvalSupervisor<span>· 完整轨迹后评分</span></div>
          </section>}

          <section className="insight-card turn-insight" aria-label="轮次决策">
            <div className="insight-card-title"><Brain size={15} /><h3>{currentTurn ? `轮次 ${String(currentTurn.turn_index).padStart(2, '0')} · 决策依据` : '咨询师决策依据'}</h3></div>
            {currentTurn ? <>
              {currentTurn.counselor_plan_summary && <div className="planning-summary"><h4>规划与评估摘要</h4><p>{currentTurn.counselor_plan_summary}</p></div>}
              {!!currentTurn.chosen_skills?.length && <div className="selected-skill-list">{currentTurn.chosen_skills.map((skill) => <span className="tag tag-info" key={skill}>{skill}</span>)}</div>}
              <h4 className="evidence-heading">技能与证据原文</h4>
              {currentTurn.skill_evidence?.length ? currentTurn.skill_evidence.map((evidence, index) => <div className="skill-evidence" key={index}>
                <strong>{evidence.skill_id}</strong><blockquote>{evidence.evidence_quote}</blockquote><p>{evidence.reason}</p>
              </div>) : <p className="insight-muted">本轮未记录技能依据。</p>}
            </> : <div className="decision-placeholder"><div><MessageSquare size={20} strokeWidth={1.5} /></div><p>选择对话中的「查看决策」</p><span>查看该轮规划、技能与证据原文</span></div>}
          </section>

          {currentSession?.plan && <details className="insight-card insight-details" open>
            <summary><BookOpen size={15} /><h3>会谈计划</h3><ChevronDown size={14} /></summary>
            <div className="plan-stage">当前阶段<span className="tag tag-neutral">{stageName(currentSession.plan.stage)}</span></div>
            <h4>本场目标</h4><ul className="plan-objectives">{currentSession.plan.objectives?.map((objective: string, index: number) => <li key={index}>{objective}</li>)}</ul>
          </details>}

          {currentSession?.memory_snapshot && <details className="insight-card insight-details" open>
            <summary><History size={15} /><h3>允许记忆</h3><ChevronDown size={14} /></summary>
            <MemoryDetails key={selectedRunId + '-' + currentSession.session_index} snapshot={currentSession.memory_snapshot} />
          </details>}
          {!report && <div className="supervision-pending"><ShieldCheck size={16} /><p>整体督导在完整轨迹结束后评分。<br />已有报告会显示在这里。</p></div>}
        </div>
      </aside>
    </div>
  );
};
