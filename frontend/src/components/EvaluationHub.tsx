import { useEffect, useState } from 'react';
import {
  ArrowDown,
  ArrowUp,
  ArrowUpDown,
  BarChart2,
  Columns,
  Download,
  ExternalLink,
  FileCheck2,
  RefreshCw,
  Search,
  SlidersHorizontal,
} from 'lucide-react';
import { api } from '../services/api';
import type { ComparisonRow, ExportAudit } from '../types';
import {
  compareRuns,
  sortComparisonRows,
  type ComparisonSortKey,
  type SortDirection,
} from '../utils/comparison';
import { formatScore, formatTime, normalizeTherapy, statusLabels, statusTone, therapyCodes, therapyNames } from '../utils/display';
import { Workspace } from './Workspace';
import './EvaluationHub.css';

const COLUMN_TITLES: Record<ComparisonSortKey, string> = {
  run_id: '运行编号',
  therapy: '流派',
  sessions_completed: '会谈',
  model_supervisor_score: '模型督导分',
  status: '运行状态',
  failure_rate: '失败率',
  created_at: '创建时间',
};

function Audit({ audit }: { audit: ExportAudit }) {
  const split = audit.split_info;
  return (
    <details className="export-audit">
      <summary>
        <b>
          {audit.export_type.toUpperCase()} · {audit.row_count} 行
        </b>
        　{formatTime(audit.created_at)}
      </summary>
      <p>
        训练 {split.train ?? 0}　验证 {split.val ?? 0}　测试 {split.test ?? 0}
      </p>
      <p>
        {(audit.criteria.run_ids as unknown[] | undefined)?.length ?? '全部'} 次仿真
        {audit.criteria.include_interactive && '，含已闭环人工会谈'}
      </p>
      <p>保存位置</p>
      <code>{audit.output_path}</code>
      <p>SHA-256</p>
      <code>{audit.sha256}</code>
      <p>导出编号　{audit.export_id}</p>
    </details>
  );
}

function SortIcon({ active, direction }: { active: boolean; direction: SortDirection }) {
  if (!active) return <ArrowUpDown size={12} aria-hidden="true" className="sort-icon-idle" />;
  return direction === 'asc'
    ? <ArrowUp size={12} aria-hidden="true" />
    : <ArrowDown size={12} aria-hidden="true" />;
}

interface RunTableProps {
  rows: ComparisonRow[];
  sortKey: ComparisonSortKey;
  sortDir: SortDirection;
  showExtended: boolean;
  onSort: (key: ComparisonSortKey) => void;
  onInspectRun?: (runId: string) => void;
}

