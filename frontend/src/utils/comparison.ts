import { normalizeTherapy } from './display.ts';
import type { ComparisonRow } from '../types.ts';

export type ComparisonSortKey =
  | 'run_id'
  | 'therapy'
  | 'sessions_completed'
  | 'model_supervisor_score'
  | 'status'
  | 'failure_rate'
  | 'created_at';

export type SortDirection = 'asc' | 'desc';

export function compareRuns(rows: ComparisonRow[], therapy: string, status: string, search: string) {
  const query = search.trim().toLowerCase();
  const code = normalizeTherapy(therapy);
  const visible = rows.filter(
    (row) =>
      (!code || normalizeTherapy(row.therapy) === code) &&
      (!status || row.status === status) &&
      [row.run_id, row.case_id].some((value) => value.toLowerCase().includes(query)),
  );
  const scores = visible
    .map((row) => row.model_supervisor_score)
    .filter((value): value is number => typeof value === 'number' && Number.isFinite(value));
  const n = scores.length;
  const mean = n ? scores.reduce((sum, value) => sum + value, 0) / n : null;
  const std =
    mean !== null && n > 1
      ? Math.sqrt(scores.reduce((sum, v) => sum + (v - mean) ** 2, 0) / (n - 1))
      : null;
  const failed = visible.filter((row) => row.status === 'failed').length;
  return { visible, n, mean, std, failed, runIds: visible.map((row) => row.run_id) };
}

function compareValues(a: string | number | null, b: string | number | null, direction: SortDirection): number {
  const aMissing = a === null || a === undefined || (typeof a === 'number' && !Number.isFinite(a));
  const bMissing = b === null || b === undefined || (typeof b === 'number' && !Number.isFinite(b));
  if (aMissing && bMissing) return 0;
  if (aMissing) return 1;
  if (bMissing) return -1;

  const factor = direction === 'asc' ? 1 : -1;
  if (typeof a === 'number' && typeof b === 'number') {
    return (a - b) * factor;
  }
  return String(a).localeCompare(String(b), 'zh-CN', { numeric: true }) * factor;
}

/**
 * 对实验比较行执行稳定排序；缺失数值始终置后。
 */
export function sortComparisonRows(
  rows: ComparisonRow[],
  sortKey: ComparisonSortKey,
  direction: SortDirection,
): ComparisonRow[] {
  return [...rows].sort((a, b) => {
    const diff = compareValues(a[sortKey] ?? null, b[sortKey] ?? null, direction);
    if (diff !== 0) return diff;
    return a.run_id.localeCompare(b.run_id);
  });
}
