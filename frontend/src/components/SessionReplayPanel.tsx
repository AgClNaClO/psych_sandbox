import { useEffect, useRef } from 'react';
import {
  Brain,
  ChevronRight,
  FileText,
  MessageSquare,
  PanelRightOpen,
  RotateCcw,
  Settings2,
  Square,
  XCircle,
} from 'lucide-react';
import type {
  CaseSummary,
  JobItem,
  ProjectedSession,
  RunDetail,
  RunSummary,
  SimulationJobPayload,
  SimulationProgress as SimulationProgressData,
} from '../types';
import { normalizeTherapy, statusLabels, statusTone } from '../utils/display';
import { getReplayMessages } from '../utils/replay';
import { SimulationProgress } from './SimulationProgress';

interface SessionReplayPanelProps {
  selectedRunId: string | null;
  runCase: CaseSummary | undefined;
  runSummary: RunSummary | undefined;
  displayedRun: RunDetail | null;
  trackedJob: JobItem | undefined;
  jobs: JobItem[];
  caseTitles: Map<string, string>;
  progress: SimulationProgressData | null;
  connected: boolean;
  ready: boolean;
  loading: boolean;
  simulationBusy: boolean;
  jobRunning: boolean;
  busyAction: boolean;
  status: string;
  showResume: boolean;
  resumePayload: SimulationJobPayload | null;
  currentSession: ProjectedSession | undefined;
  selectedSessionIdx: number;
  selectedTurnIdx: number | null;
  syncError: string;
  errorMsg: string | null;
  emptyTitle: string;
  emptyMessage: string;
  configOpen: boolean;
  inspectorOpen: boolean;
  onOpenConfig: () => void;
  onToggleInspector: () => void;
  onSelectSession: (sessionIndex: number) => void;
  onSelectTurn: (sessionIndex: number, turnIndex: number) => void;
  onSelectJob: (jobId: string | null) => void;
  onResume: (payload: SimulationJobPayload | null) => void;
  onControl: (action: 'stop' | 'cancel') => void;
  onRetrySync: () => void;
}

