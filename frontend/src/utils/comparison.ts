import { normalizeTherapy } from './display.ts';
import type { ComparisonRow } from '../types.ts';

export function compareRuns(rows: ComparisonRow[], therapy: string, status: string, search: string) {
  const query = search.trim().toLowerCase();
  const code = normalizeTherapy(therapy);
  const visible = rows.filter(row =>
    (!code || normalizeTherapy(row.therapy) === code) && (!status || row.status === status) &&
    [row.run_id, row.case_id].some(value => value.toLowerCase().includes(query)));
  const scores = visible.map(row => row.model_supervisor_score)
    .filter((value): value is number => typeof value === 'number' && Number.isFinite(value));
  const n = scores.length;
  const mean = n ? scores.reduce((sum, value) => sum + value, 0) / n : null;
  const std = mean !== null && n > 1
    ? Math.sqrt(scores.reduce((sum, v) => sum + (v - mean) ** 2, 0) / (n - 1)) : null;
  const failed = visible.filter(row => row.status === 'failed').length;
  return { visible, n, mean, std, failed, runIds: visible.map(row => row.run_id) };
}
