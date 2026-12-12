import assert from 'node:assert/strict';
import { afterEach, test } from 'node:test';
import { api, subscribeSSE } from '../src/services/api.ts';

const originalFetch = globalThis.fetch;
const originalEventSource = globalThis.EventSource;

afterEach(() => {
  globalThis.fetch = originalFetch;
  globalThis.EventSource = originalEventSource;
});

test('a queued resume job is bound to the original run before a worker claims it', async () => {
  let body: Record<string, unknown> | undefined;
  globalThis.fetch = async (_url, options) => {
    body = JSON.parse(String(options?.body));
    return new Response('{}');
  };
  const payload = { case_id: 'original-case', session_count: 7, seed: 0, resume_run_id: 'run-original' };
  await api.createSimulationJob(payload);
  assert.deepEqual(body, { kind: 'simulation', lane: 'long', run_id: 'run-original', payload });
});

test('SSE handles stopped/cancelled jobs, deduplicates replay, and reports reconnection', () => {
  class FakeEventSource {
    static current: FakeEventSource;
    onopen?: () => void;
    onerror?: (error: Event) => void;
    onmessage?: (event: MessageEvent) => void;
    listeners = new Map<string, (event: MessageEvent) => void>();
    closed = false;
    constructor(publicUrl: string) {
      assert.match(publicUrl, /stream=job%3Atest/);
      assert.match(publicUrl, /after_seq=40/);
      FakeEventSource.current = this;
    }
    addEventListener(type: string, handler: (event: MessageEvent) => void) { this.listeners.set(type, handler); }
    close() { this.closed = true; }
    emit(type: string, seq: number) {
      this.listeners.get(type)?.({ data: '{}', lastEventId: String(seq) } as MessageEvent);
    }
  }
  globalThis.EventSource = FakeEventSource as unknown as typeof EventSource;
  const events: string[] = [];
  let disconnected = false;
  const close = subscribeSSE('job:test', (event) => events.push(event.type), () => { disconnected = true; }, undefined, 40);
  const source = FakeEventSource.current;
  source.emit('job_succeeded', 40);
  source.emit('job_stopped', 41);
  source.emit('job_stopped', 41);
  source.emit('job_cancelled', 42);
  assert.deepEqual(events, ['job_stopped', 'job_cancelled']);
  source.onerror?.(new Event('error'));
  assert.equal(disconnected, true);
  close();
  assert.equal(source.closed, true);
});

test('a live server can serve updated assets before its next restart without losing valid zeroes', async () => {
  const base = { max_turns_per_session: 20, rft: { enabled: false, candidates: 3 } };
  globalThis.fetch = async () => Response.json(base);
  assert.deepEqual(await api.getSimulationDefaults(), {
    ...base, session_count: 3, seed: 42, session_turn_limits: [], legacy: true,
  });
  const current = { ...base, session_count: 2, seed: 0, session_turn_limits: [8, 7] };
  globalThis.fetch = async () => Response.json(current);
  assert.deepEqual(await api.getSimulationDefaults(), { ...current, legacy: false });
});
