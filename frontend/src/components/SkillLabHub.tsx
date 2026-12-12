import { useEffect, useMemo, useState } from 'react';
import { BookOpen, GitBranch, Layers, Search, Check } from 'lucide-react';
import { api } from '../services/api';
import { RunSkillReview } from './RunSkillReview';
import { Workspace } from './Workspace';
import { normalizeTherapy, stageName, therapyNames } from '../utils/display';
import { skillGroups } from '../utils/skillTree';
import type { RunSummary, SkillStage, SkillTree, TherapyDefinition } from '../types';
import './SkillLabHub.css';

function StageList({ stage }: { stage: SkillStage }) {
  const [query, setQuery] = useState('');
  const groups = useMemo(() => skillGroups(stage, query), [stage, query]);
  return <>
    <label className="search-field"><Search size={15} />
      <input type="search" aria-label="搜索当前阶段的技能" placeholder="搜索元技能、原子技能、说明或编号"
        value={query} onChange={event => setQuery(event.target.value)} />
    </label>
    <p className="help-text" role="status">当前显示 {groups.length} 组 · {groups.reduce((n, group) => n + group.items.length, 0)} 项原子技能</p>
    {groups.map(group => <details className="skill-group" key={group.id}>
      <summary><strong>{group.skill.skill_name}</strong> <small>{group.id && '#' + group.id} · {group.items.length ? group.items.length + ' 项' : '分组说明'}</small></summary>
      {!!group.path?.length && <p className="skill-path">{group.path.join(' / ')}</p>}
      {group.skill.skill_description && <p>{group.skill.skill_description}</p>}
      {group.items.map(([id, node]) => <article key={id}>
        <h4>{node.skill_name} <small>#{id}</small></h4>
        <p>{node.skill_description}</p>
        {node.when_to_use && <p><b>适用时机</b>　{node.when_to_use}</p>}
        {node.trigger && <p><b>触发条件</b>　{node.trigger}</p>}
      </article>)}
    </details>)}
    {!groups.length && <div className="wb-empty">本阶段没有匹配的技能。</div>}
  </>;
}