export function SessionReplayPanel({
  selectedRunId,
  runCase,
  runSummary,
  displayedRun,
  trackedJob,
  jobs,
  caseTitles,
  progress,
  connected,
  ready,
  loading,
  simulationBusy,
  jobRunning,
  busyAction,
  status,
  showResume,
  resumePayload,
  currentSession,
  selectedSessionIdx,
  selectedTurnIdx,
  syncError,
  errorMsg,
  emptyTitle,
  emptyMessage,
  configOpen,
  inspectorOpen,
  onOpenConfig,
  onToggleInspector,
  onSelectSession,
  onSelectTurn,
  onSelectJob,
  onResume,
  onControl,
  onRetrySync,
}: SessionReplayPanelProps) {
  const sessionTabsRef = useRef<HTMLDivElement>(null);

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

  return (
    <section className="column-center sim-main" aria-label="运行现场与会谈回放">
      <header className="replay-heading">
        <div className="replay-heading-title">
          <div className="replay-title-row">
            <h1>{runCase?.title ?? (selectedRunId ? '仿真会谈' : '自动实验台')}</h1>
            {status && (
              <span className={`tag tag-${statusTone(status)}`}>
                {statusLabels[status] ?? status}
              </span>
            )}
          </div>
          {selectedRunId && (
            <p className="replay-run-id">
              {selectedRunId}
              <span>·</span>
              {normalizeTherapy(displayedRun?.therapy ?? runSummary?.therapy).toUpperCase()}
            </p>
          )}
        </div>
        <div className="replay-actions">
          <button
            type="button"
            className="btn btn-secondary config-toggle"
            aria-controls="simulation-config"
            aria-expanded={configOpen}
            onClick={onOpenConfig}
          >
            <Settings2 size={14} aria-hidden="true" />
            实验配置
          </button>
          {showResume && (
            <button
              type="button"
              className="btn btn-secondary resume-simulation"
              onClick={() => onResume(resumePayload)}
              disabled={!ready || loading || simulationBusy || !resumePayload}
              title="从最后已提交的会谈边界恢复，沿用原实验配置"
            >
              <RotateCcw size={13} aria-hidden="true" />
              从会谈边界续跑
            </button>
          )}
          {jobRunning && (
            <>
              <button
                type="button"
                className="btn btn-secondary"
                onClick={() => onControl('stop')}
                disabled={busyAction || trackedJob?.stop_requested || trackedJob?.cancel_requested}
                title="在下一会谈开始前停止"
              >
                <Square size={13} aria-hidden="true" />
                边界停止
              </button>
              <button
                type="button"
                className="btn btn-quiet-danger"
                onClick={() => onControl('cancel')}
                disabled={busyAction || trackedJob?.cancel_requested}
              >
                <XCircle size={14} aria-hidden="true" />
                取消任务
              </button>
            </>
          )}
          {!jobRunning && displayedRun && runSummary?.has_html_report && (
            <a
              href={`/api/runs/${encodeURIComponent(displayedRun.run_id)}/report`}
              target="_blank"
              rel="noreferrer"
              className="btn btn-secondary report-link"
            >
              <FileText size={14} aria-hidden="true" />
              查看报告
            </a>
          )}
          <button
            type="button"
            className="btn btn-secondary inspector-toggle"
            aria-controls="simulation-inspector"
            aria-expanded={inspectorOpen}
            onClick={onToggleInspector}
          >
            <PanelRightOpen size={14} aria-hidden="true" />
            分析与督导
          </button>
        </div>
        {showResume && displayedRun && (
          <p className="resume-caption" role="status">
            {resumePayload
              ? `已提交 ${displayedRun.sessions.length}/${resumePayload.session_count} 场；${
                  displayedRun.sessions.length < (resumePayload.session_count ?? 0)
                    ? `从第 ${displayedRun.sessions.length + 1} 场恢复`
                    : '重试会后评估'
                }，沿用原实验配置。`
              : '原运行目录或恢复信息不完整，或疗程已关闭，无法从会谈边界续跑。'}
          </p>
        )}
      </header>

      {(syncError || errorMsg) && (
        <div className="sim-error sync-error" role="alert">
          <span>{errorMsg || syncError}</span>
          <button type="button" className="btn btn-secondary" onClick={onRetrySync}>
            重新同步
          </button>
        </div>
      )}

      {displayedRun && displayedRun.sessions.length > 0 && (
        <div className="session-navigation">
          <div ref={sessionTabsRef} className="session-tabs" role="group" aria-label="选择会谈">
            {displayedRun.sessions.map((session) => (
              <button
                key={session.session_index}
                type="button"
                className={`session-tab ${currentSession?.session_index === session.session_index ? 'active' : ''}`}
                aria-pressed={currentSession?.session_index === session.session_index}
                onClick={() => onSelectSession(session.session_index)}
              >
                第 {session.session_index} 场
              </button>
            ))}
          </div>
          <span className="session-total">共 {displayedRun.sessions.length} 场</span>
        </div>
      )}

      {(trackedJob || displayedRun) && (
        <SimulationProgress
          job={trackedJob}
          run={displayedRun}
          progress={progress}
          connected={connected}
          experiments={jobs.map((job, index) => ({
            id: job.job_id,
            label: `${caseTitles.get(String(job.payload.case_id ?? '')) ?? '仿真实验'} · ${
              statusLabels[job.status] ?? job.status
            } · ${index + 1}`,
          }))}
          onSelect={onSelectJob}
        />
      )}

      <div className="column-body sim-transcript" key={`${selectedRunId}-${selectedSessionIdx}`}>
        {currentSession ? (
          <>
            <div className="transcript-caption">
              <span>
                第 {currentSession.session_index} 场会谈<span className="caption-dot">·</span>
                {currentSession.turns.length} 轮对话
              </span>
              {currentSession.winner_index != null && (
                <span>RFT 选中候选 {currentSession.winner_index}</span>
              )}
            </div>
            <div className="messages-timeline replay-timeline">
              {currentSession.turns.map((turn) => (
                <article
                  key={turn.turn_index}
                  className={`replay-turn ${selectedTurnIdx === turn.turn_index ? 'selected' : ''}`}
                >
                  <button
                    type="button"
                    className="turn-selector"
                    aria-label={`查看轮次 ${turn.turn_index} 的决策依据`}
                    aria-pressed={selectedTurnIdx === turn.turn_index}
                    onClick={() => {
                      onSelectTurn(currentSession.session_index, turn.turn_index);
                      window.requestAnimationFrame(() =>
                        document.querySelector('.turn-insight')?.scrollIntoView({ block: 'nearest' }),
                      );
                    }}
                  >
                    <span>轮次 {String(turn.turn_index).padStart(2, '0')}</span>
                    <span>
                      {selectedTurnIdx === turn.turn_index ? '正在查看决策' : '查看决策'}
                      <ChevronRight size={12} aria-hidden="true" />
                    </span>
                  </button>
                  {getReplayMessages(turn).map((message) => (
                    <div key={message.role} className={`replay-message ${message.role}`}>
                      <div className="speaker-avatar" aria-hidden="true">
                        {message.role === 'counselor' ? '咨' : '访'}
                      </div>
                      <div className="replay-message-content">
                        <div className="message-sender-label">
                          <strong>{message.role === 'counselor' ? '咨询师' : '来访者'}</strong>
                          {message.role === 'counselor' && !!turn.chosen_skills?.length && (
                            <span
                              className="message-skill-count"
                              title={turn.chosen_skills.join('、')}
                            >
                              <Brain size={11} aria-hidden="true" />
                              {turn.chosen_skills.length} 项技能
                            </span>
                          )}
                        </div>
                        <div className={`message-bubble ${message.role}`}>{message.content}</div>
                      </div>
                    </div>
                  ))}
                </article>
              ))}
            </div>
            {currentSession.turns.length === 0 && (
              <p className="sidebar-empty">本场会谈暂无已提交的对话。</p>
            )}
            {currentSession.turns.length > 0 && (
              <div className="transcript-end">
                <span />
                本场会谈记录结束
                <span />
              </div>
            )}
          </>
        ) : (
          <div className="simulation-empty">
            <div className="empty-state-icon">
              <MessageSquare size={28} strokeWidth={1.5} aria-hidden="true" />
            </div>
            <h2>{emptyTitle}</h2>
            <p>{emptyMessage}</p>
            {!jobRunning && (
              <button type="button" className="btn btn-primary config-toggle" onClick={onOpenConfig}>
                <Settings2 size={14} aria-hidden="true" />
                配置实验
              </button>
            )}
          </div>
        )}
      </div>
    </section>
  );
}
