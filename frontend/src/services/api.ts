// 科研 Web 工作台后端 API 客户端与 SSE 封装

import type {
  CaseSummary,
  ComparisonRow,
  Course,
  CourseMessage,
  CourseSessionDetail,
  ExportAudit,
  JobItem,
  OperationRecord,
  RunCleanupItem,
  RunDetail,
  RunSkillSuggestion,
  RunSummary,
  SimulationJobPayload,
  SkillRelease,
  SkillReviewDecision,
  SkillTree,
  TherapyDefinition,
} from '../types';

const API_BASE = '/api';

export class ApiError extends Error {
  status: number;

  constructor(status: number, message: string) {
    super(message);
    this.status = status;
    this.name = 'ApiError';
  }
}

export const isVersionConflict = (error: unknown): boolean =>
  error instanceof ApiError && error.status === 409 && /version/i.test(error.message);

const VALIDATION_MESSAGES: Record<string, string> = {
  'Field required': '此项为必填项',
  'Input should be a valid integer': '请输入有效的整数',
  'Input should be greater than or equal to 1': '数值不能小于 1',
};

/**
 * 格式化后端响应错误为可读错误提示：
 * - 对 FastAPI 422 校验数组提取字段与友好中文说明；
 * - 对字符串 detail 保持原样，避免丢失后端具体语义或影响错误判定。
 */
export function formatApiError(detail: unknown, status?: number): string {
  if (typeof detail === 'string') {
    const trimmed = detail.trim();
    if (trimmed) return trimmed;
  }
  if (Array.isArray(detail) && detail.length > 0) {
    const parts = detail.map((item) => {
      if (item && typeof item === 'object') {
        const entry = item as { loc?: unknown[]; msg?: unknown };
        const field = Array.isArray(entry.loc)
          ? entry.loc.filter((part) => part !== 'body').join('.')
          : '';
        const rawMsg = typeof entry.msg === 'string' ? entry.msg : '参数不合法';
        const friendly = VALIDATION_MESSAGES[rawMsg] || rawMsg;
        return field ? `${field}: ${friendly}` : friendly;
      }
      return String(item);
    });
    return `参数校验失败（${parts.join('；')}）`;
  }
  if (detail && typeof detail === 'object') {
    return JSON.stringify(detail);
  }
  if (status === 404) return '请求的资源不存在或已被清理';
  if (status === 409) return '数据版本发生并发变更，请刷新后重试';
  if (status && status >= 500) return `服务端处理异常 (${status})`;
  return status ? `请求失败 (${status})` : '请求失败';
}

async function request<T>(endpoint: string, options: RequestInit = {}): Promise<T> {
  const url = endpoint.startsWith('http') ? endpoint : `${API_BASE}${endpoint}`;
  const headers = {
    'Content-Type': 'application/json',
    ...(options.headers || {}),
  };

  const response = await fetch(url, { ...options, headers });
  if (!response.ok) {
    let errDetail = `${response.status} ${response.statusText}`;
    try {
      const data = await response.json();
      if (data && data.detail !== undefined) {
        errDetail = formatApiError(data.detail, response.status);
      }
    } catch {
      errDetail = formatApiError(undefined, response.status);
    }
    throw new ApiError(response.status, errDetail);
  }
  return response.json();
}