function RunTable({ rows, sortKey, sortDir, showExtended, onSort, onInspectRun }: RunTableProps) {
  const renderSortableHeader = (key: ComparisonSortKey, label: string) => {
    const active = sortKey === key;
    return (
      <th
        scope="col"
        aria-sort={active ? (sortDir === 'asc' ? 'ascending' : 'descending') : undefined}
      >
        <button type="button" className="sort-header-btn" onClick={() => onSort(key)}>
          <span>{label}</span>
          <SortIcon active={active} direction={sortDir} />
        </button>
      </th>
    );
  };

  return (
    <div className="comparison-table" role="region" aria-label="实验比较明细" tabIndex={0}>
      <table>
        <caption className="sr-only">实验运行多维指标对比，点击列标题可切换升序或降序排序</caption>
        <thead>
          <tr>
            {renderSortableHeader('run_id', '运行编号 / 案例')}
            {renderSortableHeader('therapy', '流派')}
            {renderSortableHeader('sessions_completed', '会谈')}
            {renderSortableHeader('model_supervisor_score', '模型督导分')}
            {renderSortableHeader('status', '运行状态')}
            {showExtended && (
              <>
                <th scope="col">人工反馈分</th>
                <th scope="col">自动仿真分</th>
                <th scope="col">平均延迟</th>
                <th scope="col">成本</th>
              </>
            )}
            <th scope="col">操作</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((row) => (
            <tr key={row.run_id}>
              <td>
                <strong>{row.run_id}</strong>
                <small>{row.case_id}</small>
              </td>
              <td>{normalizeTherapy(row.therapy).toUpperCase()}</td>
              <td>{row.sessions_completed} 场</td>
              <td>
                <strong>{formatScore(row.model_supervisor_score, 3)}</strong>
              </td>
              <td>
                <span className={'tag tag-' + statusTone(row.status)}>
                  {statusLabels[row.status] ?? row.status}
                </span>
              </td>
              {showExtended && (
                <>
                  <td>{formatScore(row.human_feedback_score, 3)}</td>
                  <td>{formatScore(row.auto_sim_score, 3)}</td>
                  <td>{row.latency_sec_avg == null ? '—' : row.latency_sec_avg.toFixed(1) + ' 秒'}</td>
                  <td>{row.cost_estimate_cny == null ? '—' : '¥' + row.cost_estimate_cny.toFixed(2)}</td>
                </>
              )}
              <td>
                {onInspectRun && (
                  <button
                    type="button"
                    className="btn btn-secondary table-action-btn"
                    onClick={() => onInspectRun(row.run_id)}
                  >
                    <ExternalLink size={12} aria-hidden="true" />
                    查看回放
                  </button>
                )}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export function EvaluationHub({ onInspectRun }: { onInspectRun?: (runId: string) => void }) {
  const [rows, setRows] = useState<ComparisonRow[]>([]);
  const [audits, setAudits] = useState<ExportAudit[]>([]);
  const [loading, setLoading] = useState(true);
  const [retry, setRetry] = useState(0);
  const [loadError, setLoadError] = useState('');
  const [therapy, setTherapy] = useState('');
  const [status, setStatus] = useState('');
  const [search, setSearch] = useState('');
  const [sortKey, setSortKey] = useState<ComparisonSortKey>('created_at');
  const [sortDir, setSortDir] = useState<SortDirection>('desc');
  const [showExtended, setShowExtended] = useState(false);
  const [sortAnnouncement, setSortAnnouncement] = useState('');
  const [files, setFiles] = useState({ sft: 'sft_export_v1.jsonl', dpo: 'dpo_pairs_v1.jsonl' });
  const [includeHuman, setIncludeHuman] = useState(false);
  const [exporting, setExporting] = useState('');
  const [exportError, setExportError] = useState('');
  const [lastExport, setLastExport] = useState<ExportAudit | null>(null);

  useEffect(() => {
    let active = true;
    Promise.all([api.getComparisons(), api.getExportAudits()])
      .then(([data, history]) => {
        if (!active) return;
        setRows(data);
        setAudits(history);
        setStatus((prev) => (prev && !data.some((row) => row.status === prev) ? '' : prev));
      })
      .catch((error: Error) => {
        if (active) setLoadError(error.message);
      })
      .finally(() => {
        if (active) setLoading(false);
      });
    return () => {
      active = false;
    };
  }, [retry]);

  function reloadData() {
    setLoading(true);
    setLoadError('');
    setRetry((n) => n + 1);
  }

  const { visible, runIds, n, mean, std, failed } = compareRuns(rows, therapy, status, search);
  const sortedRows = sortComparisonRows(visible, sortKey, sortDir);

  function handleSort(nextKey: ComparisonSortKey) {
    const nextDir: SortDirection =
      sortKey === nextKey ? (sortDir === 'asc' ? 'desc' : 'asc') : nextKey === 'run_id' ? 'asc' : 'desc';
    setSortKey(nextKey);
    setSortDir(nextDir);
    setSortAnnouncement(`已按${COLUMN_TITLES[nextKey]}${nextDir === 'asc' ? '升序' : '降序'}排列`);
  }

  async function exportData(kind: 'sft' | 'dpo') {
    if (exporting || loading || loadError) return;
    setExporting(kind);
    setExportError('');
    setLastExport(null);
    try {
      const scope = { run_ids: runIds, output_filename: files[kind].trim() };
      const audit =
        kind === 'sft'
          ? await api.exportSFT({ ...scope, include_interactive: includeHuman })
          : await api.exportDPO(scope);
      setLastExport(audit);
      setAudits((prev) => [audit, ...prev]);
    } catch (error) {
      setExportError((error as Error).message);
    } finally {
      setExporting('');
    }
  }

  return (
    <Workspace className="evaluation-workspace" labels={['筛选与导出', '实验比较', '导出记录']}>
      <aside className="column-left">
        <div className="column-header">
          <h2>
            <SlidersHorizontal size={16} aria-hidden="true" />
            筛选与导出
          </h2>
        </div>
        <div className="column-body">
          <label className="wb-field">
            咨询流派
            <select value={therapy} onChange={(e) => setTherapy(e.target.value)}>
              <option value="">全部流派</option>
              {Object.entries(therapyCodes).map(([id, code]) => (
                <option key={id} value={id}>
                  {code.toUpperCase()} · {therapyNames[code]}
                </option>
              ))}
            </select>
          </label>
          <label className="wb-field">
            运行状态
            <select value={status} onChange={(e) => setStatus(e.target.value)}>
              <option value="">全部状态</option>
              {[...new Set(rows.map((row) => row.status))].map((id) => (
                <option value={id} key={id}>
                  {statusLabels[id] ?? id}
                </option>
              ))}
            </select>
          </label>
          <label className="search-field">
            <Search size={14} aria-hidden="true" />
            <input
              type="search"
              placeholder="搜索运行编号或案例"
              aria-label="搜索运行编号或案例"
              value={search}
              onChange={(e) => setSearch(e.target.value)}
            />
          </label>
          <div className="export-scope">
            导出范围为当前筛选的 <b>{visible.length}</b> 次仿真。原文未经自动脱敏。
          </div>
          {(['sft', 'dpo'] as const).map((kind) => (
            <form
              className="export-form"
              key={kind}
              onSubmit={(event) => {
                event.preventDefault();
                void exportData(kind);
              }}
            >
              <h3>{kind === 'sft' ? 'SFT 训练集' : 'DPO 偏好对'}</h3>
              <label className="wb-field">
                输出文件名
                <input
                  required
                  value={files[kind]}
                  aria-label={kind.toUpperCase() + ' 文件名'}
                  onChange={(e) => setFiles({ ...files, [kind]: e.target.value })}
                />
              </label>
              {kind === 'sft' ? (
                <label className="check-field">
                  <input
                    type="checkbox"
                    checked={includeHuman}
                    onChange={(e) => setIncludeHuman(e.target.checked)}
                  />
                  另含全部流派已闭环的人工会谈
                </label>
              ) : (
                <p className="help-text">仅配对同一批次中符合安全要求且能对齐的 RFT 候选。</p>
              )}
              <button
                type="submit"
                className="btn btn-secondary"
                disabled={
                  !!exporting ||
                  loading ||
                  !!loadError ||
                  (!runIds.length && !(kind === 'sft' && includeHuman))
                }
              >
                <Download size={15} aria-hidden="true" />
                {exporting === kind ? '正在导出…' : '导出 ' + kind.toUpperCase()}
              </button>
            </form>
          ))}
          {exportError && (
            <div className="sim-error" role="alert">
              {exportError}
            </div>
          )}
          {lastExport && (
            <div className="export-scope" role="status">
              已导出 {lastExport.row_count} 行至 <code>{lastExport.output_path}</code>
            </div>
          )}
        </div>
      </aside>

      <section className="column-center">
        <div className="column-header">
          <h2>
            <BarChart2 size={17} aria-hidden="true" />
            实验比较
          </h2>
          <div className="eval-header-actions">
            <button
              type="button"
              className="btn btn-secondary"
              aria-pressed={showExtended}
              onClick={() => setShowExtended((prev) => !prev)}
            >
              <Columns size={14} aria-hidden="true" />
              {showExtended ? '精简列' : '扩展观测列'}
            </button>
            <button
              type="button"
              className="btn btn-secondary"
              onClick={reloadData}
              disabled={loading || !!exporting}
            >
              <RefreshCw size={14} className={loading ? 'animate-spin' : ''} aria-hidden="true" />
              刷新数据
            </button>
          </div>
        </div>
        <div className="column-body">
          {loadError ? (
            <div role="alert" className="sim-error">
              {loadError}
            </div>
          ) : loading ? (
            <p role="status">正在读取评测数据…</p>
          ) : (
            <>
              <div className="study-stats">
                <div>
                  整体督导均值
                  <strong>{formatScore(mean, 3)}</strong>
                  <small>{n} 次有效评分</small>
                </div>
                <div>
                  样本标准差
                  <strong>{formatScore(std, 3)}</strong>
                  <small>{n < 2 ? '至少需要 2 次评分' : '基于有效评分'}</small>
                </div>
                <div>
                  运行失败率
                  <strong>{visible.length ? ((failed / visible.length) * 100).toFixed(1) + '%' : '—'}</strong>
                  <small>
                    {failed} / {visible.length} 次运行
                  </small>
                </div>
              </div>
              {visible.length ? (
                <>
                  <div className="table-section-head">
                    <h3>
                      运行明细　<span className="count-badge">{visible.length}</span>
                    </h3>
                  </div>
                  <div className="sr-only" role="status">
                    {sortAnnouncement}
                  </div>
                  <RunTable
                    rows={sortedRows}
                    sortKey={sortKey}
                    sortDir={sortDir}
                    showExtended={showExtended}
                    onSort={handleSort}
                    onInspectRun={onInspectRun}
                  />
                  <p className="help-text">
                    “—” 表示尚未采集对应指标；零分按实计入均值统计。点击列标题可排序，开启“扩展观测列”可查看人工反馈、延迟与费用。
                  </p>
                </>
              ) : (
                <div className="wb-empty">
                  <BarChart2 size={28} aria-hidden="true" />
                  {rows.length ? '没有符合筛选条件的实验。' : '暂无实验数据。'}
                  {!!rows.length && (
                    <button
                      type="button"
                      className="btn btn-secondary"
                      onClick={() => {
                        setSearch('');
                        setTherapy('');
                        setStatus('');
                      }}
                    >
                      清除筛选
                    </button>
                  )}
                </div>
              )}
            </>
          )}
        </div>
      </section>

      <aside className="column-right">
        <div className="column-header">
          <h2>
            <FileCheck2 size={17} aria-hidden="true" />
            导出记录
          </h2>
          <span className="count-badge">{audits.length}</span>
        </div>
        <div className="column-body">
          {!audits.length && !loading && !loadError && (
            <p className="help-text">导出后可在这里查看文件位置、样本划分和 SHA-256 校验值。</p>
          )}
          {audits.map((audit) => (
            <Audit key={audit.export_id} audit={audit} />
          ))}
        </div>
      </aside>
    </Workspace>
  );
}
