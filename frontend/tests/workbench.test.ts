import assert from 'node:assert/strict';
import { test } from 'node:test';
import type { ComparisonRow, Course, CourseSessionDetail, JobItem, RunSummary, SkillStage } from '../src/types.ts';
import { ApiError } from '../src/services/api.ts';
import { compareRuns } from '../src/utils/comparison.ts';
import { isSendKey, submitOperation } from '../src/utils/course.ts';
import { formatScore, normalizeTherapy } from '../src/utils/display.ts';
import { resolveSelection } from '../src/utils/simulation.ts';
import { skillGroups } from '../src/utils/skillTree.ts';

test('a saved CLI run wins before and after loading history, even if another job is running', () => {
  const active = { job_id: 'job', status: 'running', payload: {}, run_id: 'active' } as JobItem;
  const manual = { kind: 'run', id: 'cli' } as const;
  for (const history of [null, [{ run_id: 'cli' }] as RunSummary[]]) {
    assert.deepEqual(resolveSelection(manual, [active], history), { runId: 'cli', job: undefined });
  }
  assert.deepEqual(resolveSelection(manual, [active], []), { job: active, runId: 'active' });
});

test('export IDs, zero-valued scores, sample deviation and failed counts follow the same filters', () => {
  const rows = [0, null, 4, 99].map((score, i) => ({
    run_id: 'run-' + i, case_id: 'Case-' + i, therapy: ['BT', 'bt', 'behavioral', 'cbt'][i],
    model_supervisor_score: score, status: i === 1 ? 'failed' : 'completed',
  })) as ComparisonRow[];
  const stats = compareRuns(rows, 'behavioral', '', ' CASE- ');
  assert.deepEqual(stats.runIds, ['run-0', 'run-1', 'run-2']);
  assert.deepEqual([stats.n, stats.mean, stats.std, stats.failed], [2, 2, Math.sqrt(8), 1]);
  assert.equal(compareRuns(rows, '', 'completed', 'run-0').mean, 0);
  const empty = compareRuns(rows, 'cbt', 'failed', '');
  assert.deepEqual([empty.runIds, empty.mean, empty.std], [[], null, null]);
  assert.equal(formatScore(0), '0.00');
  assert.equal(formatScore(null), '—');
  assert.equal(normalizeTherapy('humanistic-existential'), 'het');
});

test('full skill tree includes late groups, direct children, ancestor names and orphaned entries', () => {
  const skill = (id: string, ...parents: string[]) =>
    ({ skill_name: id, skill_description: '', parent_ids: [...parents, id] });
  const stage = {
    title: 'stage', meta_count: 32, micro_count: 2,
    meta_skills: Object.fromEntries(Array.from({ length: 32 }, (_, i) =>
      ['m' + i, skill('m' + i, ...(i ? ['m0'] : []))])),
    micro_skills: { a: skill('a', 'm0', 'm31'), b: skill('b', 'absent') },
  } satisfies SkillStage;
  assert.equal(skillGroups(stage, '').length, 33);
  const [group] = skillGroups(stage, ' A ');
  assert.equal(group.id, 'm31');
  assert.deepEqual(group.path, ['m0']);
  assert.deepEqual(group.items.map(item => item[0]), ['a']);
  assert.equal(skillGroups(stage, 'b')[0].id, '');
  assert.equal(skillGroups(stage, 'm0')[0].items.length, 0);
});

test('Enter accepts an IME candidate or inserts a newline without sending', () => {
  const enter = { key: 'Enter', shiftKey: false, isComposing: false, keyCode: 13 };
  assert.ok(isSendKey(enter));
  for (const changed of [{ shiftKey: true }, { isComposing: true }, { keyCode: 229 }, { key: 'a' }]) {
    assert.equal(isSendKey({ ...enter, ...changed }), false);
  }
});

const course = { course_id: 'c', version: 1, input_mode: 'roleplay' } as Course;
const session = { session_index: 2, course_version: 3 } as CourseSessionDetail;

test('a version conflict retries the same operation and message IDs with the authoritative version', async t => {
  const posts: Record<string, unknown>[] = [];
  t.mock.method(globalThis, 'fetch', async (_url: string, options: RequestInit) => {
    if (options.method !== 'POST') return Response.json({ version: 4, status: 'active', current_session: 2 });
    posts.push(JSON.parse(String(options.body)));
    return posts.length > 1 ? Response.json({}) : Response.json({ detail: 'Version conflict' }, { status: 409 });
  });
  await submitOperation(course, session, 'message', '你好', () => true);
  assert.equal(posts.length, 2);
  assert.equal(posts[0].expected_version, 3);
  assert.equal(posts[0].source, 'participant_roleplay');
  assert.deepEqual(posts[1], { ...posts[0], expected_version: 4 });
});

test('preserve HTTP errors and only retry a version conflict on the same active session', async t => {
  for (const reason of ['navigation', 'advanced', 'closed', 'busy', 'badRequest']) {
    const status = reason === 'badRequest' ? 400 : 409;
    const message = reason === 'busy' ? 'Operation active' : 'Course version conflict';
    let posts = 0;
    const mock = t.mock.method(globalThis, 'fetch', async (_url: string, options: RequestInit) => {
      if (options.method !== 'POST') return Response.json({
        version: 4, status: reason === 'closed' ? 'closed' : 'active', current_session: reason === 'advanced' ? 3 : 2,
      });
      posts++;
      return Response.json({ detail: message }, { status });
    });
    await assert.rejects(submitOperation(course, session, 'message', '你好', () => reason !== 'navigation'),
      error => error instanceof ApiError && error.status === status && error.message === message);
    assert.equal(posts, 1, reason);
    mock.mock.restore();
  }
});
