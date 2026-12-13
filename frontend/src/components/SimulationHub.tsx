import React, { useEffect, useMemo, useRef, useState } from 'react';
import { PanelLeftOpen } from 'lucide-react';
import { api } from '../services/api';
import { useSimulationRuns } from '../hooks/useSimulationRuns';
import type { CaseSummary, SimulationJobPayload } from '../types';
import { normalizeTherapy, statusLabels } from '../utils/display';
import { currentStatus } from '../utils/progress';
import { getSessionResumePayload, inProgress } from '../utils/simulation';
import { ConfirmDialog } from './ConfirmDialog';
import { RunHistorySidebar } from './RunHistorySidebar';
import { RunInspectorPanel } from './RunInspectorPanel';
import { SessionReplayPanel } from './SessionReplayPanel';
import './SimulationHub.css';

interface SimulationHubProps {
  requestedRunId?: string | null;
  onRequestedRunHandled?: () => void;
}

export const SimulationHub: React.FC<SimulationHubProps> = ({
  requestedRunId,
  onRequestedRunHandled,
}) => {
  const [cases, setCases] = useState<CaseSummary[]>([]);
  const {
    runs,
    jobs,
    job: trackedJob,
    runId: selectedRunId,
    detail: displayedRun,
    progress,
    connected,
    ready,
    error: syncError,
    running: jobRunning,
    busyAction,
    requestAction,
    addJob,
    removeRuns,
    refresh,
    select,
  } = useSimulationRuns();

  const [historyQuery, setHistoryQuery] = useState('');
  const [cursor, setCursor] = useState<{ runId: string | null; session: number; turn: number | null }>();
  const selectedSessionIdx = cursor?.runId === selectedRunId ? cursor.session : 1;
  const selectedTurnIdx = cursor?.runId === selectedRunId ? cursor.turn : null;

  const [inspectorOpen, setInspectorOpen] = useState(false);
  const [configOpen, setConfigOpen] = useState(false);
  const [sidebarCollapsed, setSidebarCollapsed] = useState(false);
  const [confirmCancelOpen, setConfirmCancelOpen] = useState(false);
  const sidebarExpandRef = useRef<HTMLButtonElement>(null);
  const sidebarCollapseRef = useRef<HTMLButtonElement>(null);

  const [loading, setLoading] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const simulationBusy = jobs.some(inProgress);

  const [handledJumpRunId, setHandledJumpRunId] = useState<string | null>(null);

  // 响应从评测总览跨页签直达的运行跳转请求（渲染期同步局部 UI 态，避免 effect 级联重绘）
  if (requestedRunId && requestedRunId !== handledJumpRunId) {
    setHandledJumpRunId(requestedRunId);
    setErrorMsg(null);
    setInspectorOpen(false);
    setConfigOpen(false);
  }

  useEffect(() => {
    if (!requestedRunId) return;
    select({ kind: 'run', id: requestedRunId });
    onRequestedRunHandled?.();
  }, [requestedRunId, select, onRequestedRunHandled]);

  // 视口宽度回到宽屏时清理残留的移动端抽屉态
  useEffect(() => {
    const mqInspector = window.matchMedia('(min-width: 1181px)');
    const mqSidebar = window.matchMedia('(min-width: 821px)');
    const onInspectorChange = (e: MediaQueryListEvent) => {
      if (e.matches) setInspectorOpen(false);
    };
    const onSidebarChange = (e: MediaQueryListEvent) => {
      if (e.matches) setConfigOpen(false);
    };
    mqInspector.addEventListener('change', onInspectorChange);
    mqSidebar.addEventListener('change', onSidebarChange);
    return () => {
      mqInspector.removeEventListener('change', onInspectorChange);
      mqSidebar.removeEventListener('change', onSidebarChange);
    };
  }, []);

  useEffect(() => {
    const closePanels = (event: KeyboardEvent) => {
      if (event.key === 'Escape' && !document.querySelector('dialog[open]')) {
        setInspectorOpen(false);
        setConfigOpen(false);
      }
    };
    window.addEventListener('keydown', closePanels);
    return () => window.removeEventListener('keydown', closePanels);
  }, []);

  const caseTitles = useMemo(() => new Map(cases.map((item) => [item.case_id, item.title])), [cases]);
  const query = runs.length > 1 ? historyQuery.trim().toLowerCase() : '';
  const matchingRuns = runs.filter((run) =>
    [
      run.case_id,
      run.run_id,
      normalizeTherapy(run.therapy),
      statusLabels[run.status],
      caseTitles.get(run.case_id),
    ]
      .join(' ')
      .toLowerCase()
      .includes(query),
  );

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

  async function executeControl(action: 'stop' | 'cancel') {
    setErrorMsg(null);
    try {
      await requestAction(action);
    } catch (error) {
      setErrorMsg((error as Error).message);
    }
  }

  function control(action: 'stop' | 'cancel') {
    if (action === 'cancel') {
      setConfirmCancelOpen(true);
      return;
    }
    void executeControl('stop');
  }

  const currentSession =
    displayedRun?.sessions.find((s) => s.session_index === selectedSessionIdx) ??
    displayedRun?.sessions[0];
  const currentTurn = currentSession?.turns.find((t) => t.turn_index === selectedTurnIdx);

  const runSummary = runs.find((run) => run.run_id === selectedRunId);
  const status = currentStatus(trackedJob, displayedRun ?? runSummary);
  const showResume = !!(!jobRunning && displayedRun && ['stopped', 'failed'].includes(displayedRun.status));
  const resumePayload = displayedRun ? getSessionResumePayload(displayedRun) : null;
  const runCase = cases.find(
    (item) => item.case_id === (displayedRun?.case_id ?? runSummary?.case_id ?? trackedJob?.payload.case_id),
  );
  const report = (jobRunning ? null : displayedRun?.holistic_report) as
    | (NonNullable<typeof displayedRun>['holistic_report'] & { holistic_score?: number; client_score?: number })
    | null
    | undefined;

  const emptyTitle = syncError
    ? '运行记录同步失败'
    : displayedRun || trackedJob
      ? jobRunning
        ? '等待会谈提交'
        : '暂无已提交的会谈'
      : selectedRunId || !ready
        ? '正在加载会谈记录'
        : '从一次会谈开始';
  const emptyMessage = syncError
    ? '请检查工作台服务，然后重新同步。'
    : displayedRun || trackedJob
      ? jobRunning
        ? '每场会谈完成并保存后，可在这里回放。'
        : '本次运行没有可回放的对话。'
      : selectedRunId || !ready
        ? '正在读取已保存的轨迹与分析结果。'
        : '选择来访者案例并启动实验，或从历史运行中查看会谈。';

  const scales: { label: string; score: number; role: string }[] = [];
  for (const [group, role] of [
    [report?.counselor_specific, 'counselor'],
    [report?.counselor_shared, 'shared'],
    [report?.client_specific, 'client'],
  ] as const) {
    for (const item of group ?? []) {
      if (
        item?.name &&
        typeof item.score === 'number' &&
        (role !== 'shared' || ['wai', 'htais', 'rro'].includes(item.name))
      ) {
        scales.push({ label: item.name.toUpperCase(), score: item.score, role });
      }
    }
  }

  return (
    <>
      <div
        className={`three-column-container simulation-workspace ${inspectorOpen ? 'inspector-open' : ''} ${
          configOpen ? 'config-open' : ''
        } ${sidebarCollapsed ? 'config-collapsed' : ''}`}
      >
        {(inspectorOpen || configOpen) && (
          <button
            type="button"
            className="workspace-scrim"
            aria-label="关闭侧栏"
            onClick={() => {
              setInspectorOpen(false);
              setConfigOpen(false);
            }}
          />
        )}

        <button
          ref={sidebarExpandRef}
          type="button"
          className="sidebar-expand"
          aria-label="展开左侧栏"
          title="展开配置与历史记录"
          aria-controls="simulation-config"
          aria-expanded={!sidebarCollapsed}
          onClick={() => {
            setSidebarCollapsed(false);
            window.requestAnimationFrame(() =>
              sidebarCollapseRef.current?.focus({ preventScroll: true }),
            );
          }}
        >
          <PanelLeftOpen size={16} aria-hidden="true" />
        </button>

        <RunHistorySidebar
          cases={cases}
          runs={runs}
          matchingRuns={matchingRuns}
          caseTitles={caseTitles}
          selectedRunId={selectedRunId}
          historyQuery={historyQuery}
          sidebarCollapsed={sidebarCollapsed}
          ready={ready}
          simulationBusy={simulationBusy}
          loading={loading}
          errorMsg={errorMsg}
          collapseButtonRef={sidebarCollapseRef}
          onCasesLoaded={setCases}
          onStartSimulation={(payload) => void handleStartSimulation(payload)}
          onHistoryQueryChange={setHistoryQuery}
          onSelectRun={(runId) => {
            setErrorMsg(null);
            setInspectorOpen(false);
            select({ kind: 'run', id: runId });
            setConfigOpen(false);
          }}
          onDeletedRuns={removeRuns}
          onRefresh={refresh}
          onCollapse={() => {
            setSidebarCollapsed(true);
            setConfigOpen(false);
            window.requestAnimationFrame(() =>
              sidebarExpandRef.current?.focus({ preventScroll: true }),
            );
          }}
          onCloseMobile={() => setConfigOpen(false)}
        />

        <SessionReplayPanel
          selectedRunId={selectedRunId}
          runCase={runCase}
          runSummary={runSummary}
          displayedRun={displayedRun}
          trackedJob={trackedJob}
          jobs={jobs}
          caseTitles={caseTitles}
          progress={progress}
          connected={connected}
          ready={ready}
          loading={loading}
          simulationBusy={simulationBusy}
          jobRunning={jobRunning}
          busyAction={busyAction}
          status={status ?? ''}
          showResume={showResume}
          resumePayload={resumePayload}
          currentSession={currentSession}
          selectedSessionIdx={selectedSessionIdx}
          selectedTurnIdx={selectedTurnIdx}
          syncError={syncError}
          errorMsg={errorMsg}
          emptyTitle={emptyTitle}
          emptyMessage={emptyMessage}
          configOpen={configOpen}
          inspectorOpen={inspectorOpen}
          onOpenConfig={() => {
            setConfigOpen(true);
            setInspectorOpen(false);
          }}
          onToggleInspector={() => {
            setInspectorOpen((prev) => !prev);
            setConfigOpen(false);
          }}
          onSelectSession={(sessionIndex) =>
            setCursor({ runId: selectedRunId, session: sessionIndex, turn: null })
          }
          onSelectTurn={(sessionIndex, turnIndex) => {
            setCursor({ runId: selectedRunId, session: sessionIndex, turn: turnIndex });
            setInspectorOpen(true);
          }}
          onSelectJob={(id) => select(id ? { kind: 'job', id } : null)}
          onResume={(payload) => void handleStartSimulation(payload)}
          onControl={control}
          onRetrySync={() => {
            setErrorMsg(null);
            refresh();
          }}
        />

        <RunInspectorPanel
          selectedRunId={selectedRunId}
          currentSession={currentSession}
          currentTurn={currentTurn}
          report={report}
          scales={scales}
          onCloseMobile={() => setInspectorOpen(false)}
        />
      </div>

      <ConfirmDialog
        open={confirmCancelOpen}
        title="确认取消当前仿真任务"
        message="取消任务将立即中断后台推理，当前尚未提交的会谈进度将丢失且不会生成完整报告。"
        confirmLabel="取消任务"
        danger
        busy={busyAction}
        onCancel={() => setConfirmCancelOpen(false)}
        onConfirm={async () => {
          setConfirmCancelOpen(false);
          await executeControl('cancel');
        }}
      />
    </>
  );
};
