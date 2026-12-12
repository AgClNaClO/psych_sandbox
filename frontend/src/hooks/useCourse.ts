import { useEffect, useEffectEvent, useLayoutEffect, useRef, useState } from 'react';
import { api, subscribeSSE } from '../services/api';
import type { Course, CourseSessionDetail } from '../types';
import { submitOperation, type CourseAction } from '../utils/course';

export function useCourse() {
  const [courses, setCourses] = useState<Course[]>([]);
  const [courseId, setCourseId] = useState('');
  const [index, setIndex] = useState<number | null>(null);
  const [detail, setDetail] = useState<CourseSessionDetail | null>(null);
  const [syncError, setSyncError] = useState('');
  const [actionError, setActionError] = useState('');
  const [pending, setPending] = useState('');
  const [loading, setLoading] = useState(true);
  const [revision, setRevision] = useState(0);
  const [draft, setDraft] = useState('');
  const course = courses.find(item => item.course_id === courseId);
  const sessionIndex = index ?? course?.current_session ?? 1;
  const session = detail?.course_id === courseId && detail.session_index === sessionIndex ? detail : null;
  const key = courseId + '/' + sessionIndex;
  const selected = useRef(key);
  const visible = useRef(false);
  const busy = !!pending || !!session?.active_operation;
  const operation = session?.last_operation;

  useLayoutEffect(() => {
    selected.current = key;
    visible.current = true;
    return () => { visible.current = false; };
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
    setCourses(items => items.map(item => item.course_id === fresh.course_id && fresh.version >= item.version
      ? fresh : item));
  }

  function addCourse(created: Course) {
    setCourses(items => [created, ...items]);
    selectCourse(created.course_id);
  }

  useEffect(() => {
    if (courseId) return;
    let active = true;
    api.getCourses().then(items => {
      if (!active) return;
      setSyncError('');
      setCourses(items);
      setLoading(false);
      setCourseId(items[0]?.course_id ?? '');
    }).catch(error => {
      if (active) { setSyncError(error.message); setLoading(false); }
    });
    return () => { active = false; };
  }, [courseId, revision]);

  // Coalesce event bursts. A session snapshot contains its matching SSE cursor.
  // Keep only one refresh in flight and discard the entire result on navigation.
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
      if (inFlight) { queued = true; return; }
      inFlight = true;
      try {
        const [fresh, snapshot] = await Promise.all([api.getCourse(courseId), api.getSessionDetail(courseId, sessionIndex)]);
        if (disposed) return;
        updateCourse(fresh);
        setDetail(snapshot);
        setSyncError('');
        unsubscribe ??= subscribeSSE('course:' + courseId, () => schedule(), undefined, undefined, snapshot.event_seq);
        // Another tab may advance the course between the two reads.
        if (snapshot.course_version && snapshot.course_version !== fresh.version) schedule();
        else if (snapshot.active_operation) schedule(2000);
      } catch (error) {
        if (!disposed) {
          setSyncError((error as Error).message);
          schedule(5000);
        }
      } finally {
        inFlight = false;
        if (queued) { queued = false; schedule(); }
      }
    }
    void sync();
    return () => { disposed = true; window.clearTimeout(timer); unsubscribe?.(); };
  }, [courseId, sessionIndex, revision]);

  const refresh = () => {
    if (!courseId) setLoading(true);
    setActionError('');
    setRevision(value => value + 1);
  };
  async function act(kind: CourseAction | 'next' | 'end' | 'reset') {
    if (!course || !session || pending || (busy && kind !== 'reset')) return;
    if (kind === 'message' && !draft.trim()) return;
    if (kind === 'close' && !window.confirm('结束本场会谈并开始会后整理、自评与下一场规划？')) return;
    if (kind === 'end' && !window.confirm('确定结束整个疗程？系统将记录为参与者主动结束。')) return;
    if (kind === 'reset' && !window.confirm('解除锁定会取消当前操作，确定继续？')) return;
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
        // Keep controls locked until a post-submit snapshot is available.
        const snapshot = await api.getSessionDetail(courseId, sessionIndex);
        if (current()) setDetail(snapshot);
      }
    } catch (error) {
      if (sameSession()) setActionError((error as Error).message);
    } finally {
      if (sameSession()) setPending('');
      if (current()) setRevision(value => value + 1);
    }
  }

  const onFocus = useEffectEvent(() => { if (!document.hidden) refresh(); });
  useEffect(() => {
    document.addEventListener('visibilitychange', onFocus);
    return () => document.removeEventListener('visibilitychange', onFocus);
  }, []);

  return {
    courses, course, sessionIndex, session, busy, pending, loading, draft, setDraft,
    selectCourse, setIndex, addCourse, act, refresh,
    error: actionError || syncError || (operation?.status === 'failed' ? operation.error || '操作失败' : ''),
  };
}
