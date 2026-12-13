// 科研 Web 工作台统一前端类型定义

export type TherapyId = 'behavioral' | 'cbt' | 'humanistic_existential' | 'psychodynamic' | 'postmodern';

export interface StageInfo {
  stage_id: string;
  name: string;
  description: string;
}

export interface TherapyDefinition {
  therapy: TherapyId;
  name: string;
  description: string;
  stages: StageInfo[];
  instruments: string[];
}

export interface CaseSummary {
  case_id: string;
  therapy: string;
  title: string;
  client_name: string;
  client_gender: string;
  client_age: number | null;
  client_occupation: string | null;
  summary: string;
  available_sessions: number;
}

export interface RunSummary {
  run_id: string;
  case_id: string;
  therapy: string;
  provider: string;
  seed: number;
  status: 'running' | 'completed' | 'stopped' | 'failed' | 'safety_hold';
  completed_sessions: number;
  created_at: string;
  completed_at: string | null;
  has_html_report: boolean;
  holistic_score: number | null;
}

export interface RunCleanupItem {
  run_id: string;
  case_id: string | null;
  status: string | null;
  workbench_job_running: boolean;
}

export interface SkillEvidenceItem {
  skill_id: string;
  evidence_quote: string;
  reason: string;
}

export interface SafetyEventItem {
  level?: string;
  categories?: string[];
  evidence?: string[];
  action?: string;
  [key: string]: unknown;
}

export interface SessionPlanSummary {
  stage?: string;
  objectives?: string[];
  forbidden_actions?: string[];
  [key: string]: unknown;
}

export interface ScaleScoreSummary {
  name: string;
  label?: string;
  category?: string;
  direction?: string;
  score: number;
}

export interface HolisticReportSummary {
  counselor_overall: number;
  client_overall: number;
  summary?: string;
  counselor_shared?: ScaleScoreSummary[];
  counselor_specific?: ScaleScoreSummary[];
  client_shared?: ScaleScoreSummary[];
  client_specific?: ScaleScoreSummary[];
  [key: string]: unknown;
}

export interface SessionMemorySnapshot {
  known_background?: { facts?: { content?: string; topic?: string; source?: string }[] };
  session_recaps?: { session_index: number; summary?: string }[];
  last_homework?: { text: string; status?: string }[];
  checklist?: { open_items?: { text: string; kind?: string }[] };
  [key: string]: unknown;
}

export interface ProjectedTurn {
  turn_index: number;
  client_utterance?: string;
  counselor_response?: string;
  counselor_plan_summary?: string;
  chosen_skills?: string[];
  skill_evidence?: SkillEvidenceItem[];
  safety_events?: SafetyEventItem[];
  context_snapshot_available?: boolean;
}

export interface ProjectedSession {
  winner_index?: number | null;
  session_index: number;
  plan?: SessionPlanSummary | null;
  summary?: string;
  clinical_summary?: Record<string, unknown> | null;
  counselor_review?: Record<string, unknown> | null;
  longitudinal_report?: Record<string, unknown> | null;
  safety_verdict?: Record<string, unknown> | null;
  turns: ProjectedTurn[];
  memory_snapshot?: SessionMemorySnapshot | null;
  end_reason?: string;
}

export interface RunDetail {
  run_id: string;
  case_id: string;
  therapy: string;
  provider: string;
  seed: number;
  status: string;
  created_at: string;
  completed_at: string | null;
  sessions: ProjectedSession[];
  requested_sessions?: number | null;
  holistic_report?: HolisticReportSummary | null;
  rft_batches?: Record<string, unknown>[];
  config: Record<string, unknown>;
}

export interface SuggestedSkill {
  skill_id: string;
  name: string;
  description: string;
  when_to_use: string;
  triggers: string[];
  contraindications: string[];
  stages: string[];
}

export type SkillReviewDecision = 'accepted' | 'rejected';

export interface RunSkillSuggestion {
  suggestion_index: number;
  session_index: number;
  winner_index: number;
  batch_id: string;
  status: SkillReviewDecision | 'pending' | 'skipped' | 'failed';
  action: 'append' | 'merge' | 'skip' | null;
  meta_skill_id: string | null;
  reason: string;
  before: SuggestedSkill | null;
  after: SuggestedSkill | null;
  evidence: { message_index: number; text: string }[];
  release_id: string | null;
  decided_at: string | null;
}

export interface SimulationJobPayload {
  case_id: string;
  therapy?: string;
  session_count?: number;
  seed?: number;
  resume_run_id?: string;
  max_turns_per_session?: number;
  session_turn_limits?: number[];
  rft?: { enabled: boolean; candidates?: number };
}

