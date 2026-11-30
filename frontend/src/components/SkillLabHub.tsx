import React, { useEffect, useState } from 'react';
import { api } from '../services/api';
import { RunSkillReview } from './RunSkillReview';
import type { RunSummary, TherapyDefinition } from '../types';

interface PublishedSkill {
  meta_id: string;
  stage: string;
  data: { name: string; description: string };
}

export const SkillLabHub: React.FC = () => {
  const [therapies, setTherapies] = useState<TherapyDefinition[]>([]);
  const [selectedTherapy, setSelectedTherapy] = useState<string>('cbt');
  const [skillTreeData, setSkillTreeData] = useState<any>(null);
  const [expandedStage, setExpandedStage] = useState<string | null>('stage1');

  const [runs, setRuns] = useState<RunSummary[]>([]);
  const [selectedRunId, setSelectedRunId] = useState('');
  const [loadError, setLoadError] = useState('');
  const [treeRevision, setTreeRevision] = useState(0);
  const completed = runs.filter(run => run.therapy === selectedTherapy);
  const reviewRun = completed.find(run => run.run_id === selectedRunId) ?? completed[0];

  useEffect(() => {
    let active = true;
    Promise.all([api.getTherapies(), api.getRuns()]).then(([available, history]) => {
      if (!active) return;
      const finished = history.filter(run => run.status === 'completed');
      setRuns(finished);
      setTherapies(available);
      setSelectedTherapy(finished[0]?.therapy ?? available[0]?.therapy ?? 'cbt');
    }).catch((error: Error) => { if (active) setLoadError(error.message); });
    return () => { active = false; };
  }, []);

  useEffect(() => {
    let active = true;
    api.getSkillTree(selectedTherapy).then((data) => {
      if (active) setSkillTreeData(data);
    }).catch(console.error);
    return () => { active = false; };
  }, [selectedTherapy, treeRevision]);

  const activeRelease = skillTreeData?.active_release;
  const publishedSkills = Object.entries<PublishedSkill>(skillTreeData?.overlay_skills ?? {});

  return (
    <div className="three-column-container">
      <div className="column-left">
        <div className="column-header">
          <span>流派</span>
        </div>
        <div className="column-body" style={{ flex: 'none', borderBottom: '1px solid var(--border-color)' }}>
          <label style={{ fontSize: 12, fontWeight: 600, color: 'var(--text-muted)' }}>选择流派</label>
          <select
            style={{ width: '100%', padding: '6px 8px', marginTop: 4, borderRadius: 4, border: '1px solid var(--border-color)' }}
            value={selectedTherapy}
            onChange={(e) => {
              setSkillTreeData(null);
              setSelectedTherapy(e.target.value);
            }}
          >
            {therapies.map((t) => (
              <option key={t.therapy} value={t.therapy}>
                {t.name} ({t.therapy.toUpperCase()})
              </option>
            ))}
          </select>
        </div>

      </div>
      <div className="column-center">
        <div className="column-body">
          <section className="skill-tree-review">
            <h3>技能变更审核</h3>
            {loadError && <p role="alert">{loadError}</p>}
            {reviewRun ? <>
              <label>已完成的实验
                <select value={reviewRun.run_id} onChange={event => setSelectedRunId(event.target.value)}>
                  {completed.map(run => <option key={run.run_id} value={run.run_id}>
                    {run.case_id} · {run.run_id}
                  </option>)}
                </select>
              </label>
              <RunSkillReview key={reviewRun.run_id} runId={reviewRun.run_id}
                onPublished={() => setTreeRevision(current => current + 1)} />
            </> : <p>{therapies.length ? '该流派暂无已完成的实验。' : '正在读取实验列表…'}</p>}
          </section>
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 8 }}>
            <div style={{ fontWeight: 600, fontSize: 13 }}>原始技能树</div>
            {skillTreeData?.raw_tree?.total_meta_count !== undefined && (
              <span className="tag tag-neutral" style={{ fontSize: 10 }}>
                {skillTreeData.raw_tree.total_meta_count} 元技能 / {skillTreeData.raw_tree.total_micro_count} 原子技能
              </span>
            )}
          </div>

          {skillTreeData?.raw_tree?.stages ? (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
              {Object.entries(skillTreeData.raw_tree.stages).map(([sKey, sVal]: [string, any]) => {
                const isExp = expandedStage === sKey;
                return (
                  <div key={sKey} style={{ border: '1px solid var(--border-color)', borderRadius: 6, overflow: 'hidden' }}>
                    <div
                      onClick={() => setExpandedStage(isExp ? null : sKey)}
                      style={{
                        padding: '8px 12px',
                        background: isExp ? 'var(--bg-subtle)' : '#fff',
                        cursor: 'pointer',
                        display: 'flex',
                        justifyContent: 'space-between',
                        alignItems: 'center',
                        fontSize: 12,
                        fontWeight: 600,
                      }}
                    >
                      <span>{sVal.title}</span>
                      <span style={{ fontSize: 11, color: 'var(--text-muted)' }}>
                        {sVal.meta_count} 元 / {sVal.micro_count} 原子 {isExp ? '▲' : '▼'}
                      </span>
                    </div>

                    {isExp && (
                      <div style={{ padding: '8px 12px', background: '#fafafa', borderTop: '1px solid var(--border-color)', maxHeight: 220, overflowY: 'auto' }}>
                        <div style={{ fontSize: 11, color: 'var(--text-muted)', marginBottom: 6 }}>
                          核心元技能列表
                        </div>
                        <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
                          {Object.entries(sVal.meta_skills || {}).slice(0, 30).map(([mId, mObj]: [string, any]) => (
                            <div
                              key={mId}
                              style={{
                                padding: '4px 8px',
                                background: '#fff',
                                border: '1px solid #e2e8f0',
                                borderRadius: 4,
                                fontSize: 11,
                              }}
                            >
                              <div style={{ display: 'flex', justifyContent: 'space-between' }}>
                                <strong style={{ color: 'var(--primary)' }}>[{mId}] {mObj.skill_name}</strong>
                              </div>
                              {mObj.skill_description && (
                                <div style={{ color: 'var(--text-muted)', marginTop: 2, fontSize: 10 }}>
                                  {mObj.skill_description.slice(0, 50)}...
                                </div>
                              )}
                            </div>
                          ))}
                        </div>
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          ) : skillTreeData?.raw_tree ? (
            <div style={{ fontSize: 12, color: 'var(--text-muted)', background: 'var(--bg-subtle)', padding: 12, borderRadius: 6, maxHeight: 300, overflowY: 'auto' }}>
              <pre style={{ margin: 0, fontFamily: 'monospace', fontSize: 11, whiteSpace: 'pre-wrap' }}>
                {JSON.stringify(skillTreeData.raw_tree, null, 2).slice(0, 1500)}...
              </pre>
            </div>
          ) : (
            <div style={{ padding: 16, textAlign: 'center', color: 'var(--text-muted)', fontSize: 12, background: 'var(--bg-subtle)', borderRadius: 6 }}>
              加载原始技能树中...
            </div>
          )}
        </div>
      </div>

      <aside className="column-right">
        <div className="column-header"><span>当前发布的技能变更</span></div>
        <div className="column-body">
          {activeRelease && <p>{activeRelease.name} · {activeRelease.release_id}</p>}
          {publishedSkills.length === 0 && <p>该流派暂无已发布的技能变更。</p>}
          {publishedSkills.map(([skillId, skill]) => (
            <details className="skill-review-item" key={skillId}>
              <summary>{skill.data.name}</summary>
              <div className="skill-review-body">
                <p>{skill.data.description}</p>
                <small>{skill.meta_id} · {skill.stage}</small>
              </div>
            </details>
          ))}
        </div>
      </aside>
    </div>
  );
};
