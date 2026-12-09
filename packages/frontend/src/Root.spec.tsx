import { fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { Root } from './Root';

vi.mock('./Welcome.activity', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./Welcome.activity')>();
  return { ...actual, useSourceActivity: () => null };
});

const snapshot = Object.values(import.meta.glob('../public/lineage.json', {
  eager: true, import: 'default',
}))[0];

describe('public read-only lineage viewer', () => {
  beforeEach(() => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({
      ok: true, json: async () => snapshot,
    }));
    vi.stubGlobal(
      'matchMedia',
      vi.fn(() => ({
        matches: false,
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
      }))
    );
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('renders the static snapshot without sign-in', async () => {
    render(<Root />);
    expect(
      await screen.findByRole('heading', { name: 'Follow the column.' })
    ).toBeVisible();
    expect(
      screen.queryByRole('button', { name: /Sign in/ })
    ).toBeNull();
  });

  it('fetches only the bundled lineage snapshot', async () => {
    render(<Root />);
    await screen.findByRole('heading', { name: 'Follow the column.' });
    const urls = vi.mocked(fetch).mock.calls.map(([url]) => String(url));
    expect(urls.length).toBeGreaterThan(0);
    for (const url of urls) expect(url).toMatch(/(^|\/)lineage\.json$/);
  });

  it('greys out instead of removing cards when a column is clicked in the graph', async () => {
    const { container } = render(<Root />);
    await screen.findByRole('heading', { name: 'Follow the column.' });
    const graph = screen.getByRole('region', { name: 'Lineage graph' });
    const rows = () => [...graph.querySelectorAll<SVGGElement>('g.lineage-row')];
    const before = rows().length;
    const other = rows().find((row) => !row.classList.contains('is-selected'))!;
    fireEvent.click(other);
    expect(rows()).toHaveLength(before);
    expect(other).toHaveClass('is-selected');
    expect(rows().some((row) => row.classList.contains('is-dim'))).toBe(true);

    fireEvent.click(screen.getByRole('button', { name: /^Show only the path of/ }));
    fireEvent.click(screen.getByRole('button', { name: /^← Back to/ }));
    expect(rows()).toHaveLength(before);
    expect(container.querySelector('.lineage-trail')).toBeNull();
  });
});
