import { useCallback, useEffect, useEffectEvent, useLayoutEffect, useRef, useState } from 'react';
import { api, subscribeSSE } from '../services/api';
import type { Course, CourseSessionDetail } from '../types';
import { submitOperation, type CourseAction } from '../utils/course';

export type CourseCommand = CourseAction | 'next' | 'end' | 'reset';

export function useCourse() {
  const [courses, setCourses] = useState<Course[]>([]);
  const [courseId, setCourseId] = useState('');
  const [index, setIndex] = useState<number | null>(null);
  const [detail, setDetail] = useState<CourseSessionDetail | null>(null);
  const [syncError, setSyncError] = useState('');
  const [actionError, setActionError] = useState('');
  const [pending, setPending] = useState('');
  const [loading, setLoading] = useState(true);
  const [draft, setDraft] = useState('');

  const course = courses.find((item) => item.course_id === courseId);
  const sessionIndex = index ?? course?.current_session ?? 1;
  const session = detail?.course_id === courseId && detail.session_index === sessionIndex ? detail : null;
  const key = courseId + '/' + sessionIndex;
  const selected = useRef(key);
  const visible = useRef(false);
  const syncNowRef = useRef<(() => void) | null>(null);
  const busy = !!pending || !!session?.active_operation;
  const operation = session?.last_operation;

  useLayoutEffect(() => {
    selected.current = key;
    visible.current = true;
    return () => {
      visible.current = false;
    };
  }, [key]);

  const [previousKey, setPreviousKey] = useState(key);
  if (previousKey !== key) {
    setPreviousKey(key);
    setPending('');
    setActionError('');
    setSyncError('');
    setDraft('');
  }

  function selectCourse(id: string) {
    setCourseId(id);
    setIndex(null);
  }

  function updateCourse(fresh: Course) {
    setCourses((items) => {
      const exists = items.some((item) => item.course_id === fresh.course_id);
      if (!exists) return [fresh, ...items];
      return items.map((item) =>
        item.course_id === fresh.course_id && fresh.version >= item.version ? fresh : item,
      );
    });
  }

  function addCourse(created: Course) {
    setCourses((items) => [created, ...items]);
    selectCourse(created.course_id);
  }

  const refreshCourses = useCallback(async () => {
    const items = await api.getCourses();
    setCourses(items);
    setLoading(false);
    setCourseId((prev) => prev || items[0]?.course_id || '');
    return items;
  }, []);

  // 初始拉取全部疗程列表
  useEffect(() => {
    let active = true;
    api
      .getCourses()
      .then((items) => {
        if (!active) return;
        setSyncError('');
        setCourses(items);
        setLoading(false);
        setCourseId((prev) => prev || items[0]?.course_id || '');
      })
      .catch((err) => {
        if (active) {
          setSyncError((err as Error).message);
          setLoading(false);
        }
      });
    return () => {
      active = false;
    };
  }, []);

  // 会话同步与长连接监听：仅随 courseId / sessionIndex 重建，避免操作成功后误断重连 SSE
  useEffect(() => {
    if (!courseId) return;
    let disposed = false;
    let inFlight = false;
    let queued = false;
    let timer: number;
    let unsubscribe: (() => void) | undefined;

    function schedule(delay = 60) {
      if (disposed) return;
      window.clearTimeout(timer);
      timer = window.setTimeout(sync, delay);
    }

    async function sync() {
      if (inFlight) {
        queued = true;
        return;
      }
      inFlight = true;
      try {
        const [fresh, snapshot] = await Promise.all([
          api.getCourse(courseId),
          api.getSessionDetail(courseId, sessionIndex),
        ]);
        if (disposed) return;
        updateCourse(fresh);
        setDetail(snapshot);
        setSyncError('');
        unsubscribe ??= subscribeSSE(
          'course:' + courseId,
          () => schedule(),
          undefined,
          undefined,
          snapshot.event_seq,
        );
        if (snapshot.course_version && snapshot.course_version !== fresh.version) {
          schedule();
        } else if (snapshot.active_operation) {
          schedule(2000);
        }
      } catch (err) {
        if (!disposed) {
          setSyncError((err as Error).message);
          schedule(5000);
        }
      } finally {
        inFlight = false;
        if (queued) {
          queued = false;
          schedule();
        }
      }
    }

    syncNowRef.current = () => schedule(0);
    void sync();
    return () => {
      disposed = true;
      syncNowRef.current = null;
      window.clearTimeout(timer);
      unsubscribe?.();
    };
  }, [courseId, sessionIndex]);

  const refresh = () => {
    if (!courseId) setLoading(true);
    setActionError('');
    void refreshCourses().catch((err) => setSyncError((err as Error).message));
    syncNowRef.current?.();
  };

  async function act(kind: CourseCommand) {
    if (!course || !session || pending || (busy && kind !== 'reset')) return;
    if (kind === 'message' && !draft.trim()) return;
    setActionError('');
    setPending(kind);
    const sameSession = () => selected.current === key;
    const current = () => visible.current && sameSession();
    try {
      if (kind === 'next') {
        const next = await api.startNextSession(courseId);
        if (!current()) return;
        setDetail(next);
        setIndex(next.session_index);
      } else if (kind === 'end') {
        updateCourse(await api.closeCourse(courseId));
      } else if (kind === 'reset') {
        await api.resetSessionLock(courseId, sessionIndex);
      } else {
        await submitOperation(course, session, kind, draft, current);
        if (kind === 'message' && sameSession()) setDraft('');
        if (!current()) return;
        const snapshot = await api.getSessionDetail(courseId, sessionIndex);
        if (current()) setDetail(snapshot);
      }
      if (current()) {
        void refreshCourses().catch(() => {});
        syncNowRef.current?.();
      }
    } catch (err) {
      if (sameSession()) setActionError((err as Error).message);
    } finally {
      if (sameSession()) setPending('');
    }
  }

  const onFocus = useEffectEvent(() => {
    if (!document.hidden) refresh();
  });

  useEffect(() => {
    document.addEventListener('visibilitychange', onFocus);
    return () => document.removeEventListener('visibilitychange', onFocus);
  }, []);

  return {
    courses,
    course,
    sessionIndex,
    session,
    busy,
    pending,
    loading,
    draft,
    setDraft,
    selectCourse,
    setIndex,
    addCourse,
    act,
    refresh,
    error: actionError || syncError || (operation?.status === 'failed' ? operation.error || '操作失败' : ''),
  };
}
