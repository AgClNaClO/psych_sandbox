import { useEffect, useMemo, useState, type FormEvent } from 'react';
import { Play, RotateCcw, Search } from 'lucide-react';
import { api } from '../services/api';
import type { CaseSummary, SimulationJobPayload } from '../types';
import { normalizeTherapy, therapyNames } from '../utils/display';

interface Props {
  cases: CaseSummary[];
  onCasesLoaded: (cases: CaseSummary[]) => void;
  onStart: (payload: SimulationJobPayload) => void;
  ready: boolean;
  loading: boolean;
  simulationBusy: boolean;
  error: string | null;
}

export function SimulationConfig({ cases, onCasesLoaded, onStart, ready, loading, simulationBusy, error }: Props) {
  const [casesLoading, setCasesLoading] = useState(true);
  const [casesError, setCasesError] = useState<string | null>(null);
  const [casesLoadAttempt, setCasesLoadAttempt] = useState(0);
  const [defaultsAttempt, setDefaultsAttempt] = useState(0);
  const [defaultsError, setDefaultsError] = useState('');
  const [selectedCaseId, setSelectedCaseId] = useState<string>('');
  const [therapyFilter, setTherapyFilter] = useState<string>('all');
  // Keep drafts as text so clearing a field or typing 0 does not rewrite it.
  // The form validates required integer ranges before creating a new job.
  const [sessionCount, setSessionCount] = useState('3');
  const [seed, setSeed] = useState('42');
  const [maxTurns, setMaxTurns] = useState('20');
  const [individualLimits, setIndividualLimits] = useState(false);
  const [turnLimits, setTurnLimits] = useState<string[]>([]);
  const [rftEnabled, setRftEnabled] = useState(false);
  const [candidates, setCandidates] = useState('3');
  const sessionFieldCount = Number.isInteger(Number(sessionCount))
    ? Math.min(100, Math.max(0, Number(sessionCount))) : 0;
  const [defaultsReady, setDefaultsReady] = useState(false);

  const [search, setSearch] = useState('');
  const [limitSource, setLimitSource] = useState<'uniform' | 'individual' | 'legacy'>('uniform');

  useEffect(() => {
    let cancelled = false;
    if (defaultsReady) return;
    api.getSimulationDefaults().then((data) => {
      if (cancelled) return;
      setDefaultsError('');
      setSessionCount(String(data.session_count));
      setSeed(String(data.seed));
      setTurnLimits(data.session_turn_limits.map(String));
      setIndividualLimits(data.session_turn_limits.length > 0);
      setLimitSource(data.legacy ? 'legacy' : data.session_turn_limits.length ? 'individual' : 'uniform');
      setMaxTurns(String(data.max_turns_per_session));
      setRftEnabled(data.rft.enabled);
      setCandidates(String(data.rft.candidates));
      setDefaultsReady(true);
    }).catch((error: Error) => { if (!cancelled) setDefaultsError(error.message); });
    return () => { cancelled = true; };
  }, [defaultsReady, defaultsAttempt]);

  useEffect(() => {
    let cancelled = false;
    if (cases.length) return;
    api.getCases().then((data) => {
      if (cancelled) return;
      setCasesLoading(false);
      onCasesLoaded(data);
      setCasesError(null);
    }).catch((error: Error) => {
      if (!cancelled) { setCasesError(error.message); setCasesLoading(false); }
    });
    return () => { cancelled = true; };
  }, [casesLoadAttempt, cases.length, onCasesLoaded]);

  const groupedCases = useMemo(() => Object.keys(therapyNames).map(id => ({
    id, name: therapyNames[id], items: cases.filter(item => normalizeTherapy(item.therapy) === id),
  })), [cases]);
  const matches = useMemo(() => {
    const query = search.trim().toLowerCase();
    return groupedCases.flatMap(({ id, name, items }) => {
      if (therapyFilter !== 'all' && therapyFilter !== id) return [];
      const filtered = query ? items.filter(item =>
        [item.case_id, item.title].some(value => value.toLowerCase().includes(query))) : items;
      return filtered.length ? [{ id, name, items: filtered }] : [];
    });
  }, [groupedCases, search, therapyFilter]);
  const caseId = matches.some(group => group.items.some(item => item.case_id === selectedCaseId))
    ? selectedCaseId : matches[0]?.items[0]?.case_id;
  const options = useMemo(() => matches.map(({ id, name, items }) =>
    <optgroup key={id} label={`${id.toUpperCase()} · ${name}`}>
      {items.map(item => <option key={item.case_id} value={item.case_id}>[{id.toUpperCase()}] {item.title} ({item.case_id})</option>)}
    </optgroup>), [matches]);
  const disabled = !ready || loading || simulationBusy || !defaultsReady || casesLoading || !!casesError || !caseId;

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (disabled || !caseId) return;
    // An explicit uniform setting must override any per-session YAML limits.
    const limits = individualLimits || limitSource !== 'uniform'
      ? Array.from({ length: sessionFieldCount }, (_, i) => Number(individualLimits ? turnLimits[i] ?? maxTurns : maxTurns))
      : undefined;
    onStart({
      case_id: caseId, session_count: Number(sessionCount), seed: Number(seed),
      max_turns_per_session: Number(maxTurns), session_turn_limits: limits,
      rft: { enabled: rftEnabled, ...(rftEnabled ? { candidates: Number(candidates) } : {}) },
    });
  }

  return <form className="sim-config" aria-label="新建仿真实验" onSubmit={submit}>
    <fieldset className="sim-config-fields" disabled={!defaultsReady}>
      {limitSource === 'legacy' && <p className="field-help" role="status">
        后端待重启，暂用 3 场、种子 42 作为初始值。重启工作台后将读取项目配置。
      </p>}
      {defaultsError && <div className="sim-error" role="alert">默认配置读取失败 · {defaultsError}</div>}
      <div className="sim-field therapy-filter-field">
        <div className="field-label-row"><label htmlFor="therapy-filter">案例库</label>
          <span aria-live="polite">{casesLoading ? '正在加载…' : casesError ? '加载失败' : `${cases.length} 个案例`}</span>
        </div>
        <select id="therapy-filter" value={therapyFilter} disabled={casesLoading || !!casesError}
          onChange={event => { setTherapyFilter(event.target.value); setSearch(''); }}>
          <option value="all">全部流派</option>
          {groupedCases.map(({ id, name, items }) => <option key={id} value={id}>
            {id.toUpperCase()} · {name}（{casesLoading || casesError ? '—' : items.length}）
          </option>)}
        </select>
      </div>
      <div className="sim-field">
        <div className="field-label-row">
          <label htmlFor="simulation-case">来访者案例</label>
          <label className="search-field case-search"><Search size={13} />
            <input type="search" aria-label="搜索案例姓名或编号" placeholder="搜索姓名或编号"
              disabled={casesLoading || !!casesError} value={search} onChange={event => setSearch(event.target.value)}
              onKeyDown={event => {
                if (event.key === 'Enter' && !event.nativeEvent.isComposing) event.preventDefault();
              }} />
          </label>
        </div>
        <select id="simulation-case" value={caseId ?? ''} disabled={casesLoading || !!casesError || !caseId}
          aria-describedby={casesError ? 'case-library-error' : undefined} onChange={event => setSelectedCaseId(event.target.value)}>
          {!caseId && <option value="">{casesLoading ? '正在加载案例…' : casesError ? '案例库加载失败'
            : search ? '没有匹配的案例' : '暂无可用案例'}</option>}
          {options}
        </select>
        {casesError && <div id="case-library-error" className="sim-error case-library-error" role="alert">
          <p>案例库加载失败：{casesError}</p>
          <button type="button" className="btn btn-secondary" onClick={() => {
            setCasesLoading(true);
            setCasesError(null);
            setCasesLoadAttempt((previous) => previous + 1);
          }}><RotateCcw size={12} />重新加载</button>
        </div>}
      </div>
      <div className="sim-field-grid">
        <div className="sim-field">
          <label htmlFor="session-count">会谈次数</label>
          <input id="session-count" type="number" required min={1} max={100} step={1} value={sessionCount}
            onChange={(event) => setSessionCount(event.target.value)} />
        </div>
        <div className="sim-field">
          <label htmlFor="simulation-seed">随机种子</label>
          <input id="simulation-seed" type="number" required step={1} value={seed} onChange={(event) => setSeed(event.target.value)} />
        </div>
      </div>
      <div className="sim-field turn-limit-field">
        <div className="field-label-row"><label htmlFor="max-turns">每场轮数上限</label><span>1–50 轮</span></div>
        <input id="max-turns" aria-label="每场轮数上限" type="number" required min={1} max={50} step={1} value={maxTurns}
          onChange={(event) => setMaxTurns(event.target.value)} />
        <p className="field-help">咨询师可根据会谈进展提前结束。</p>
      </div>
      <label className="check-field">
        <input type="checkbox" checked={individualLimits} onChange={(event) => setIndividualLimits(event.target.checked)} />逐场设置轮数上限
      </label>
      {individualLimits && <div className="session-limit-list">
        {Array.from({ length: sessionFieldCount }, (_, index) => <label key={index}>第 {index + 1} 场
          <input aria-label={`第${index + 1}场轮数上限`} type="number" required min={1} max={50} step={1} value={turnLimits[index] ?? maxTurns}
            onChange={(event) => setTurnLimits((previous) => {
              const next = [...previous];
              next[index] = event.target.value;
              return next;
            })} />
        </label>)}
      </div>}
      <div className="rft-setting">
        <label className="check-field"><input type="checkbox" checked={rftEnabled} onChange={(event) => setRftEnabled(event.target.checked)} />
          <span>RFT 会谈候选选优</span><span className="small-label">可选</span>
        </label>
        {rftEnabled && <>
          <div className="rft-candidates"><label htmlFor="rft-candidates">每场候选数</label>
            <input id="rft-candidates" aria-label="RFT候选数" type="number" required min={2} max={32} step={1} value={candidates}
              onChange={(event) => setCandidates(event.target.value)} />
          </div>
          <p className="field-help">候选评分选优会增加 API 费用与耗时。</p>
        </>}
      </div>
    </fieldset>
    {defaultsError && <button type="button" className="btn btn-secondary" onClick={() => { setDefaultsError(''); setDefaultsAttempt(n => n + 1); }}>重新加载配置</button>}
    <button type="submit" className="btn btn-primary start-simulation" disabled={disabled}>
      {loading ? <RotateCcw size={15} className="animate-spin" /> : <Play size={15} />}
      {loading ? '正在提交…' : simulationBusy ? '实验进行中' : '启动后台实验'}
    </button>
    {error && <div className="sim-error" role="alert">{error}</div>}
  </form>;
}
