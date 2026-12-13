import { useCallback, useEffect, useEffectEvent, useRef, useState } from 'react';
import { api, ApiError, subscribeSSE } from '../services/api';
import type { JobItem, RunDetail, RunSummary, SimulationProgress } from '../types';
import { newerProgress } from '../utils/progress';
import { inProgress, jobRunId, resolveSelection, type Selection } from '../utils/simulation';

function savedSelection(): Selection | null {
  try {
    const job = localStorage.getItem('simulationJobId');
    const run = localStorage.getItem('simulationRunId');
    if (job) return { kind: 'job', id: job };
    if (run) return { kind: 'run', id: run };
  } catch { /* Storage may be disabled. */ }
  return null;
}

export function useSimulationRuns() {
  const [history, setRuns] = useState<RunSummary[] | null>(null);
  const runs = history ?? [];
  const [jobs, setJobs] = useState<JobItem[]>([]);
  const [selection, setSelection] = useState(savedSelection);
  const [detail, setDetail] = useState<RunDetail | null>(null);
  const [live, setLive] = useState<{ id: string; progress: SimulationProgress } | null>(null);
  const [connectedJob, setConnectedJob] = useState('');
  const [errors, setErrors] = useState({ jobs: '', runs: '' });
  const [detailError, setDetailError] = useState<{ id: string; message: string } | null>(null);
  const [revision, setRevision] = useState(0);
  const [ready, setReady] = useState(false);
  const [busyAction, setBusyAction] = useState(false);
  const jobRequest = useRef(0);
  const { job, runId } = resolveSelection(selection, jobs, history);
  const progress = newerProgress(job?.progress, live?.id === job?.job_id ? live?.progress : null);
  const running = !!job && inProgress(job);
  const activeId = running ? job.job_id : null;
  const committed = progress && job && progress.attempt >= job.attempt ? progress.sessions_completed : 0;

  function select(next: Selection | null) {
    setSelection(next);
    try {
      localStorage.removeItem('simulationJobId');
      localStorage.removeItem('simulationRunId');
      if (next) localStorage.setItem(next.kind === 'job' ? 'simulationJobId' : 'simulationRunId', next.id);
    } catch { /* In-memory selection still works. */ }
  }

  // Include a restored job older than the latest page. A slow poll must not
  // replace a newly submitted job or a more recent terminal notification.
  const refreshJobs = useCallback(async () => {
    const seq = ++jobRequest.current;
    try {
      const data = (await api.getJobs('long')).filter(item => item.kind === 'simulation');
      const saved = savedSelection();
      if (saved?.kind === 'job' && !data.some(item => item.job_id === saved.id)) {
        try {
          const restored = await api.getJob(saved.id);
          if (restored.kind === 'simulation') data.push(restored);
        } catch (error) {
          if (!(error instanceof ApiError && error.status === 404)) throw error;
        }
      }
      if (seq !== jobRequest.current) return;
      setJobs(data);
      setReady(true);
      setErrors(prev => prev.jobs ? { ...prev, jobs: '' } : prev);
    } catch (error) {
      if (seq === jobRequest.current) {
        setErrors(prev => ({ ...prev, jobs: (error as Error).message }));
      }
    }
  }, []);

  const invalidatePoll = useCallback(() => { jobRequest.current++; }, []);
  useEffect(() => {
    let disposed = false;
    let timer: number;
    const poll = async () => {
      window.clearTimeout(timer);
      await refreshJobs();
      if (!disposed) timer = window.setTimeout(poll, document.hidden ? 30000 : 5000);
    };
    const wake = () => { if (!document.hidden) void poll(); };
    void poll();
    document.addEventListener('visibilitychange', wake);
    return () => {
      disposed = true;
      invalidatePoll();
      window.clearTimeout(timer);
      document.removeEventListener('visibilitychange', wake);
    };
  }, [refreshJobs, invalidatePoll]);

  // Heartbeat timestamps and individual turn ticks never invalidate a replay.
  const historyKey = jobs.map(item =>
    [jobRunId(item), item.status, item.progress?.sessions_completed].join('/')
  ).join(',');
  useEffect(() => {
    if (!ready && !errors.jobs) return;
    const controller = new AbortController();
    api.getRuns(controller.signal).then(data => {
      if (controller.signal.aborted) return;
      setRuns(data);
      setErrors(prev => prev.runs ? { ...prev, runs: '' } : prev);
    }).catch(error => {
      if (!controller.signal.aborted) setErrors(prev => ({ ...prev, runs: error.message }));
    });
    return () => controller.abort();
  }, [ready, errors.jobs, historyKey, revision]);

  useEffect(() => {
    if (!runId) return;
    const controller = new AbortController();
    api.getRunDetail(runId, controller.signal).then(data => {
      if (!controller.signal.aborted) { setDetail(data); setDetailError(null); }
    }).catch(error => {
      if (!controller.signal.aborted) setDetailError({ id: runId, message: error.message });
    });
    return () => controller.abort();
  }, [runId, committed, job?.status, job?.attempt, revision]);

  // The cursor and the persisted snapshot came from the same DB query.
  // Only read the cursor when opening the stream, never reconnect on a tick.
  const cursor = useEffectEvent(() => job?.event_seq ?? 0);
  useEffect(() => {
    if (!activeId) return;
    let disposed = false;
    const unsubscribe = subscribeSSE('job:' + activeId, event => {
      if (disposed) return;
      const payload = typeof event.payload === 'object' && event.payload !== null
        ? (event.payload as { progress?: SimulationProgress })
        : null;
      if (event.type === 'simulation_status' && payload?.progress) {
        setLive(prev => ({ id: activeId, progress: newerProgress(
          prev?.id === activeId ? prev.progress : null, payload.progress!,
        )! }));
      } else if (event.type !== 'simulation_progress') {
        void refreshJobs();
      }
    }, () => { if (!disposed) setConnectedJob(''); },
    () => { if (!disposed) setConnectedJob(activeId); }, cursor());
    return () => { disposed = true; unsubscribe(); setConnectedJob(''); };
  }, [activeId, refreshJobs]);

  function addJob(created: JobItem) {
    invalidatePoll();
    setJobs(prev => [created, ...prev.filter(item => item.job_id !== created.job_id)]);
    select({ kind: 'job', id: created.job_id });
  }

  function removeRuns(ids: string[]) {
    invalidatePoll();
    setRuns(prev => prev?.filter(run => !ids.includes(run.run_id)) ?? null);
    setJobs(prev => prev.filter(item => !ids.includes(jobRunId(item) ?? '')));
    if (runId && ids.includes(runId)) select(null);
    setRevision(value => value + 1);
  }

  async function requestAction(action: 'stop' | 'cancel') {
    if (!activeId || busyAction) return;
    setBusyAction(true);
    try {
      await (action === 'stop' ? api.stopJob(activeId) : api.cancelJob(activeId));
    } finally {
      await refreshJobs();
      setBusyAction(false);
    }
  }

  function refresh() {
    setRevision(value => value + 1);
    void refreshJobs();
  }

  return {
    jobs, runs, job, runId, detail: detail?.run_id === runId ? detail : null,
    progress, connected: !!activeId && connectedJob === activeId,
    ready: ready && !errors.jobs, error: (detailError?.id === runId && detailError.message) || errors.runs || errors.jobs,
    select, running, busyAction, requestAction, refresh, addJob, removeRuns,
  };
}
