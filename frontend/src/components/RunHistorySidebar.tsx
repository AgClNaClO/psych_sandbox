import type { RefObject } from 'react';
import { Check, FlaskConical, History, PanelLeftClose, RotateCcw, Search, X } from 'lucide-react';
import type { CaseSummary, RunSummary, SimulationJobPayload } from '../types';
import { formatScore, normalizeTherapy, statusLabels, statusTone } from '../utils/display';
import { RunCleanup } from './RunCleanup';
import { SimulationConfig } from './SimulationConfig';

interface RunHistorySidebarProps {
  cases: CaseSummary[];
  runs: RunSummary[];
  matchingRuns: RunSummary[];
  caseTitles: Map<string, string>;
  selectedRunId: string | null;
  historyQuery: string;
  sidebarCollapsed: boolean;
  ready: boolean;
  simulationBusy: boolean;
  loading: boolean;
  errorMsg: string | null;
  collapseButtonRef: RefObject<HTMLButtonElement | null>;
  onCasesLoaded: (cases: CaseSummary[]) => void;
  onStartSimulation: (payload: SimulationJobPayload) => void;
  onHistoryQueryChange: (query: string) => void;
  onSelectRun: (runId: string) => void;
  onDeletedRuns: (runIds: string[]) => void;
  onRefresh: () => void;
  onCollapse: () => void;
  onCloseMobile: () => void;
}

export function RunHistorySidebar({
  cases,
  runs,
  matchingRuns,
  caseTitles,
  selectedRunId,
  historyQuery,
  sidebarCollapsed,
  ready,
  simulationBusy,
  loading,
  errorMsg,
  collapseButtonRef,
  onCasesLoaded,
  onStartSimulation,
  onHistoryQueryChange,
  onSelectRun,
  onDeletedRuns,
  onRefresh,
  onCollapse,
  onCloseMobile,
}: RunHistorySidebarProps) {
  return (
    <aside id="simulation-config" className="column-left sim-sidebar" aria-label="实验配置与历史记录">
      <div className="sim-panel-heading">
        <span className="panel-heading-icon">
          <FlaskConical size={18} aria-hidden="true" />
        </span>
        <div>
          <h2>实验配置</h2>
          <p>新建自动仿真</p>
        </div>
        <button
          ref={collapseButtonRef}
          type="button"
          className="icon-button sidebar-collapse"
          aria-label="折叠左侧栏"
          title="折叠配置与历史记录"
          aria-controls="simulation-config"
          aria-expanded={!sidebarCollapsed}
          onClick={onCollapse}
        >
          <PanelLeftClose size={17} aria-hidden="true" />
        </button>
        <button
          type="button"
          className="icon-button config-close"
          aria-label="关闭实验配置"
          onClick={onCloseMobile}
        >
          <X size={17} aria-hidden="true" />
        </button>
      </div>
      <div className="column-body sim-sidebar-body">
        <SimulationConfig
          cases={cases}
          onCasesLoaded={onCasesLoaded}
          onStart={onStartSimulation}
          ready={ready}
          simulationBusy={simulationBusy}
          loading={loading}
          error={errorMsg}
        />

        <section className="sim-history" aria-label="历史运行记录">
          <div className="section-label">
            <History size={15} aria-hidden="true" />
            <h3>历史运行</h3>
            <span className="count-badge">{runs.length}</span>
            <RunCleanup statusLabels={statusLabels} onDeleted={onDeletedRuns} />
            <button
              type="button"
              className="icon-button"
              onClick={onRefresh}
              aria-label="刷新运行记录"
              title="刷新运行记录"
            >
              <RotateCcw size={14} aria-hidden="true" />
            </button>
          </div>
          {runs.length > 1 && (
            <label className="search-field">
              <Search size={14} aria-hidden="true" />
              <input
                type="search"
                aria-label="筛选历史运行"
                placeholder="搜索案例、编号或状态"
                value={historyQuery}
                onChange={(event) => onHistoryQueryChange(event.target.value)}
              />
            </label>
          )}
          <div className="sim-run-list">
            {!!runs.length && !matchingRuns.length && (
              <p className="sidebar-empty">没有匹配的运行。</p>
            )}
            {runs.length === 0 && (
              <p className="sidebar-empty">暂无运行记录，启动实验后会显示在这里。</p>
            )}
            {matchingRuns.map((run) => (
              <button
                key={run.run_id}
                type="button"
                className={`sim-run-card ${selectedRunId === run.run_id ? 'selected' : ''}`}
                aria-pressed={selectedRunId === run.run_id}
                onClick={() => onSelectRun(run.run_id)}
              >
                <div className="run-card-title">
                  <strong>{caseTitles.get(run.case_id) ?? run.case_id}</strong>
                  <span className={`tag tag-${statusTone(run.status)}`}>
                    {statusLabels[run.status] ?? run.status}
                  </span>
                </div>
                <div className="run-card-meta">
                  <span>{normalizeTherapy(run.therapy).toUpperCase()}</span>
                  <span>{run.completed_sessions} 场会谈</span>
                  {run.holistic_score != null && <span>督导 {formatScore(run.holistic_score)}</span>}
                </div>
                <div className="run-card-id">
                  {run.run_id}
                  {selectedRunId === run.run_id && <Check size={13} aria-hidden="true" />}
                </div>
              </button>
            ))}
          </div>
        </section>
      </div>
    </aside>
  );
}
