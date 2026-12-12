import type { SkillNode, SkillStage } from '../types.ts';

type SkillPair = [string, SkillNode];

// Assets encode the full ancestor path, ending in the node's own ID.
// Keep each stage independent even when the same IDs occur in another stage.
export function skillGroups(stage: SkillStage, query: string) {
  const term = query.trim().toLowerCase();
  const matches = ([id, skill]: SkillPair) =>
    [id, skill.skill_name, skill.skill_description, skill.when_to_use, skill.trigger]
      .join(' ').toLowerCase().includes(term);
  const meta = stage.meta_skills ?? {};
  const children = new Map<string, SkillPair[]>();
  for (const pair of Object.entries(stage.micro_skills ?? {})) {
    const parent = pair[1].parent_ids?.at(-2);
    const key = parent && Object.hasOwn(meta, parent) ? parent : '';
    if (!children.has(key)) children.set(key, []);
    children.get(key)!.push(pair);
  }
  const entries: SkillPair[] = Object.entries(meta);
  if (children.has('')) entries.push(['', { skill_name: '未记录父节点', skill_description: '' }]);
  return entries.flatMap(pair => {
    const [id, skill] = pair;
    const direct = !term || matches(pair);
    const items = children.get(id) ?? [];
    const visible = direct ? items : items.filter(matches);
    const path = skill.parent_ids?.slice(0, -1).map(key => meta[key]?.skill_name ?? key);
    return direct || visible.length ? [{ id, skill, path, items: visible }] : [];
  });
}
