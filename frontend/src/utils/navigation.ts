export type WorkbenchTab = 'simulation' | 'interactive' | 'skills' | 'evaluation';

const VALID_TABS: readonly WorkbenchTab[] = ['simulation', 'interactive', 'skills', 'evaluation'];

/**
 * 从 URL hash（如 `#evaluation`）解析当前工作台页签，非法或缺失时回退为 `simulation`。
 */
export function parseTabFromHash(hash: string): WorkbenchTab {
  const cleaned = hash.replace(/^#/, '').trim().toLowerCase();
  return (VALID_TABS as readonly string[]).includes(cleaned)
    ? (cleaned as WorkbenchTab)
    : 'simulation';
}

export function tabToHash(tab: WorkbenchTab): string {
  return `#${tab}`;
}
