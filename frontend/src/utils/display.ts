import type { TherapyId } from '../types.ts';

export const therapyNames: Record<string, string> = {
  bt: '行为治疗', cbt: '认知行为', het: '人本存在', pdt: '精神动力', pmt: '后现代',
};
export const therapyCodes: Record<TherapyId, string> = {
  behavioral: 'bt', cbt: 'cbt', humanistic_existential: 'het', psychodynamic: 'pdt', postmodern: 'pmt',
};
export function normalizeTherapy(value = ''): string {
  const name = value.toLowerCase().trim().replaceAll('-', '_');
  return therapyCodes[name as TherapyId] ?? name;
}

export const statusLabels: Record<string, string> = {
  completed: '已完成', running: '运行中', stopped: '已停止', failed: '失败',
  safety_hold: '安全暂停', queued: '排队中', succeeded: '已完成', cancelled: '已取消',
};
export const statusTone = (status: string) =>
  ['completed', 'succeeded'].includes(status) ? 'success'
  : ['running', 'queued'].includes(status) ? 'info'
  : status === 'failed' ? 'danger' : status === 'safety_hold' ? 'warning' : 'neutral';

const stages: Record<string, string> = {
  case_conceptualization: '概念化', core_intervention: '核心干预', consolidation: '巩固',
};
export const stageName = (value: string) => stages[value] ?? value;
export const formatScore = (value: unknown, digits = 2) =>
  typeof value === 'number' && Number.isFinite(value) ? value.toFixed(digits) : '—';

export function formatTime(timestamp: string) {
  const date = new Date(timestamp);
  return Number.isFinite(date.getTime()) ? date.toLocaleString('zh-CN', {
    month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false,
  }) : '—';
}
