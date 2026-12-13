import { useEffect, useRef, useState } from 'react';
import {
  BookOpen,
  LogOut,
  MessageSquare,
  PlayCircle,
  Plus,
  RefreshCw,
  Send,
  StopCircle,
} from 'lucide-react';
import { useCourse, type CourseCommand } from '../hooks/useCourse';
import { isSendKey, shouldAutoScroll } from '../utils/course';
import { formatTime, normalizeTherapy, stageName } from '../utils/display';
import type { CourseSessionDetail } from '../types';
import { ConfirmDialog } from './ConfirmDialog';
import { CreateCourse } from './CreateCourse';
import { MemoryDetails } from './MemoryDetails';
import { Workspace } from './Workspace';
import './InteractiveChatHub.css';

const steps = { extract: '提取', merge: '合并', summary: '摘要', consolidate: '归档', review: '自评', plan: '计划' };

const CONFIRM_TEXT: Record<'close' | 'end' | 'reset', { title: string; message: string; confirmLabel: string; danger: boolean }> = {
  close: {
    title: '结束当前会谈',
    message: '结束本场会谈并开始会后记忆整理、督导自评与下一场规划？',
    confirmLabel: '结束会谈',
    danger: false,
  },
  end: {
    title: '确认结束整个疗程',
    message: '确定结束整个疗程？系统将记录为参与者主动结束，之后不可继续新增对话。',
    confirmLabel: '结束疗程',
    danger: true,
  },
  reset: {
    title: '解除会谈操作锁定',
    message: '解除锁定会中止或标记放弃当前卡住的操作，确定继续？',
    confirmLabel: '解除锁定',
    danger: true,
  },
};

function CloseProgress({ session }: { session: CourseSessionDetail }) {
  return (
    <section className="close-progress">
      <h3>
        会后整理　
        {session.status === 'closed' ? '已归档' : session.status === 'close_failed' ? '整理失败' : '进行中'}
      </h3>
      {Object.entries(steps).map(([id, name]) => {
        const status = session.close_steps.find((step) => step.step_name === id)?.status;
        return (
          <span
            key={id}
            className={'tag tag-' + (status === 'succeeded' ? 'success' : status === 'failed' ? 'danger' : 'neutral')}
          >
            {name} ·{' '}
            {status === 'succeeded'
              ? '完成'
              : status === 'failed'
                ? '失败'
                : status === 'skipped'
                  ? '跳过'
                  : '待处理'}
          </span>
        );
      })}
    </section>
  );
}

