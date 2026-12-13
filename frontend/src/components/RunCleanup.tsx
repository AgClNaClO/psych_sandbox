import { useRef, useState } from 'react';
import { Trash2 } from 'lucide-react';
import { api } from '../services/api';
import type { RunCleanupItem } from '../types';
import './RunCleanup.css';

interface RunCleanupProps {
  statusLabels: Record<string, string>;
  onDeleted: (runIds: string[]) => void;
}

export function RunCleanup({ statusLabels, onDeleted }: RunCleanupProps) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [runs, setRuns] = useState<RunCleanupItem[]>([]);
  const [selected, setSelected] = useState('');
  const [loading, setLoading] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [error, setError] = useState('');
  const caseKeys = [...new Set(runs.map(run => run.case_id ?? run.run_id))].sort();
  const targets = runs.filter(run => (run.case_id ?? run.run_id) === selected);
  const hasRunningJob = targets.some(run => run.workbench_job_running);

  async function open() {
    setRuns([]);
    setSelected('');
    setError('');
    setLoading(true);
    dialog.current?.showModal();
    try {
      setRuns(await api.getCleanupRuns());
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setLoading(false);
    }
  }

  async function deleteSelected() {
    setError('');
    setDeleting(true);
    const deleted: string[] = [];
    try {
      for (const { run_id } of targets) {
        await api.deleteRun(run_id);
        deleted.push(run_id);
      }
      dialog.current?.close();
    } catch (err) {
      setError((err as Error).message);
    } finally {
      if (deleted.length) {
        setRuns(previous => previous.filter(run => !deleted.includes(run.run_id)));
        onDeleted(deleted);
      }
      setDeleting(false);
    }
  }

  return <>
    <button type="button" className="btn btn-quiet-danger history-cleanup" onClick={open} disabled={loading}>
      <Trash2 size={13} />清理案例
    </button>
    <dialog ref={dialog} className="run-cleanup-dialog" aria-labelledby="run-cleanup-title"
      onCancel={(event) => { if (loading || deleting) event.preventDefault(); }}>
      <h2 id="run-cleanup-title">清理案例运行</h2>
      {loading ? <p role="status">正在读取运行记录…</p> : caseKeys.length > 0
        ? <label>案例<select value={selected} onChange={event => setSelected(event.target.value)} disabled={deleting}>
          <option value="">选择案例</option>
          {caseKeys.map(key => <option key={key} value={key}>{key}</option>)}
        </select></label>
        : !error && <p>没有可清理的仿真运行。</p>}
      {targets.length > 0 && <>
        <ul className="run-cleanup-list">
          {targets.map(run => <li key={run.run_id}>
            <code>{run.run_id}</code>
            <span>{run.workbench_job_running ? '任务运行中' : statusLabels[run.status ?? ''] ?? run.status ?? '状态未知'}</span>
          </li>)}
        </ul>
        <p>删除后无法恢复。以上运行的报告、轨迹、任务和事件记录将一并清理。</p>
        {hasRunningJob && <p role="status">请先停止正在执行的任务，再重新打开清理窗口。</p>}
      </>}
      {error && <p className="sim-error" role="alert">{error}</p>}
      <div className="run-cleanup-actions">
        <button type="button" className="btn btn-secondary" disabled={loading || deleting}
          onClick={() => dialog.current?.close()}>取消</button>
        <button type="button" className="btn btn-danger" disabled={!targets.length || hasRunningJob || deleting}
          onClick={deleteSelected}>{deleting ? '正在删除…' : `永久删除${targets.length ? ` ${targets.length} 次运行` : ''}`}</button>
      </div>
    </dialog>
  </>;
}
