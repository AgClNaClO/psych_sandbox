import { useEffect, useRef, useState } from 'react';
import { api } from '../services/api';
import { isBackdropClick } from '../utils/dialog';
import { normalizeTherapy, therapyNames } from '../utils/display';
import type { Course, TherapyDefinition } from '../types';

export function CreateCourse({
  onCreated,
  onClose,
}: {
  onCreated: (course: Course) => void;
  onClose: () => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [title, setTitle] = useState('我的心理咨询疗程');
  const [therapy, setTherapy] = useState('cbt');
  const [therapies, setTherapies] = useState<TherapyDefinition[]>([]);
  const [roleplay, setRoleplay] = useState(false);
  const [card, setCard] = useState('');
  const [error, setError] = useState('');
  const [creating, setCreating] = useState(false);

  useEffect(() => {
    const element = dialog.current!;
    element.showModal();
    api
      .getTherapies()
      .then(setTherapies)
      .catch((err) => setError((err as Error).message));
    return () => {
      if (element.open) element.close();
    };
  }, []);

  async function submit() {
    if (creating || !title.trim()) return;
    setCreating(true);
    setError('');
    try {
      onCreated(
        await api.createCourse({
          title: title.trim(),
          therapy,
          input_mode: roleplay ? 'roleplay' : 'natural',
          roleplay_card: roleplay ? card : undefined,
        }),
      );
      onClose();
    } catch (err) {
      setError((err as Error).message);
      setCreating(false);
    }
  }

  return (
    <dialog
      ref={dialog}
      className="course-dialog"
      aria-labelledby="course-title"
      closedby={creating ? 'none' : 'any'}
      onCancel={(event) => {
        if (creating) {
          event.preventDefault();
        } else {
          onClose();
        }
      }}
      onClick={(event) => {
        if (!creating && dialog.current && isBackdropClick(dialog.current, event)) {
          onClose();
        }
      }}
    >
      <form
        onSubmit={(event) => {
          event.preventDefault();
          void submit();
        }}
      >
        <h2 id="course-title">新建人工疗程</h2>
        <label className="wb-field">
          疗程标题
          <input
            type="text"
            required
            autoFocus
            value={title}
            onChange={(e) => setTitle(e.target.value)}
          />
        </label>
        <label className="wb-field">
          咨询流派
          <select value={therapy} onChange={(e) => setTherapy(e.target.value)}>
            {therapies.map((item) => (
              <option key={item.therapy} value={item.therapy}>
                {normalizeTherapy(item.therapy).toUpperCase()} · {therapyNames[normalizeTherapy(item.therapy)] ?? item.name}
              </option>
            ))}
          </select>
        </label>
        <fieldset>
          <legend>输入模式</legend>
          <label>
            <input type="radio" name="mode" checked={!roleplay} onChange={() => setRoleplay(false)} /> 自然表达
          </label>
          <label>
            <input type="radio" name="mode" checked={roleplay} onChange={() => setRoleplay(true)} /> 角色扮演
          </label>
        </fieldset>
        {roleplay && (
          <label className="wb-field">
            角色设定卡
            <textarea rows={4} value={card} onChange={(e) => setCard(e.target.value)} />
            <span className="help-text">仅供参与者参考，不会作为咨询师已知事实。</span>
          </label>
        )}
        {error && (
          <p role="alert" className="sim-error">
            {error}
          </p>
        )}
        <div className="course-actions">
          <button className="btn btn-secondary" type="button" disabled={creating} onClick={onClose}>
            取消
          </button>
          <button
            className="btn btn-primary"
            type="submit"
            disabled={creating || !title.trim() || !therapies.length}
          >
            {creating ? '正在创建…' : '确定创建'}
          </button>
        </div>
      </form>
    </dialog>
  );
}
