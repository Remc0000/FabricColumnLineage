import type { LineageEdge, LineageNode, TransformationLogic } from './lineage';

export const CARD_WIDTH = 240;
export const COLUMN_GAP = 110;
export const ROW_HEIGHT = 28;
export const HEADER_HEIGHT = 40;
export const CARD_GAP = 22;
const MARGIN = 40;

export interface PositionedNode { node: LineageNode; x: number; y: number; }
export interface TableCard {
  key: string; workspace?: string; dataset: string; x: number; y: number; height: number;
  rows: PositionedNode[];
}
export interface GraphLayout {
  cards: TableCard[]; positions: Map<string, PositionedNode>; width: number; height: number;
  columns: { x: number; label: string }[];
}

const mean = (values: number[]) =>
  values.length ? values.reduce((sum, value) => sum + value, 0) / values.length : Number.POSITIVE_INFINITY;

/** Layered layout: one column per layer, columns grouped into table cards, ordered by the
 * mean height of their upstream columns (barycenter) to reduce crossings. */
export function layoutGraph(nodes: LineageNode[], edges: LineageEdge[]): GraphLayout {
  const layers = [...new Set(nodes.map((node) => node.layer))].sort((a, b) => a - b);
  const upstream = new Map<string, string[]>();
  for (const edge of edges) upstream.set(edge.target, [...(upstream.get(edge.target) ?? []), edge.source]);
  const positions = new Map<string, PositionedNode>();
  const cards: TableCard[] = [];
  const columns: GraphLayout['columns'] = [];
  let height = 0;
  layers.forEach((layer, index) => {
    const x = MARGIN + index * (CARD_WIDTH + COLUMN_GAP);
    const weight = (node: LineageNode) =>
      mean((upstream.get(node.id) ?? []).flatMap((id) => positions.get(id)?.y ?? []));
    const groups = new Map<string, LineageNode[]>();
    for (const node of nodes.filter((entry) => entry.layer === layer)) {
      const key = `${node.workspace ?? ''}|${node.dataset}`;
      groups.set(key, [...(groups.get(key) ?? []), node]);
    }
    const ordered = [...groups.entries()].map(([key, members]) => ({
      key, members: [...members].sort((a, b) => weight(a) - weight(b) || a.label.localeCompare(b.label)),
      weight: mean(members.map(weight).filter(Number.isFinite)),
    })).sort((a, b) => a.weight - b.weight || a.key.localeCompare(b.key));
    let y = MARGIN + 24;
    for (const group of ordered) {
      const rows = group.members.map((node, row) => {
        const positioned = { node, x, y: y + HEADER_HEIGHT + row * ROW_HEIGHT };
        positions.set(node.id, positioned);
        return positioned;
      });
      const cardHeight = HEADER_HEIGHT + rows.length * ROW_HEIGHT + 6;
      cards.push({ key: group.key, workspace: group.members[0].workspace,
        dataset: group.members[0].dataset, x, y, height: cardHeight, rows });
      y += cardHeight + CARD_GAP;
    }
    height = Math.max(height, y);
    const kinds = [...new Set([...groups.values()].flat().map((node) => node.kind.split(' (')[0]))];
    columns.push({ x, label: kinds.join(' / ') });
  });
  return { cards, positions, columns, height: height + MARGIN,
    width: MARGIN * 2 + layers.length * (CARD_WIDTH + COLUMN_GAP) - COLUMN_GAP };
}

const SYMBOLS: [RegExp, string][] = [
  [/^Multiplies/, '×'], [/^Divides/, '÷'], [/^Adds values/, '+'], [/^Subtracts/, '−'],
  [/^Renames/, 'rename'], [/upper case/, 'UPPER'], [/lower case/, 'LOWER'],
  [/^Truncates a date/, 'DATE_TRUNC'], [/^Converts to a date/, 'TO_DATE'],
];

/** Short function tokens for a link badge, derived only from the extracted explanation. */
export function functionTokens(logic: TransformationLogic[] | undefined): string[] {
  const tokens = new Set<string>();
  for (const line of (logic ?? []).flatMap((entry) => entry.explanation)) {
    const named = /\(([^)]+)\)$/.exec(line)?.[1];
    const symbol = SYMBOLS.find(([pattern]) => pattern.test(line))?.[1];
    if (named) tokens.add(named.split('/')[0]);
    else if (symbol) tokens.add(symbol);
  }
  return [...tokens];
}

export interface DatasetFlow {
  nodes: { id: string; workspace?: string; dataset: string; columns: string[] }[];
  links: { source: string; target: string; value: number; kinds: string[] }[];
}

/** Aggregates column links to dataset-to-dataset flows (one unit per column link). */
export function datasetFlows(nodes: LineageNode[], edges: LineageEdge[]): DatasetFlow {
  const key = (node: LineageNode) => `${node.workspace ?? ''}|${node.dataset}`;
  const byId = new Map(nodes.map((node) => [node.id, node]));
  const datasets = new Map<string, DatasetFlow['nodes'][number]>();
  for (const node of nodes) {
    const entry = datasets.get(key(node)) ?? { id: key(node), workspace: node.workspace, dataset: node.dataset, columns: [] };
    entry.columns.push(node.id);
    datasets.set(key(node), entry);
  }
  const links = new Map<string, DatasetFlow['links'][number]>();
  for (const edge of edges) {
    const source = byId.get(edge.source);
    const target = byId.get(edge.target);
    if (!source || !target || key(source) === key(target)) continue;
    const id = `${key(source)}->${key(target)}`;
    const link = links.get(id) ?? { source: key(source), target: key(target), value: 0, kinds: [] };
    link.value += 1;
    if (!link.kinds.includes(edge.kind)) link.kinds.push(edge.kind);
    links.set(id, link);
  }
  const used = new Set([...links.values()].flatMap((link) => [link.source, link.target]));
  return { nodes: [...datasets.values()].filter((node) => used.has(node.id)), links: [...links.values()] };
}

export const WORKSPACE_COLORS = ['#0f9d8a', '#3b82f6', '#d97706', '#a855f7', '#e11d48', '#65a30d', '#0891b2', '#db2777'];

export function workspaceColor(workspaces: (string | undefined)[]) {
  const names = [...new Set(workspaces.map((name) => name ?? ''))].sort();
  return (name: string | undefined) => WORKSPACE_COLORS[Math.max(0, names.indexOf(name ?? '')) % WORKSPACE_COLORS.length];
}

export function kindGlyph(kind: string) {
  const value = kind.toLowerCase();
  if (value.includes('measure')) return 'ƒ';
  if (value.includes('report') || value.includes('visual')) return '▦';
  if (value.includes('semantic')) return '◆';
  if (value.includes('warehouse')) return '▣';
  if (value.includes('lakehouse')) return '≋';
  if (value.includes('notebook') || value.includes('spark')) return '✦';
  return '•';
}
