export interface LineageNode {
  id: string;
  label: string;
  dataset: string;
  kind: string;
  layer: number;
  evidence: string[];
  workspace?: string;
}

export interface LineageEdge {
  id: string;
  source: string;
  target: string;
  kind: 'extracted' | 'derived' | 'identity' | 'table';
  evidence: string[];
  description: string;
  logic?: TransformationLogic[];
}

export interface TransformationLogic {
  language: 'sql' | 'dax' | 'pyspark';
  statement: string;
  code: string;
  explanation: string[];
}

export interface Evidence {
  id: string;
  label: string;
  source: string;
  sha256: string;
  capturedAt: string;
  details: string;
}

export interface FabricItem {
  id: string;
  name: string;
  type: string;
  workspace?: string;
}

export interface ItemRelation {
  item: string;
  dependsOn: string;
  type: string;
  source: string;
}

export interface LineageSnapshot {
  version: 1 | 2;
  extractedAt: string;
  dbtGeneratedAt: string;
  workspace: string;
  extractorVersion: string;
  reports: number;
  nodes: LineageNode[];
  edges: LineageEdge[];
  evidence: Evidence[];
  gaps: string[];
  items: FabricItem[];
  itemRelations: ItemRelation[];
}

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === 'object' && value !== null;
const strings = (value: unknown): value is string[] =>
  Array.isArray(value) && value.every((item) => typeof item === 'string');

function parseLogic(value: unknown): TransformationLogic[] {
  if (!Array.isArray(value)) throw new Error('Invalid transformation logic');
  return value.map((entry): TransformationLogic => {
    if (!isRecord(entry) || (entry.language !== 'sql' && entry.language !== 'dax' &&
        entry.language !== 'pyspark') || typeof entry.statement !== 'string' ||
        typeof entry.code !== 'string' || !strings(entry.explanation))
      throw new Error('Invalid transformation logic');
    return { language: entry.language, statement: entry.statement, code: entry.code,
      explanation: entry.explanation };
  });
}

export function parseSnapshot(value: unknown): LineageSnapshot {
  if (!isRecord(value) || (value.version !== 1 && value.version !== 2) ||
      typeof value.extractedAt !== 'string' || typeof value.dbtGeneratedAt !== 'string' ||
      typeof value.workspace !== 'string' || typeof value.extractorVersion !== 'string' ||
      typeof value.reports !== 'number' || !strings(value.gaps) ||
      !Array.isArray(value.nodes) || !Array.isArray(value.edges) ||
      !Array.isArray(value.evidence)) throw new Error('Invalid lineage snapshot');
  const nodes = value.nodes.map((node): LineageNode => {
    if (!isRecord(node) || typeof node.id !== 'string' ||
        typeof node.label !== 'string' || typeof node.dataset !== 'string' ||
        typeof node.kind !== 'string' || typeof node.layer !== 'number' ||
        !strings(node.evidence)) throw new Error('Invalid lineage node');
    return { id: node.id, label: node.label, dataset: node.dataset, kind: node.kind,
      layer: node.layer, evidence: node.evidence,
      ...(typeof node.workspace === 'string' ? { workspace: node.workspace } : {}) };
  });
  const evidence = value.evidence.map((entry): Evidence => {
    if (!isRecord(entry) || typeof entry.id !== 'string' || typeof entry.label !== 'string' ||
        typeof entry.source !== 'string' || typeof entry.sha256 !== 'string' ||
        typeof entry.capturedAt !== 'string' || typeof entry.details !== 'string')
      throw new Error('Invalid evidence');
    return { id: entry.id, label: entry.label, source: entry.source,
      sha256: entry.sha256, capturedAt: entry.capturedAt, details: entry.details };
  });
  const ids = new Set(nodes.map((node) => node.id));
  const evidenceIds = new Set(evidence.map((entry) => entry.id));
  if (ids.size !== nodes.length || evidenceIds.size !== evidence.length)
    throw new Error('Duplicate lineage identity');
  const edges = value.edges.map((edge): LineageEdge => {
    if (!isRecord(edge) || typeof edge.id !== 'string' ||
        typeof edge.source !== 'string' || typeof edge.target !== 'string' ||
        !ids.has(edge.source) || !ids.has(edge.target) ||
        (edge.kind !== 'extracted' && edge.kind !== 'derived' &&
         edge.kind !== 'identity' && edge.kind !== 'table') ||
        typeof edge.description !== 'string' || !strings(edge.evidence))
      throw new Error('Invalid lineage edge');
    const logic = edge.logic === undefined ? undefined : parseLogic(edge.logic);
    return { id: edge.id, source: edge.source, target: edge.target, kind: edge.kind,
      evidence: edge.evidence, description: edge.description, ...(logic ? { logic } : {}) };
  });
  if ([...nodes, ...edges].some((item) =>
    item.evidence.length === 0 || item.evidence.some((id) => !evidenceIds.has(id))))
    throw new Error('Lineage is missing evidence');
  const items = (value.items ?? []) as unknown[];
  const itemRelations = (value.itemRelations ?? []) as unknown[];
  if (!Array.isArray(items) || !Array.isArray(itemRelations)) throw new Error('Invalid item relations');
  const parsedItems = items.map((item): FabricItem => {
    if (!isRecord(item) || typeof item.id !== 'string' || typeof item.name !== 'string' ||
        typeof item.type !== 'string') throw new Error('Invalid Fabric item');
    return { id: item.id, name: item.name, type: item.type,
      ...(typeof item.workspace === 'string' ? { workspace: item.workspace } : {}) };
  });
  const itemIds = new Set(parsedItems.map((item) => item.id));
  const parsedRelations = itemRelations.map((relation): ItemRelation => {
    if (!isRecord(relation) || typeof relation.item !== 'string' ||
        typeof relation.dependsOn !== 'string' || typeof relation.type !== 'string' ||
        typeof relation.source !== 'string' || !itemIds.has(relation.item) ||
        !itemIds.has(relation.dependsOn)) throw new Error('Invalid item relation');
    return { item: relation.item, dependsOn: relation.dependsOn, type: relation.type,
      source: relation.source };
  });
  return { version: value.version, nodes, edges, evidence, gaps: value.gaps,
    items: parsedItems, itemRelations: parsedRelations,
    extractedAt: value.extractedAt, dbtGeneratedAt: value.dbtGeneratedAt,
    workspace: value.workspace, extractorVersion: value.extractorVersion, reports: value.reports };
}

/** The Fabric item type a node belongs to, derived from the extractor's node kind. */
export function fabricItemType(node: Pick<LineageNode, 'kind'>): string {
  const kind = node.kind.toLowerCase();
  if (kind.startsWith('lakehouse ')) return 'Lakehouse';
  if (kind.startsWith('warehouse ')) return 'Warehouse';
  if (kind.startsWith('model ') || kind === 'dax measure') return 'Semantic model';
  if (kind === 'report' || kind === 'report page' || kind.endsWith(' visual') || kind === 'visual') return 'Report';
  return 'Other';
}

export function impact(
  selected: string, edges: LineageEdge[], direction: 'upstream' | 'downstream' | 'both'
): Set<string> {
  const found = new Set([selected]);
  for (const upstream of direction === 'both' ? [true, false] : [direction === 'upstream']) {
    const visited = new Set([selected]);
    const queue = [selected];
    while (queue.length) {
      const current = queue.shift();
      for (const edge of edges) {
        if ((upstream ? edge.target : edge.source) !== current) continue;
        const next = upstream ? edge.source : edge.target;
        found.add(next);
        if (!visited.has(next)) { visited.add(next); queue.push(next); }
      }
    }
  }
  return found;
}
