import React, { Activity, useEffect, useState } from 'react';
import { SimulationHub } from './components/SimulationHub';
import { InteractiveChatHub } from './components/InteractiveChatHub';
import { SkillLabHub } from './components/SkillLabHub';
import { EvaluationHub } from './components/EvaluationHub';
import { subscribeSSE } from './services/api';
import { parseTabFromHash, tabToHash, type WorkbenchTab } from './utils/navigation';
import { FlaskConical, MessageSquare, GitBranch, BarChart2, Layers } from 'lucide-react';
import './App.css';

const tabs = [
  { key: 'simulation', label: '自动实验台', icon: FlaskConical },
  { key: 'interactive', label: '人工多会谈', icon: MessageSquare },
  { key: 'skills', label: '技能树与版本', icon: GitBranch },
  { key: 'evaluation', label: '评测与数据', icon: BarChart2 },
] as const;

export const App: React.FC = () => {
  const [activeTab, setActiveTab] = useState<WorkbenchTab>(() => parseTabFromHash(window.location.hash));
  const [sseConnected, setSseConnected] = useState(false);
  const [lastEvent, setLastEvent] = useState('就绪');
  const [jumpRunId, setJumpRunId] = useState<string | null>(null);

  useEffect(() => {
    const onHashChange = () => setActiveTab(parseTabFromHash(window.location.hash));
    window.addEventListener('hashchange', onHashChange);
    return () => window.removeEventListener('hashchange', onHashChange);
  }, []);

  function switchTab(next: WorkbenchTab) {
    setActiveTab(next);
    const nextHash = tabToHash(next);
    if (window.location.hash !== nextHash) {
      window.history.replaceState(null, '', nextHash);
    }
  }

  function handleInspectRun(runId: string) {
    setJumpRunId(runId);
    switchTab('simulation');
  }

  useEffect(
    () =>
      subscribeSSE(
        'jobs',
        (event) => {
          setSseConnected(true);
          setLastEvent(`${event.type} (#${event.seq})`);
        },
        () => setSseConnected(false),
        () => setSseConnected(true),
        -1,
      ),
    [],
  );

  return (
    <div className="app-shell">
      <header className="workbench-header">
        <div className="workbench-brand">
          <div className="workbench-mark">
            <Layers size={18} strokeWidth={1.8} aria-hidden="true" />
          </div>
          <div>
            <div className="workbench-brand-name">
              PsychSandbox <span>科研工作台</span>
            </div>
          </div>
        </div>
        <nav className="workbench-nav" aria-label="工作台导航">
          {tabs.map(({ key, label, icon: Icon }) => (
            <button
              key={key}
              type="button"
              className={`workbench-nav-item ${activeTab === key ? 'active' : ''}`}
              onClick={() => switchTab(key)}
              aria-current={activeTab === key ? 'page' : undefined}
            >
              <Icon size={15} strokeWidth={1.8} aria-hidden="true" />
              <span>{label}</span>
            </button>
          ))}
        </nav>
        <div className="workbench-header-tools">
          <div className={`connection-status ${sseConnected ? 'connected' : ''}`} title={`最近事件 · ${lastEvent}`}>
            <span aria-hidden="true" />
            <span>{sseConnected ? '在线监听' : '连接中'}</span>
          </div>
        </div>
      </header>
      <main className="workbench-main">
        <Activity mode={activeTab === 'simulation' ? 'visible' : 'hidden'}>
          <SimulationHub
            requestedRunId={jumpRunId}
            onRequestedRunHandled={() => setJumpRunId(null)}
          />
        </Activity>
        <Activity mode={activeTab === 'interactive' ? 'visible' : 'hidden'}>
          <InteractiveChatHub />
        </Activity>
        {activeTab === 'skills' && <SkillLabHub />}
        {activeTab === 'evaluation' && <EvaluationHub onInspectRun={handleInspectRun} />}
      </main>
    </div>
  );
};

export default App;
