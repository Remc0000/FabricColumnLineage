import { fireEvent, render, screen, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { Explorer } from './App';
import { parseSnapshot } from './lineage';

const node = (id: string, kind: string, workspace: string) =>
  ({ id, label: id, dataset: `${workspace} data`, kind, layer: 0, evidence: ['e'], workspace });
const data = parseSnapshot({
  version: 2, extractedAt: '2026-01-01T00:00:00Z', dbtGeneratedAt: 'now', workspace: 'A', extractorVersion: '1',
  reports: 1, gaps: [], items: [], itemRelations: [],
  evidence: [{ id: 'e', label: 'l', source: 's', sha256: 'h', capturedAt: 'now', details: 'd' }],
  nodes: [node('lake_col', 'lakehouse column (int)', 'A'), node('Total Sales', 'DAX measure', 'B'),
    node('Revenue visual', 'barChart visual', 'B')],
  edges: [{ id: 'x', source: 'lake_col', target: 'Total Sales', kind: 'extracted', evidence: ['e'], description: 'x' }],
});

describe('item search filters', () => {
  it('narrow the search list without limiting the traced lineage', () => {
    render(<Explorer data={data} />);
    const list = screen.getByRole('complementary', { name: 'Column browser' });
    fireEvent.change(screen.getByLabelText('Filter search by workspace'), { target: { value: 'B' } });
    fireEvent.change(screen.getByLabelText('Filter search by Fabric item type'), { target: { value: 'Report' } });
    expect(within(list).getByText('1 fields', { exact: false })).toBeInTheDocument();
    expect(within(list).getByText('Revenue visual')).toBeInTheDocument();
    expect(within(list).queryByText('lake_col')).not.toBeInTheDocument();
    const graph = screen.getByRole('region', { name: 'Lineage graph' });
    expect(within(graph).getAllByText('lake_col').length).toBeGreaterThan(0);
  });
});