export const api = {
  // 1. 实验台
  getTherapies: () => request<TherapyDefinition[]>('/therapies'),
  getCases: () => request<CaseSummary[]>('/cases'),
  getRuns: (signal?: AbortSignal) => request<RunSummary[]>('/runs', { signal }),
  getCleanupRuns: () => request<RunCleanupItem[]>('/run-cleanup'),
  deleteRun: (runId: string) =>
    request<{ run_id: string }>(`/runs/${encodeURIComponent(runId)}`, { method: 'DELETE' }),
  getRunDetail: (runId: string, signal?: AbortSignal) =>
    request<RunDetail>(`/runs/${encodeURIComponent(runId)}?include_rollouts=false`, { signal }),
  getRunSkillSuggestions: (runId: string) =>
    request<RunSkillSuggestion[]>(`/runs/${encodeURIComponent(runId)}/skill-suggestions`),
  decideRunSkillSuggestion: (
    runId: string,
    sessionIndex: number,
    suggestionIndex: number,
    decision: SkillReviewDecision,
  ) =>
    request<RunSkillSuggestion>(
      `/runs/${encodeURIComponent(runId)}/skill-suggestions/${sessionIndex}/decision?suggestion_index=${encodeURIComponent(String(suggestionIndex))}`,
      { method: 'POST', body: JSON.stringify({ decision }) },
    ),
  createSimulationJob: (payload: SimulationJobPayload) =>
    request<JobItem>('/jobs', {
      method: 'POST',
      body: JSON.stringify({
        kind: 'simulation',
        lane: 'long',
        payload,
        run_id: payload.resume_run_id,
      }),
    }),
  getSimulationDefaults: async () => {
    const data = await request<{
      seed?: number;
      session_count?: number;
      max_turns_per_session: number;
      session_turn_limits?: number[];
      rft: { enabled: boolean; candidates: number };
    }>('/simulation-defaults');
    return {
      ...data,
      seed: data.seed ?? 42,
      session_count: data.session_count ?? 3,
      session_turn_limits: data.session_turn_limits ?? [],
      legacy: data.session_turn_limits == null,
    };
  },
  getJobs: (lane?: 'long' | 'short') =>
    request<JobItem[]>(lane ? `/jobs?lane=${encodeURIComponent(lane)}` : '/jobs'),
  getJob: (jobId: string) => request<JobItem>(`/jobs/${encodeURIComponent(jobId)}`),
  stopJob: (jobId: string) =>
    request<{ status: string; job_id: string }>(`/jobs/${encodeURIComponent(jobId)}/stop`, { method: 'POST' }),
  cancelJob: (jobId: string) =>
    request<{ status: string; job_id: string }>(`/jobs/${encodeURIComponent(jobId)}/cancel`, { method: 'POST' }),

  // 2. 人工聊天
  getCourses: () => request<Course[]>('/courses'),
  createCourse: (data: {
    therapy: string;
    title: string;
    input_mode: 'natural' | 'roleplay';
    roleplay_card?: string;
    skill_release_id?: string;
  }) =>
    request<Course>('/courses', {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  getCourse: (courseId: string) => request<Course>(`/courses/${encodeURIComponent(courseId)}`),
  startNextSession: (courseId: string) =>
    request<CourseSessionDetail>(`/courses/${encodeURIComponent(courseId)}/sessions`, { method: 'POST' }),
  getSessionDetail: (courseId: string, sessionIndex: number) =>
    request<CourseSessionDetail>(`/courses/${encodeURIComponent(courseId)}/sessions/${sessionIndex}`),
  triggerOpening: (courseId: string, sessionIndex: number, operationId: string, expectedVersion: number) =>
    request<OperationRecord>(
      `/courses/${encodeURIComponent(courseId)}/sessions/${sessionIndex}/opening?operation_id=${encodeURIComponent(operationId)}&expected_version=${expectedVersion}`,
      { method: 'POST' },
    ),
  sendMessage: (
    courseId: string,
    sessionIndex: number,
    data: {
      message_id: string;
      operation_id: string;
      expected_version: number;
      content: string;
      source?: 'participant_natural' | 'participant_roleplay';
    },
  ) =>
    request<{ message: CourseMessage; operation: OperationRecord }>(
      `/courses/${encodeURIComponent(courseId)}/sessions/${sessionIndex}/messages`,
      { method: 'POST', body: JSON.stringify(data) },
    ),
  closeCurrentSession: (courseId: string, sessionIndex: number, operationId: string, expectedVersion: number) =>
    request<OperationRecord>(
      `/courses/${encodeURIComponent(courseId)}/sessions/${sessionIndex}/close?operation_id=${encodeURIComponent(operationId)}&expected_version=${expectedVersion}`,
      { method: 'POST' },
    ),
  resetSessionLock: (courseId: string, sessionIndex: number) =>
    request<{ status: string; unlocked_operations: number }>(
      `/courses/${encodeURIComponent(courseId)}/sessions/${sessionIndex}/reset-lock`,
      { method: 'POST' },
    ),
  closeCourse: (courseId: string, reason = 'participant_closed_course') =>
    request<Course>(
      `/courses/${encodeURIComponent(courseId)}/close?reason=${encodeURIComponent(reason)}`,
      { method: 'POST' },
    ),

  // 3. 技能实验室
  getSkillTree: (therapy: string) => request<SkillTree>(`/skills/tree/${encodeURIComponent(therapy)}`),
  getSkillReleases: (therapy?: string) =>
    request<SkillRelease[]>(
      therapy ? `/skills/releases?therapy=${encodeURIComponent(therapy)}` : '/skills/releases',
    ),
  rollbackSkillRelease: (releaseId: string, therapy: string) =>
    request<SkillRelease>(
      `/skills/releases/${encodeURIComponent(releaseId)}/rollback?therapy=${encodeURIComponent(therapy)}`,
      { method: 'POST' },
    ),

  // 4. 评测中心与数据导出
  getComparisons: () => request<ComparisonRow[]>('/analytics/comparisons'),
  exportSFT: (data: { run_ids?: string[]; include_interactive?: boolean; output_filename?: string }) =>
    request<ExportAudit>('/exports/sft', {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  exportDPO: (data: { run_ids?: string[]; output_filename?: string }) =>
    request<ExportAudit>('/exports/dpo', {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  getExportAudits: () => request<ExportAudit[]>('/exports/audits'),
};

/**
 * 订阅后端 SSE 事件
 */
export function subscribeSSE(
  stream: string,
  onEvent: (event: { seq: number; type: string; payload: Record<string, unknown> | string }) => void,
  onError?: (err: unknown) => void,
  onOpen?: () => void,
  afterSeq = 0,
): () => void {
  const query = new URLSearchParams({ stream, after_seq: String(afterSeq) });
  const es = new EventSource(`${API_BASE}/events?${query}`);
  let lastSeq = afterSeq;
  es.onopen = () => onOpen?.();

  function receive(event: MessageEvent, type: string) {
    const seq = Number(event.lastEventId) || 0;
    if (seq && seq <= lastSeq) return;
    lastSeq = Math.max(lastSeq, seq);
    let payload: Record<string, unknown> | string;
    try {
      payload = JSON.parse(event.data);
    } catch {
      payload = event.data;
    }
    onEvent({ seq, type, payload });
  }

  es.onmessage = (event) => receive(event, 'message');
  const eventTypes = [
    'job_enqueued',
    'job_requeued',
    'job_stopped',
    'job_cancelled',
    'cancel_requested',
    'stop_requested',
    'opening_requested',
    'course_closed',
    'simulation_progress',
    'simulation_status',
    'message_submitted',
    'counselor_replied',
    'session_closed',
    'session_started',
    'close_requested',
    'operation_failed',
    'job_failed',
    'job_succeeded',
  ];

  for (const type of eventTypes) {
    es.addEventListener(type, (event) => receive(event as MessageEvent, type));
  }
  es.onerror = (error) => onError?.(error);
  return () => es.close();
}