export interface JobItem {
  event_seq?: number;
  job_id: string;
  kind: string;
  lane: 'long' | 'short';
  status: 'queued' | 'running' | 'succeeded' | 'failed' | 'stopped' | 'cancelled';
  payload: Record<string, any>;
  attempt: number;
  max_attempts: number;
  stop_requested: boolean;
  cancel_requested: boolean;
  result?: any;
  progress?: SimulationProgress | null;
  error?: string | null;
  run_id?: string | null;
  course_id?: string | null;
  created_at: string;
  updated_at: string;
}

export interface SimulationProgress {
  phase: string;
  session_index: number;
  sessions_total: number;
  sessions_completed: number;
  elapsed: number;
  updated_at: string;
  attempt: number;
  revision: number;
  candidates_total: number;
  candidates: { label: string; turn_index: number; total_turns: number; elapsed: number; eta: number }[];
  scoring: { instruments_done: number; instruments_total: number; candidates_scored: number; candidates_total: number; elapsed: number; eta: number; last_instrument: string } | null;
}

export interface Course {
  course_id: string;
  therapy: string;
  title: string;
  input_mode: 'natural' | 'roleplay';
  roleplay_card: string | null;
  status: 'active' | 'closed';
  close_reason: string | null;
  skill_release_id: string | null;
  version: number;
  created_at: string;
  updated_at: string;
  completed_sessions: number;
  current_session: number;
}

export interface CourseMessage {
  message_id: string;
  course_id: string;
  session_index: number;
  role: 'counselor' | 'participant' | 'system';
  source: 'participant_natural' | 'participant_roleplay' | 'counselor' | 'system';
  content: string;
  metadata?: Record<string, any>;
  created_at: string;
}

export interface CloseStepRecord {
  step_name: string;
  status: 'succeeded' | 'failed' | 'skipped';
  input_summary: Record<string, any>;
  output?: Record<string, any> | null;
  error?: string | null;
  created_at: string;
}

export interface OperationRecord {
  operation_id: string;
  course_id: string;
  session_index: number;
  kind: string;
  status: 'pending' | 'running' | 'succeeded' | 'failed' | 'cancelled';
  expected_version: number;
  payload: Record<string, any>;
  result?: Record<string, any> | null;
  error?: string | null;
  created_at: string;
  updated_at: string;
}

export interface CourseSessionDetail {
  event_seq?: number;
  course_id: string;
  course_version?: number;
  session_index: number;
  status: 'open' | 'closing' | 'closed' | 'close_failed';
  plan: Record<string, any>;
  memory_before: Record<string, any>;
  memory_after?: Record<string, any> | null;
  next_plan?: Record<string, any> | null;
  review?: Record<string, any> | null;
  close_reason?: string | null;
  created_at: string;
  closed_at?: string | null;
  messages: CourseMessage[];
  close_steps: CloseStepRecord[];
  active_operation?: OperationRecord | null;
  last_operation?: OperationRecord | null;
}

export interface ComparisonRow {
  run_id: string;
  case_id: string;
  therapy: string;
  status: string;
  sessions_completed: number;
  model_supervisor_score: number | null;
  human_feedback_score: number | null;
  auto_sim_score: number | null;
  cost_estimate_cny: number | null;
  latency_sec_avg: number | null;
  failure_rate: number;
  created_at: string;
}

export interface ExportAudit {
  export_id: string;
  export_type: 'sft' | 'dpo';
  criteria: Record<string, any>;
  output_path: string;
  row_count: number;
  split_info: Record<string, number>;
  sha256: string;
  created_by: string;
  created_at: string;
}

export interface SkillNode {
  skill_name: string;
  skill_description: string;
  parent_ids?: string[];
  when_to_use?: string;
  trigger?: string;
}

export interface SkillStage {
  title: string;
  meta_count: number;
  micro_count: number;
  meta_skills: Record<string, SkillNode>;
  micro_skills: Record<string, SkillNode>;
}

export interface SkillTree {
  therapy: string;
  raw_tree: {
    total_meta_count: number;
    total_micro_count: number;
    stages?: Record<string, SkillStage>;
  };
  active_release: { name: string; release_id: string } | null;
  overlay_skills: Record<string, {
    meta_id: string;
    stage: string;
    data: { name: string; description: string };
  }>;
}

export interface SkillRelease {
  release_id: string;
  therapy: string;
  name: string;
  description: string;
  tree_hash: string;
  parent_release_id: string | null;
  overlay_skills: Record<string, unknown>;
  created_by: string;
  created_at: string;
  is_active: boolean;
}
