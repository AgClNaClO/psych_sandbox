import { useState, type ReactNode } from 'react';

type Panel = 'left' | 'center' | 'right';

export function Workspace({ children, labels, className = '' }: {
  children: ReactNode;
  labels: [string, string, string];
  className?: string;
}) {
  const [panel, setPanel] = useState<Panel>('center');
  return <div className={'workspace ' + className} data-panel={panel}>
    <nav className="workspace-panels" aria-label="切换工作区">
      {(['left', 'center', 'right'] as const).map((side, index) =>
        <button key={side} aria-pressed={side === panel} onClick={() => setPanel(side)}>{labels[index]}</button>)}
    </nav>
    <div className="three-column-container">{children}</div>
  </div>;
}
