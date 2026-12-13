import assert from 'node:assert/strict';
import { test } from 'node:test';
import { formatApiError } from '../src/services/api.ts';
import type { ComparisonRow } from '../src/types.ts';
import { sortComparisonRows } from '../src/utils/comparison.ts';
import { shouldAutoScroll } from '../src/utils/course.ts';
import { parseTabFromHash, tabToHash } from '../src/utils/navigation.ts';

test('formatApiError 将 422 校验数组格式化为可读中文并透传字符串消息', () => {
  assert.equal(formatApiError('Course version conflict', 409), 'Course version conflict');
  assert.equal(
    formatApiError([
      { loc: ['body', 'session_count'], msg: 'Input should be greater than or equal to 1' },
      { loc: ['body', 'case_id'], msg: 'Field required' },
    ], 422),
    '参数校验失败（session_count: 数值不能小于 1；case_id: 此项为必填项）',
  );
  assert.equal(formatApiError(undefined, 404), '请求的资源不存在或已被清理');
});

test('sortComparisonRows 对各字段稳定排序并将缺失分数永远置后', () => {
  const rows: ComparisonRow[] = [
    {
      run_id: 'run-2', case_id: 'c2', therapy: 'cbt', status: 'completed',
      sessions_completed: 2, model_supervisor_score: null, human_feedback_score: null,
      auto_sim_score: null, cost_estimate_cny: null, latency_sec_avg: null,
      failure_rate: 0, created_at: '2026-10-02T00:00:00Z',
    },
    {
      run_id: 'run-1', case_id: 'c1', therapy: 'bt', status: 'completed',
      sessions_completed: 3, model_supervisor_score: 6.5, human_feedback_score: null,
      auto_sim_score: null, cost_estimate_cny: null, latency_sec_avg: null,
      failure_rate: 0, created_at: '2026-10-01T00:00:00Z',
    },
    {
      run_id: 'run-3', case_id: 'c3', therapy: 'pdt', status: 'failed',
      sessions_completed: 1, model_supervisor_score: 8.2, human_feedback_score: null,
      auto_sim_score: null, cost_estimate_cny: null, latency_sec_avg: null,
      failure_rate: 1, created_at: '2026-10-03T00:00:00Z',
    },
  ];
  assert.deepEqual(
    sortComparisonRows(rows, 'model_supervisor_score', 'asc').map((r) => r.run_id),
    ['run-1', 'run-3', 'run-2'],
  );
  assert.deepEqual(
    sortComparisonRows(rows, 'model_supervisor_score', 'desc').map((r) => r.run_id),
    ['run-3', 'run-1', 'run-2'],
  );
  assert.deepEqual(
    sortComparisonRows(rows, 'sessions_completed', 'desc').map((r) => r.run_id),
    ['run-1', 'run-2', 'run-3'],
  );
});

test('shouldAutoScroll 仅当接近底部时允许自动滚底', () => {
  assert.equal(shouldAutoScroll(1000, 520, 400), true);
  assert.equal(shouldAutoScroll(1000, 600, 400), true);
  assert.equal(shouldAutoScroll(1000, 450, 400), false);
});

test('URL hash 与工作台页签双向解析兼容未知路由回退', () => {
  assert.equal(parseTabFromHash('#evaluation'), 'evaluation');
  assert.equal(parseTabFromHash('#SKILLS'), 'skills');
  assert.equal(parseTabFromHash(''), 'simulation');
  assert.equal(parseTabFromHash('#unknown'), 'simulation');
  assert.equal(tabToHash('interactive'), '#interactive');
});
