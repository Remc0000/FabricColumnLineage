import { describe, expect, it } from 'vitest';
import { parseSnapshot } from './lineage';

const logic = { language: 'sql', statement: 'dbt model.x.dim', code: "CONCAT(a, ' ', b) AS full_name",
  explanation: ['Concatenates values into one string (CONCAT)'] };
const snapshot = (edgeLogic: unknown) => ({
  version: 2, extractedAt: 'now', dbtGeneratedAt: 'now', workspace: 'w', extractorVersion: '1', reports: 0,
  gaps: [], items: [], itemRelations: [],
  evidence: [{ id: 'e', label: 'l', source: 's', sha256: 'h', capturedAt: 'now', details: 'd' }],
  nodes: ['a', 'b'].map((id) => ({ id, label: id, dataset: 'd', kind: 'column', layer: 0, evidence: ['e'] })),
  edges: [{ id: 'a->b', source: 'a', target: 'b', kind: 'derived', evidence: ['e'], description: 'x',
    logic: edgeLogic }],
});

describe('transformation logic', () => {
  it('keeps valid edge logic', () => {
    expect(parseSnapshot(snapshot([logic])).edges[0].logic).toEqual([logic]);
  });

  it('rejects malformed logic', () => {
    expect(() => parseSnapshot(snapshot([{ ...logic, language: 'python' }])))
      .toThrow('Invalid transformation logic');
  });
});
