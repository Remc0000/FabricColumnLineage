import { describe, expect, it } from 'vitest';
import { impact, parseSnapshot, type LineageEdge } from './lineage';

const edge = (source: string, target: string): LineageEdge =>
  ({ id: `${source}-${target}`, source, target, kind: 'extracted', evidence: ['proof'], description: '' });

describe('column impact', () => {
  it('does not pull sibling branches into a both-direction trace', () => {
    const edges = [edge('seed', 'column'), edge('seed', 'unrelated'), edge('column', 'measure')];
    expect([...impact('column', edges, 'both')].sort()).toEqual(['column', 'measure', 'seed']);
    expect([...impact('column', edges, 'downstream')]).toEqual(['column', 'measure']);
  });

  it('terminates on cycles while retaining all reachable nodes', () => {
    expect([...impact('a', [edge('a', 'b'), edge('b', 'a')], 'downstream')]).toEqual(['a', 'b']);
  });

  it('rejects source-shaped snapshots with missing provenance or dangling endpoints', () => {
    const snapshot = {
      version: 1, workspace: 'test', extractedAt: '2026-01-01', dbtGeneratedAt: '2026-01-01',
      extractorVersion: 'test', reports: 0, gaps: [], evidence: [],
      nodes: [{ id: 'a', label: 'a', dataset: 'test', kind: 'column', layer: 0, evidence: ['missing'] }],
      edges: [],
    };
    expect(() => parseSnapshot(snapshot)).toThrow('missing evidence');
    expect(() => parseSnapshot({ ...snapshot, nodes: [], edges: [edge('missing', 'also-missing')] }))
      .toThrow('Invalid lineage edge');
  });

  it('parses item relations and rejects relations to unknown items', () => {
    const base = {
      version: 1, workspace: 'test', extractedAt: '2026-01-01', dbtGeneratedAt: '2026-01-01',
      extractorVersion: 'test', reports: 0, gaps: [], evidence: [], nodes: [], edges: [],
      items: [{ id: 'm', name: 'Model', type: 'SemanticModel' }, { id: 'l', name: 'Lake', type: 'Lakehouse' }],
    };
    const relation = { item: 'm', dependsOn: 'l', type: 'Association', source: 'relations-api' };
    expect(parseSnapshot({ ...base, itemRelations: [relation] }).itemRelations).toEqual([relation]);
    expect(() => parseSnapshot({ ...base, itemRelations: [{ ...relation, dependsOn: 'x' }] }))
      .toThrow('Invalid item relation');
  });
});
