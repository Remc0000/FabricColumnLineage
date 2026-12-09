import { render, screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { datasetFlows, functionTokens, layoutGraph } from './graph-layout';
import { LineageGraph } from './LineageGraph';
import type { LineageEdge, LineageNode } from './lineage';

const node = (id: string, dataset: string, layer: number, workspace = 'DATA'): LineageNode =>
  ({ id, label: id, dataset, kind: 'warehouse column', layer, evidence: ['e'], workspace });
const nodes = [
  node('first', 'dwh.dbo.customers', 0), node('last', 'dwh.dbo.customers', 0),
  node('name', 'dwh.dbo.dim_customer', 1), node('Customer', 'Sales.Customer', 2, 'REPORT'),
];
const edges: LineageEdge[] = [
  { id: 'a', source: 'first', target: 'name', kind: 'derived', evidence: ['e'], description: 'dbt',
    logic: [{ language: 'sql', statement: 'dbt model', code: "UPPER(CONCAT(first, ' ', last))",
      explanation: ['Concatenates values into one string (CONCAT)', 'Converts to upper case'] }] },
  { id: 'b', source: 'last', target: 'name', kind: 'derived', evidence: ['e'], description: 'dbt' },
  { id: 'c', source: 'name', target: 'Customer', kind: 'extracted', evidence: ['e'], description: 'Direct Lake' },
];

describe('graph layout', () => {
  it('groups columns into table cards per layer and keeps edges left to right', () => {
    const layout = layoutGraph(nodes, edges);
    expect(layout.cards.map((card) => [card.dataset, card.rows.length])).toEqual([
      ['dwh.dbo.customers', 2], ['dwh.dbo.dim_customer', 1], ['Sales.Customer', 1]]);
    expect(layout.positions.get('name')!.x).toBeGreaterThan(layout.positions.get('first')!.x);
  });

  it('derives badges only from extracted explanations', () => {
    expect(functionTokens(edges[0].logic)).toEqual(['CONCAT', 'UPPER']);
    expect(functionTokens(undefined)).toEqual([]);
  });

  it('aggregates column links into dataset flows', () => {
    expect(datasetFlows(nodes, edges).links).toEqual([
      { source: 'DATA|dwh.dbo.customers', target: 'DATA|dwh.dbo.dim_customer', value: 2, kinds: ['derived'] },
      { source: 'DATA|dwh.dbo.dim_customer', target: 'REPORT|Sales.Customer', value: 1, kinds: ['extracted'] }]);
  });

  it('renders columns, workspaces and function badges', () => {
    render(<LineageGraph nodes={nodes} edges={edges} selected="name" onSelectNode={() => {}} onSelectEdge={() => {}} />);
    expect(screen.getByRole('button', { name: 'dwh.dbo.dim_customer: name' })).toBeInTheDocument();
    expect(screen.getByText('CONCAT · UPPER')).toBeInTheDocument();
    expect(screen.getByLabelText('Workspaces')).toHaveTextContent('REPORT');
  });

  it('keeps the kind caption inside the draggable card so it moves with it', () => {
    const { container } = render(<LineageGraph nodes={nodes} edges={edges} selected="name"
      onSelectNode={() => {}} onSelectEdge={() => {}} />);
    const captions = [...container.querySelectorAll('.lineage-column-label')];
    expect(captions).toHaveLength(3);
    expect(captions.every((caption) => caption.closest('g.lineage-card'))).toBe(true);
    expect(captions[0]).toHaveTextContent('warehouse column');
  });
});
