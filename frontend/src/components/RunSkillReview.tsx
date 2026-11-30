import { useEffect, useState } from 'react';
import { GitBranch } from 'lucide-react';
import { api } from '../services/api';
import type { RunSkillSuggestion, SkillReviewDecision, SuggestedSkill } from '../types';

const statusLabels = {
  pending: '待审核', accepted: '已采纳', rejected: '已拒绝', skipped: '无需修改', failed: '提取或对比失败',
};

const stageLabels: Record<string, string> = {
  case_conceptualization: '概念化', core_intervention: '核心干预', consolidation: '巩固',
};

function SkillDefinition({ label, skill }: { label: string; skill: SuggestedSkill }) {
  return <div className="skill-review-definition">
    <h5>{label} · {skill.name}</h5>
    <p>{skill.description}</p>
    <dl>
      <dt>适用时机</dt><dd>{skill.when_to_use || '未记载'}</dd>
      <dt>触发条件</dt><dd>{skill.triggers.join('、') || '未记载'}</dd>
      <dt>禁忌</dt><dd>{skill.contraindications.join('、') || '未记载'}</dd>
    </dl>
  </div>;
}

function ReviewItem({ item, onDecision }: {
  item: RunSkillSuggestion;
  onDecision: (decision: SkillReviewDecision) => Promise<void>;
}) {
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  const action = item.action === 'append' ? '新增技能' : item.action === 'merge' ? '合并并修改技能' : '';
  const stage = item.after?.stages[0];

  async function decide(decision: SkillReviewDecision) {
    setSaving(true);
    setError('');
    try {
      await onDecision(decision);
    } catch (exc) {
      setError((exc as Error).message);
    } finally {
      setSaving(false);
    }
  }

  return <details className="skill-review-item">
    <summary>
      <span>{'第 ' + item.session_index + ' 场 · ' + item.suggestion_index + ' · ' + (item.after?.name ?? statusLabels[item.status])}</span>
      {item.after && <span className="tag tag-neutral">{statusLabels[item.status]}</span>}
    </summary>
    <div className="skill-review-body">
      {action && <h4>{action}{stage && ' · ' + (stageLabels[stage] ?? stage)}</h4>}
      <small>RFT 胜出候选 {item.winner_index}{item.meta_skill_id && ' · 父元技能 ' + item.meta_skill_id}</small>
      <p>{item.reason}</p>
      {item.before && <SkillDefinition label="修改前" skill={item.before} />}
      {item.after && <SkillDefinition label={item.before ? '修改后' : '拟新增'} skill={item.after} />}
      {!!item.evidence.length && <div className="skill-evidence">
        <strong>胜出候选的来访者原话</strong>
        {item.evidence.map((quote, index) => <blockquote key={index}>{quote.text}</blockquote>)}
      </div>}
      {item.release_id && <small>已发布技能版本 {item.release_id}</small>}
      {item.status === 'pending' && <div className="skill-review-actions">
        <button type="button" className="btn btn-primary" disabled={saving}
          onClick={() => void decide('accepted')}>采纳并发布</button>
        <button type="button" className="btn btn-secondary" disabled={saving}
          onClick={() => void decide('rejected')}>拒绝</button>
        {saving && <small role="status">正在保存…</small>}
      </div>}
      {error && <p className="skill-review-error" role="alert">{error}</p>}
    </div>
  </details>;
}

export function RunSkillReview({ runId, onPublished }: { runId: string; onPublished: () => void }) {
  const [items, setItems] = useState<RunSkillSuggestion[] | null>(null);
  const [error, setError] = useState('');
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    let active = true;
    api.getRunSkillSuggestions(runId).then((data) => {
      if (active) setItems(data);
    }).catch((exc: Error) => {
      if (active) setError(exc.message);
    });
    return () => { active = false; };
  }, [runId, attempt]);

  async function decide(target: RunSkillSuggestion, decision: SkillReviewDecision) {
    const updated = await api.decideRunSkillSuggestion(runId, target.session_index, target.suggestion_index, decision);
    if (decision === 'accepted') onPublished();
    setItems((current) => current?.map((item) => item.session_index === updated.session_index && item.suggestion_index === updated.suggestion_index ? updated : item) ?? null);
  }

  if (!error && !items) return <p>正在读取技能建议…</p>;
  if (!error && items?.length === 0) return <p>本次实验没有技能审核记录。</p>;
  const pending = items?.filter((item) => item.status === 'pending').length ?? 0;

  return <section className="insight-card skill-review" aria-label="技能变更审核">
    <div className="insight-card-title">
      <GitBranch size={15} /><strong>共 {items?.length ?? 0} 条记录</strong>
      {pending > 0 && <span className="small-label">{pending} 项待审核</span>}
    </div>
    {error ? <div>
      <p className="skill-review-error" role="alert">{error}</p>
      <button className="btn btn-secondary" onClick={() => { setError(''); setAttempt((current) => current + 1); }}>重试</button>
    </div> : <>
      {pending > 0 && <p className="insight-muted">逐条查看并决定。采纳后的版本供后续新实验使用。</p>}
      {items?.map((item) => <ReviewItem key={item.session_index + '-' + item.suggestion_index} item={item}
        onDecision={(decision) => decide(item, decision)} />)}
    </>}
  </section>;
}
