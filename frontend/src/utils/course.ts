import { api, isVersionConflict } from '../services/api.ts';
import type { Course, CourseSessionDetail } from '../types.ts';

export type CourseAction = 'opening' | 'message' | 'close';

export function isSendKey(event: { key: string; shiftKey: boolean; isComposing: boolean; keyCode: number }) {
  return event.key === 'Enter' && !event.shiftKey && !event.isComposing && event.keyCode !== 229;
}

/**
 * 仅当滚动条位于底部阈值范围内时允许自动随新消息滚底，避免用户向上翻阅历史时被强行拉回底部。
 */
export function shouldAutoScroll(
  scrollHeight: number,
  scrollTop: number,
  clientHeight: number,
  threshold = 80,
): boolean {
  return scrollHeight - scrollTop - clientHeight <= threshold;
}

// 遇到乐观锁版本冲突时携带相同的 operation_id 和 message_id 幂等重试。
export async function submitOperation(
  course: Course,
  session: CourseSessionDetail,
  kind: CourseAction,
  text: string,
  stillSelected: () => boolean,
) {
  const id = course.course_id;
  const index = session.session_index;
  const operation = 'op-' + crypto.randomUUID();
  const message = 'msg-' + crypto.randomUUID();
  const submit = (version: number) => {
    if (kind === 'opening') return api.triggerOpening(id, index, operation, version);
    if (kind === 'close') return api.closeCurrentSession(id, index, operation, version);
    return api.sendMessage(id, index, {
      message_id: message,
      operation_id: operation,
      expected_version: version,
      content: text,
      source: course.input_mode === 'roleplay' ? 'participant_roleplay' : 'participant_natural',
    });
  };
  try {
    await submit(Math.max(course.version, session.course_version ?? 0));
  } catch (error) {
    if (!isVersionConflict(error) || !stillSelected()) throw error;
    const latest = await api.getCourse(id);
    if (!stillSelected() || latest.status !== 'active' || latest.current_session !== index) throw error;
    await submit(latest.version);
  }
}