export function SkillLabHub() {
  const [therapies, setTherapies] = useState<TherapyDefinition[]>([]);
  const [therapy, setTherapy] = useState('');
  const [tree, setTree] = useState<SkillTree | null>(null);
  const [stageId, setStageId] = useState('stage1');
  const [runs, setRuns] = useState<RunSummary[]>([]);
  const [selectedRunId, setSelectedRunId] = useState('');
  const [loadError, setLoadError] = useState('');
  const [treeError, setTreeError] = useState('');
  const [revision, setRevision] = useState(0);
  const [retry, setRetry] = useState(0);
  const [review, setReview] = useState(false);
  const completed = runs.filter(run => normalizeTherapy(run.therapy) === normalizeTherapy(therapy));
  const reviewRun = completed.find(run => run.run_id === selectedRunId) ?? completed[0];
  const current = tree?.therapy === therapy ? tree : null;
  const stages = current?.raw_tree.stages;
  const stage = stages?.[stageId] ?? Object.values(stages ?? {})[0];

  useEffect(() => {
    let active = true;
    Promise.all([api.getTherapies(), api.getRuns()]).then(([available, history]) => {
      if (!active) return;
      const finished = history.filter(run => run.status === 'completed');
      setRuns(finished);
      setTherapies(available);
      const latestCode = normalizeTherapy(finished[0]?.therapy);
      const latest = available.find(item => normalizeTherapy(item.therapy) === latestCode);
      setTherapy(latest?.therapy ?? available[0]?.therapy ?? '');
      setLoadError('');
    }).catch((error: Error) => { if (active) setLoadError(error.message); });
    return () => { active = false; };
  }, [retry]);

  useEffect(() => {
    if (!therapy) return;
    let active = true;
    api.getSkillTree(therapy).then(data => {
      if (active) setTree(data);
    }).catch((error: Error) => { if (active) setTreeError(error.message); });
    return () => { active = false; };
  }, [therapy, revision]);

  function reloadTree() {
    setTreeError('');
    setTree(null);
    setRevision(n => n + 1);
  }

  const release = current?.active_release;
  const published = Object.entries(current?.overlay_skills ?? {});
  const title = therapies.find(item => item.therapy === therapy)?.name;
  if (loadError) return <div className="wb-empty" role="alert">{loadError}
    <button className="btn btn-secondary" onClick={() => setRetry(n => n + 1)}>重新加载</button></div>;

  return <Workspace className="skills-workspace" labels={['流派', '技能与审核', '发布记录']}>
    <aside className="column-left">
      <div className="column-header"><h2><Layers size={17} />咨询流派</h2></div>
      <div className="column-body">
        {therapies.map(item => <button key={item.therapy} aria-pressed={therapy === item.therapy}
          className="therapy-option" onClick={() => {
            if (therapy !== item.therapy) { setTreeError(''); setTree(null); setTherapy(item.therapy); setStageId('stage1'); }
          }}>
          <span>{normalizeTherapy(item.therapy).toUpperCase()}</span>
          <strong>{therapyNames[normalizeTherapy(item.therapy)] ?? item.name}</strong>
          {therapy === item.therapy && <Check size={15} />}
        </button>)}
        {current && <div className="tree-total">
          <strong>原始技能树</strong>
          <p>{current.raw_tree.total_meta_count} 个元技能 · {current.raw_tree.total_micro_count} 个原子技能</p>
          <p>已完成实验 {completed.length} 次</p>
        </div>}
      </div>
    </aside>
    <section className="column-center">
      <div className="column-header">
        <h2><GitBranch size={17} />{title ?? '技能树'}</h2>
        <div className="skill-mode">
          <button aria-pressed={!review} onClick={() => setReview(false)}>原始技能树</button>
          <button aria-pressed={review} onClick={() => setReview(true)}>技能变更审核</button>
        </div>
      </div>
      <div className="column-body" key={therapy + String(review)}>
        {review ? <section className="skill-tree-review">
          {reviewRun ? <>
            <label>已完成的实验
              <select value={reviewRun.run_id} onChange={event => setSelectedRunId(event.target.value)}>
                {completed.map(run => <option key={run.run_id} value={run.run_id}>
                  {run.case_id} · {run.run_id}
                </option>)}
              </select>
            </label>
            <RunSkillReview key={reviewRun.run_id} runId={reviewRun.run_id}
              onPublished={reloadTree} />
          </> : <div className="wb-empty">该流派暂无已完成的实验。</div>}
        </section> : treeError ? <div className="wb-empty" role="alert">{treeError}
          <button className="btn btn-secondary" onClick={reloadTree}>重试</button></div>
          : !current ? <p role="status">正在读取技能树…</p>
          : stages && stage ? <>
            <div className="skill-stages">
              {Object.entries(stages).map(([id, value]) => <button key={id} aria-pressed={value === stage}
                onClick={() => setStageId(id)}>
                <strong>{value.title.split(' (')[0]}</strong>
                <small><span>{value.meta_count} 元技能</span><span>{value.micro_count} 原子技能</span></small>
              </button>)}
            </div>
            <StageList key={stageId} stage={stage} />
          </> : <pre className="skill-raw">{JSON.stringify(current.raw_tree, null, 2)}</pre>}
      </div>
    </section>
    <aside className="column-right">
      <div className="column-header"><h2><BookOpen size={17} />当前发布的技能变更</h2></div>
      <div className="column-body">
        {treeError ? <p role="alert">{treeError}</p> : !current ? <p>正在读取发布信息…</p> : <>
          {release && <p>{release.name} · {release.release_id}</p>}
          {!published.length && <p>该流派暂无已发布的技能变更。</p>}
          {published.map(([id, skill]) => <details className="skill-review-item" key={id}>
            <summary>{skill.data.name}</summary>
            <div className="skill-review-body">
              <p>{skill.data.description}</p>
              <small>{skill.meta_id} · {stageName(skill.stage)}</small>
            </div>
          </details>)}
        </>}
      </div>
    </aside>
  </Workspace>;
}
