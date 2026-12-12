import type { JobItem, RunDetail, RunSummary, SimulationJobPayload } from '../types.ts';

export function getSessionResumePayload(run: RunDetail): (SimulationJobPayload & { session_count: number }) | null {
  const total = run.requested_sessions;
  if (!['stopped', 'failed'].includes(run.status)
      || typeof total !== 'number' || !Number.isInteger(total) || total < 1 || total > 100
      || total < run.sessions.length
      || run.sessions.at(-1)?.longitudinal_report?.stage_action === 'close') return null;

  // Omit new-experiment settings: the worker restores the saved configuration.
  return {
    case_id: run.case_id,
    therapy: run.therapy,
    seed: run.seed,
    session_count: total,
    resume_run_id: run.run_id,
  };
}

export type Selection = { kind: 'run' | 'job'; id: string };
export const jobRunId = (job: JobItem): string | null =>
  job.payload.resume_run_id ?? job.run_id ?? job.payload.run_id ?? job.result?.run_id ?? null;
export const inProgress = (job: JobItem) => job.status === 'running' || job.status === 'queued';

export function resolveSelection(selection: Selection | null, jobs: JobItem[], runs: RunSummary[] | null) {
  // A manual history choice takes priority, even for a CLI run with no job.
  if (selection?.kind === 'run' && (!runs || runs.some(run => run.run_id === selection.id))) {
    return { runId: selection.id, job: jobs.find(job => jobRunId(job) === selection.id) };
  }
  const selectedJob = selection?.kind === 'job' && jobs.find(item => item.job_id === selection.id);
  const job = selectedJob || jobs.find(inProgress);
  if (job) return { job, runId: jobRunId(job) };
  const runId = runs?.[0]?.run_id ?? null;
  return { runId, job: runId ? jobs.find(item => jobRunId(item) === runId) : jobs[0] };
}
