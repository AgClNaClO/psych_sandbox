import { BookOpen, Brain, ChevronDown, History, MessageSquare, ShieldCheck, X } from 'lucide-react';
import type { HolisticReportSummary, ProjectedSession, ProjectedTurn } from '../types';
import { formatScore, stageName } from '../utils/display';
import { MemoryDetails } from './MemoryDetails';

interface ScaleBadge {
  label: string;
  score: number;
  role: string;
}

interface RunInspectorPanelProps {
  selectedRunId: string | null;
  currentSession: ProjectedSession | undefined;
  currentTurn: ProjectedTurn | undefined;
  report: (HolisticReportSummary & { holistic_score?: number; client_score?: number }) | null | undefined;
  scales: ScaleBadge[];
  onCloseMobile: () => void;
}

export function RunInspectorPanel({
  selectedRunId,
  currentSession,
  currentTurn,
  report,
  scales,
  onCloseMobile,
}: RunInspectorPanelProps) {
  return (
    <aside id="simulation-inspector" className="column-right sim-inspector" aria-label="分析与督导">
      <div className="sim-panel-heading">
        <span className="panel-heading-icon inspector-icon">
          <ShieldCheck size={18} aria-hidden="true" />
        </span>
        <div>
          <h2>分析与督导</h2>
          <p>规划、证据与全疗程评估</p>
        </div>
        <button
          type="button"
          className="icon-button inspector-close"
          aria-label="关闭分析与督导"
          onClick={onCloseMobile}
        >
          <X size={17} aria-hidden="true" />
        </button>
      </div>
      <div className="column-body sim-inspector-body">
        {report && (
          <section className="supervision-card" aria-label="整体督导报告">
            <div className="insight-card-title">
              <ShieldCheck size={15} aria-hidden="true" />
              <h3>整体督导报告</h3>
              <span className="small-label">全疗程</span>
            </div>
            <div className="supervision-scores">
              <div>
                <span>咨询师总督导分</span>
                <p>
                  <strong>{formatScore(report.holistic_score ?? report.counselor_overall)}</strong>
                  <span>/ 10</span>
                </p>
              </div>
              <div>
                <span>来访者评定</span>
                <p>
                  <strong>{formatScore(report.client_score ?? report.client_overall)}</strong>
                  <span>/ 10</span>
                </p>
              </div>
            </div>
            {scales.length > 0 && (
              <div className="scale-scores">
                {scales.map((scale, index) => (
                  <span key={index} className={`scale-score ${scale.role}`}>
                    <span>{scale.label}</span>
                    <strong>{formatScore(scale.score)}</strong>
                  </span>
                ))}
              </div>
            )}
            <details className="supervision-summary">
              <summary>
                评估摘要
                <ChevronDown size={13} aria-hidden="true" />
              </summary>
              <p>{report.summary || '暂无评估摘要。'}</p>
            </details>
            <div className="supervision-source">
              PsychEvalSupervisor<span>· 完整轨迹后评分</span>
            </div>
          </section>
        )}

        <section className="insight-card turn-insight" aria-label="轮次决策">
          <div className="insight-card-title">
            <Brain size={15} aria-hidden="true" />
            <h3>
              {currentTurn
                ? `轮次 ${String(currentTurn.turn_index).padStart(2, '0')} · 决策依据`
                : '咨询师决策依据'}
            </h3>
          </div>
          {currentTurn ? (
            <>
              {currentTurn.counselor_plan_summary && (
                <div className="planning-summary">
                  <h4>规划与评估摘要</h4>
                  <p>{currentTurn.counselor_plan_summary}</p>
                </div>
              )}
              {!!currentTurn.chosen_skills?.length && (
                <div className="selected-skill-list">
                  {currentTurn.chosen_skills.map((skill) => (
                    <span className="tag tag-info" key={skill}>
                      {skill}
                    </span>
                  ))}
                </div>
              )}
              <h4 className="evidence-heading">技能与证据原文</h4>
              {currentTurn.skill_evidence?.length ? (
                currentTurn.skill_evidence.map((evidence, index) => (
                  <div className="skill-evidence" key={index}>
                    <strong>{evidence.skill_id}</strong>
                    <blockquote>{evidence.evidence_quote}</blockquote>
                    <p>{evidence.reason}</p>
                  </div>
                ))
              ) : (
                <p className="insight-muted">本轮未记录技能依据。</p>
              )}
            </>
          ) : (
            <div className="decision-placeholder">
              <div>
                <MessageSquare size={20} strokeWidth={1.5} aria-hidden="true" />
              </div>
              <p>选择对话中的「查看决策」</p>
              <span>查看该轮规划、技能与证据原文</span>
            </div>
          )}
        </section>

        {currentSession?.plan && (
          <details className="insight-card insight-details" open>
            <summary>
              <BookOpen size={15} aria-hidden="true" />
              <h3>会谈计划</h3>
              <ChevronDown size={14} aria-hidden="true" />
            </summary>
            <div className="plan-stage">
              当前阶段
              <span className="tag tag-neutral">{stageName(currentSession.plan.stage ?? '')}</span>
            </div>
            <h4>本场目标</h4>
            <ul className="plan-objectives">
              {currentSession.plan.objectives?.map((objective: string, index: number) => (
                <li key={index}>{objective}</li>
              ))}
            </ul>
          </details>
        )}

        {currentSession?.memory_snapshot && (
          <details className="insight-card insight-details" open>
            <summary>
              <History size={15} aria-hidden="true" />
              <h3>允许记忆</h3>
              <ChevronDown size={14} aria-hidden="true" />
            </summary>
            <MemoryDetails
              key={String(selectedRunId) + '-' + currentSession.session_index}
              snapshot={currentSession.memory_snapshot as never}
            />
          </details>
        )}

        {!report && (
          <div className="supervision-pending">
            <ShieldCheck size={16} aria-hidden="true" />
            <p>
              整体督导在完整轨迹结束后评分。
              <br />
              已有报告会显示在这里。
            </p>
          </div>
        )}
      </div>
    </aside>
  );
}