export function InteractiveChatHub() {
  const {
    courses,
    course,
    session,
    sessionIndex,
    error,
    loading,
    pending,
    busy,
    act,
    refresh,
    draft,
    setDraft,
    setIndex,
    selectCourse,
    addCourse,
  } = useCourse();

  const [creating, setCreating] = useState(false);
  const [confirmKind, setConfirmKind] = useState<'close' | 'end' | 'reset' | null>(null);
  const timeline = useRef<HTMLDivElement>(null);
  const followsLatest = useRef(true);
  const prevMessageCountRef = useRef(0);

  const active = course?.status === 'active';
  const latest = sessionIndex === course?.current_session;
  const writable = active && latest && session?.status === 'open';
  const courseId = course?.course_id;
  const messages = session?.messages;
  const messageCount = messages?.length ?? 0;
  const lastRole = messages?.at(-1)?.role;

  useEffect(() => {
    followsLatest.current = true;
    prevMessageCountRef.current = 0;
  }, [courseId, sessionIndex]);

  // 仅当有新增消息或切场初次加载时按底部跟随状态滚底，避免轮询强行拉回用户视角
  useEffect(() => {
    const el = timeline.current;
    const grew = messageCount > prevMessageCountRef.current;
    prevMessageCountRef.current = messageCount;
    if (!el || !grew) return;
    if (followsLatest.current || lastRole === 'participant') {
      el.scrollTop = el.scrollHeight;
    }
  }, [messageCount, lastRole]);

  function triggerAction(kind: CourseCommand) {
    if (kind === 'close' || kind === 'end' || kind === 'reset') {
      setConfirmKind(kind);
      return;
    }
    void act(kind);
  }

  const confirmConfig = confirmKind ? CONFIRM_TEXT[confirmKind] : null;
  const reviewObj = session?.review as Record<string, unknown> | null | undefined;
  const reviewSummary =
    typeof reviewObj?.summary === 'string'
      ? reviewObj.summary
      : typeof reviewObj?.next_session_focus === 'string'
        ? reviewObj.next_session_focus
        : '';

  return (
    <>
      <Workspace key={courseId} className="course-workspace" labels={['疗程列表', '会谈', '计划与记忆']}>
        <aside className="column-left">
          <div className="column-header">
            <h2>人工疗程</h2>
            <button type="button" className="btn btn-primary" disabled={loading} onClick={() => setCreating(true)}>
              <Plus size={14} aria-hidden="true" />
              新建疗程
            </button>
          </div>
          <div className="column-body">
            {courses.map((item) => (
              <button
                key={item.course_id}
                type="button"
                onClick={() => selectCourse(item.course_id)}
                className={'item-card course-item' + (item.course_id === courseId ? ' selected' : '')}
                aria-pressed={courseId === item.course_id}
              >
                <span>
                  <strong>{item.title}</strong>
                  <span className={'tag tag-' + (item.status === 'active' ? 'success' : 'neutral')}>
                    {item.status === 'active' ? '进行中' : '已结案'}
                  </span>
                </span>
                <small>
                  {normalizeTherapy(item.therapy).toUpperCase()} · {item.input_mode === 'natural' ? '自然表达' : '角色扮演'} ·
                  已完成 {item.completed_sessions} 场
                </small>
              </button>
            ))}
            {!loading && !courses.length && <p className="help-text">暂无疗程记录。</p>}
          </div>
        </aside>

        <section className="column-center">
          {course && (
            <header className="column-header">
              <h2>
                {course.title}{' '}
                {!active && (
                  <span className="tag tag-neutral" title={course.close_reason ?? ''}>
                    已结案
                  </span>
                )}
              </h2>
              <div className="course-actions">
                {writable && (
                  <>
                    {!messageCount && (
                      <button
                        type="button"
                        className="btn btn-secondary"
                        onClick={() => triggerAction('opening')}
                        disabled={busy}
                      >
                        <PlayCircle size={14} aria-hidden="true" />
                        咨询师开场
                      </button>
                    )}
                    <button
                      type="button"
                      className="btn btn-secondary"
                      onClick={() => triggerAction('close')}
                      disabled={busy}
                    >
                      <StopCircle size={14} aria-hidden="true" />
                      结束当前会谈
                    </button>
                  </>
                )}
                {latest && active && session?.status === 'closed' && (
                  <button
                    type="button"
                    className="btn btn-primary"
                    onClick={() => triggerAction('next')}
                    disabled={busy}
                  >
                    <Plus size={14} aria-hidden="true" />
                    开始下一场会谈
                  </button>
                )}
                {latest && active && session?.status === 'close_failed' && (
                  <button
                    type="button"
                    className="btn btn-primary"
                    onClick={() => void act('close')}
                    disabled={busy}
                  >
                    重试会后整理
                  </button>
                )}
                {latest && active && (
                  <button
                    type="button"
                    className="btn btn-quiet-danger"
                    onClick={() => triggerAction('end')}
                    disabled={busy || !session}
                  >
                    <LogOut size={14} aria-hidden="true" />
                    结束疗程
                  </button>
                )}
                {session?.active_operation && (
                  <button
                    type="button"
                    className="btn btn-secondary"
                    disabled={!!pending}
                    onClick={() => triggerAction('reset')}
                  >
                    解除锁定
                  </button>
                )}
              </div>
            </header>
          )}

          {course && (
            <div className="session-navigation">
              <div className="session-tabs" role="group" aria-label="会谈记录">
                {Array.from({ length: course.current_session }, (_, i) => i + 1).map((idx) => (
                  <button
                    key={idx}
                    type="button"
                    className={'session-tab' + (idx === sessionIndex ? ' active' : '')}
                    aria-pressed={idx === sessionIndex}
                    onClick={() => setIndex(idx)}
                  >
                    第 {idx} 场
                  </button>
                ))}
              </div>
            </div>
          )}

          {error && (
            <div className="sim-error sync-error" role="alert">
              <span>{error}</span>
              <div className="course-error-actions">
                {writable && draft.trim() && (
                  <button type="button" className="btn btn-primary" disabled={busy} onClick={() => void act('message')}>
                    重试发送
                  </button>
                )}
                <button type="button" className="btn btn-secondary" onClick={refresh}>
                  <RefreshCw size={13} aria-hidden="true" />
                  同步
                </button>
              </div>
            </div>
          )}

          <div
            className="column-body course-timeline"
            ref={timeline}
            onScroll={(e) => {
              const el = e.currentTarget;
              followsLatest.current = shouldAutoScroll(el.scrollHeight, el.scrollTop, el.clientHeight);
            }}
          >
            {loading || (course && !session && !error) ? (
              <p role="status">正在读取会谈…</p>
            ) : !course ? (
              <div className="wb-empty">
                <MessageSquare size={35} aria-hidden="true" />
                <strong>开始一次人工会谈</strong>
                <p>选择流派，以自然表达或角色扮演的方式参与。</p>
                <button type="button" className="btn btn-primary" onClick={() => setCreating(true)}>
                  <Plus size={15} aria-hidden="true" />
                  新建疗程
                </button>
              </div>
            ) : null}

            {session && session.status !== 'open' && <CloseProgress session={session} />}

            {writable && !messageCount && !busy && (
              <div className="wb-empty">
                <MessageSquare size={28} aria-hidden="true" />
                <strong>第 {sessionIndex} 场会谈</strong>
                <p>可以直接输入消息，或选择「咨询师开场」。</p>
              </div>
            )}

            <div className="messages-timeline">
              {(messages ?? []).map((item) => {
                const roleClass =
                  item.role === 'counselor' ? 'counselor' : item.role === 'system' ? 'system' : 'participant';
                const label = item.role === 'system' ? '系统通知' : roleClass === 'counselor' ? '咨询师' : '参与者';
                return (
                  <div key={item.message_id} className={'message-bubble-wrapper ' + roleClass}>
                    <div className="message-sender-label">
                      <span>{label}</span>
                      <time dateTime={item.created_at}>{formatTime(item.created_at)}</time>
                    </div>
                    <div className={'message-bubble ' + roleClass}>{item.content}</div>
                  </div>
                );
              })}
              {busy && (
                <p role="status" className="help-text">
                  {session?.status === 'closing' || pending === 'close'
                    ? '正在整理本场会谈…'
                    : pending
                      ? '正在提交…'
                      : '正在等待咨询师回复…'}
                </p>
              )}
            </div>
          </div>

          {writable && (
            <div className="chat-input-bar">
              <div className="chat-input-controls">
                <textarea
                  className="chat-textarea"
                  aria-label="会谈消息"
                  disabled={busy}
                  value={draft}
                  placeholder={course.input_mode === 'roleplay' ? '以角色身份输入消息…' : '输入想对咨询师说的话…'}
                  onChange={(e) => setDraft(e.target.value)}
                  onKeyDown={(e) => {
                    if (isSendKey(e.nativeEvent)) {
                      e.preventDefault();
                      void act('message');
                    }
                  }}
                />
                <button
                  type="button"
                  className="btn btn-primary"
                  disabled={busy || !draft.trim()}
                  onClick={() => void act('message')}
                >
                  <Send size={16} aria-hidden="true" />
                  发送
                </button>
              </div>
              <div className="composer-note">
                Enter 发送，Shift + Enter 换行
                <span>版本 v{Math.max(course.version, session.course_version ?? 0)}</span>
              </div>
            </div>
          )}
        </section>

        <aside className="column-right">
          <div className="column-header">
            <h2>
              <BookOpen size={16} aria-hidden="true" />
              计划与允许记忆
            </h2>
          </div>
          <div className="column-body">
            {!session && <p className="help-text">选择疗程后可查看会谈目标、已披露证据与会后整理结果。</p>}
            {session && (
              <>
                <section className="insight-card">
                  <h3>
                    本场目标　<span className="tag tag-info">{stageName(String(session.plan.stage ?? ''))}</span>
                  </h3>
                  <ul className="plan-objectives">
                    {(session.plan.objectives as string[] | undefined)?.map((obj, i) => (
                      <li key={i}>{obj}</li>
                    ))}
                  </ul>
                </section>
                {course?.roleplay_card && (
                  <section className="insight-card">
                    <h3>角色设定卡</h3>
                    <p>{course.roleplay_card}</p>
                    <p className="help-text">仅供参与者参考，不作为咨询师已知事实。</p>
                  </section>
                )}
                <section className="insight-card">
                  <h3>会前允许记忆</h3>
                  <MemoryDetails key={`before-${sessionIndex}`} snapshot={session.memory_before} />
                </section>
                {session.memory_after && (
                  <section className="insight-card">
                    <h3>会后更新记忆</h3>
                    <MemoryDetails key={`after-${sessionIndex}`} snapshot={session.memory_after} />
                  </section>
                )}
                {reviewSummary && (
                  <section className="insight-card">
                    <h3>咨询师会后自评</h3>
                    <p className="help-text">{reviewSummary}</p>
                  </section>
                )}
                {session.next_plan && (
                  <section className="insight-card">
                    <h3>
                      下次计划　
                      <span className="tag tag-success">{stageName(String(session.next_plan.stage ?? ''))}</span>
                    </h3>
                    <ul className="plan-objectives">
                      {(session.next_plan.objectives as string[] | undefined)?.map((obj, i) => (
                        <li key={i}>{obj}</li>
                      ))}
                    </ul>
                  </section>
                )}
              </>
            )}
          </div>
        </aside>
      </Workspace>

      {creating && <CreateCourse onCreated={addCourse} onClose={() => setCreating(false)} />}

      <ConfirmDialog
        open={confirmKind !== null}
        title={confirmConfig?.title ?? ''}
        message={confirmConfig?.message ?? ''}
        confirmLabel={confirmConfig?.confirmLabel ?? '确认'}
        danger={confirmConfig?.danger ?? false}
        busy={!!pending}
        onCancel={() => setConfirmKind(null)}
        onConfirm={async () => {
          if (!confirmKind) return;
          const kind = confirmKind;
          setConfirmKind(null);
          await act(kind);
        }}
      />
    </>
  );
}
