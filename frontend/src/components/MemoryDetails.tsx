import { useState } from 'react';
import './MemoryDetails.css';

interface Fact { content: string; evidence_session?: number; evidence_turn?: number }
interface Task { text: string; source_session?: number; needs_verification?: boolean }
interface Snapshot {
  known_background?: { facts?: (Fact | string)[] };
  last_homework?: (Task | string)[];
  checklist?: { open_items?: (Task | string)[] };
}

function taskDetail(item: Task | string) {
  if (typeof item === 'string') return { text: item, source: '' };
  const source = item.source_session ? '第 ' + item.source_session + ' 场' : '';
  return { text: item.text, source: [source, item.needs_verification && '待核实'].filter(Boolean).join(' · ') };
}

export function MemoryDetails({ snapshot }: { snapshot: Snapshot }) {
  const [selected, setSelected] = useState<number | null>(null);
  const groups = [
    { label: '已披露证据', entries: (snapshot.known_background?.facts ?? []).map(fact =>
      typeof fact === 'string' ? { text: fact, source: '' } : {
        text: fact.content,
        source: [fact.evidence_session && '第 ' + fact.evidence_session + ' 场',
          fact.evidence_turn != null && '第 ' + fact.evidence_turn + ' 轮'].filter(Boolean).join(' · '),
      }) },
    { label: '开放作业', entries: (snapshot.last_homework ?? []).map(taskDetail) },
    { label: '未完成事项', entries: (snapshot.checklist?.open_items ?? []).map(taskDetail) },
  ];
  const active = selected === null ? null : groups[selected];
  return <>
    <div className="memory-counts">{groups.map((group, index) =>
      <button type="button" key={group.label} aria-expanded={selected === index}
        onClick={() => setSelected(selected === index ? null : index)}>
        <strong>{group.entries.length}</strong><span>{group.label}</span>
      </button>)}</div>
    {active && <section className="memory-detail-list" aria-label={active.label}>
      <h4>{active.label}</h4>
      {active.entries.length ? <ul>{active.entries.map((entry, index) =>
        <li key={index}>{entry.text}{entry.source && <small>{entry.source}</small>}</li>)}</ul>
        : <p>本场暂无{active.label}。</p>}
    </section>}
  </>;
}
